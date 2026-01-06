import os
import json
import asyncio
import signal
import logging
from datetime import datetime, timedelta, timezone
from typing import List, Dict, Optional
from dotenv import load_dotenv
from connection import RedisConnectionPool, postgres, dataverse

# ==================== CONFIG ====================
IST = timezone(timedelta(hours=5, minutes=30))
load_dotenv()

SESSION_INACTIVITY_MINUTES = int(os.getenv("SESSION_INACTIVITY_MINUTES"))
ARCHIVE_BATCH_SIZE = int(os.getenv("ARCHIVE_BATCH_SIZE"))
REDIS_ARCHIVE_RETENTION_DAYS = int(os.getenv("REDIS_ARCHIVE_RETENTION_DAYS"))
WORKER_INTERVAL_SECONDS = int(os.getenv("ARCHIVE_WORKER_INTERVAL_SECONDS"))
MAX_PARALLEL_ARCHIVES = 10
MAX_RETRIES = 3

# ==================== LOGGING ====================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger("archive_worker")


# ==================== HELPERS ====================
def now_ist() -> datetime:
    return datetime.now(IST)


def parse_dt(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(value)
        return dt if dt.tzinfo else dt.replace(tzinfo=IST)
    except Exception:
        return None


# ==================== WORKER ====================
class ArchiveWorker:
    KEYS = {
        "messages": "messages:list:{}",
        "summary": "summary:{}",
        "count": "count:{}",
        "user_count": "user_count:{}",
        "last_activity": "last_activity:{}",
        "created_at": "created_at:{}",
        "last_summarized_index": "last_summarized_index:{}",
        "archived": "archived:{}",
        "lock": "archive_lock:{}",
        "lead_id": "lead_id:{}",  # NEW KEY ADDED
    }

    def __init__(self):
        self.redis = RedisConnectionPool.get_client()
        self.inactivity_threshold = timedelta(minutes=SESSION_INACTIVITY_MINUTES)
        self.batch_size = ARCHIVE_BATCH_SIZE
        self.retention_days = REDIS_ARCHIVE_RETENTION_DAYS
        self.semaphore = asyncio.Semaphore(MAX_PARALLEL_ARCHIVES)
        self.shutdown_event = asyncio.Event()
        self._setup_signal_handlers()

    def _setup_signal_handlers(self):
        """Handle graceful shutdown on SIGINT/SIGTERM."""
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda s, f: self.shutdown_event.set())

    def key(self, name: str, sid: str) -> str:
        return self.KEYS[name].format(sid)

    # ---------- SESSION DISCOVERY ----------
    async def find_inactive_sessions(self) -> List[str]:
        cutoff = now_ist() - self.inactivity_threshold
        inactive = []
        cursor = 0
        while True:
            cursor, keys = self.redis.scan(cursor, match="last_activity:*", count=200)
            for key in keys:
                key = key.decode() if isinstance(key, bytes) else key
                session_id = key.split("last_activity:")[-1]
                last_activity = parse_dt(self.redis.get(key))
                if last_activity and last_activity < cutoff:
                    inactive.append(session_id)
            if cursor == 0:
                break
        return inactive

    # ---------- LOCKING ----------
    async def acquire_lock(self, sid: str) -> bool:
        return self.redis.set(self.key("lock", sid), "1", nx=True, ex=300) is True

    async def release_lock(self, sid: str):
        self.redis.delete(self.key("lock", sid))

    # ---------- IDEMPOTENCY CHECK ----------
    async def is_already_archived(self, sid: str) -> bool:
        async with postgres.acquire() as conn:
            return (
                await conn.fetchval("SELECT 1 FROM sessions WHERE session_id = $1", sid)
                is not None
            )

    # ---------- REDIS FETCH ----------
    async def get_session_data(self, sid: str) -> Optional[Dict]:
        pipe = self.redis.pipeline()
        pipe.lrange(self.key("messages", sid), 0, -1)
        pipe.get(self.key("summary", sid))
        pipe.get(self.key("user_count", sid))
        pipe.get(self.key("last_activity", sid))
        pipe.get(self.key("created_at", sid))
        pipe.get(self.key("lead_id", sid))  # FETCH LEAD ID

        results = pipe.execute()
        messages_raw, summary, user_count, last_act, created, lead_id = results

        messages = [json.loads(m) for m in (messages_raw or []) if m]
        actual_user_count = sum(1 for m in messages if m.get("role") == "user")

        # Calculate derived fields
        u_count = int(user_count) if user_count else actual_user_count
        total_msg = len(messages)

        return {
            "session_id": sid,
            "messages": messages,
            "summary": summary,
            "lead_id": lead_id,  # INCLUDED IN DATA
            "total_messages": total_msg,
            "user_message_count": u_count,
            "assistant_message_count": total_msg - u_count,
            "input_tokens": sum(m.get("tokens", {}).get("input", 0) for m in messages),
            "output_tokens": sum(m.get("tokens", {}).get("output", 0) for m in messages),
            "created_at": parse_dt(created) or now_ist(),
            "last_activity": parse_dt(last_act) or now_ist(),
        }

    # ---------- ARCHIVE WITH RETRY ----------
    async def archive_session(self, sid: str) -> bool:
        async with self.semaphore:
            if not await self.acquire_lock(sid):
                return False
            try:
                # 1. Check if already archived to avoid duplicates
                if await self.is_already_archived(sid):
                    print(f"⏩ Session {sid} already in Postgres. Cleaning Redis...")
                    await self._cleanup_redis(sid)
                    return True

                data = await self.get_session_data(sid)
                if not data or not data["messages"]:
                    print(f"⚠️ No data found for session {sid}")
                    return False

                for attempt in range(1, MAX_RETRIES + 1):
                    try:
                        print(f"🔄 Archival Attempt {attempt} for {sid}...")

                        # 2. Archive to Postgres (Priority 1)
                        pg_success = await self._insert_to_postgres(data)

                        # 3. Archive to Dataverse (Priority 2)
                        dv_success = await self._insert_to_dataverse(data)

                        # LOGIC CHANGE: If Postgres is OK, we finish and clean Redis.
                        # We do not let a Dataverse error stop the Postgres archival.
                        if pg_success:
                            print(f"✅ Postgres archived for {sid}")
                            await self._cleanup_redis(sid)

                            status_msg = (
                                "SUCCESS" if dv_success else "FAILED (Check logs above)"
                            )
                            log.info(
                                f"🏁 Cycle Complete: {sid} | Postgres: OK | Dataverse: {status_msg}"
                            )
                            return True
                        else:
                            raise Exception("PostgreSQL insertion returned False")

                    except Exception as e:
                        print(f"❌ Attempt {attempt} failed: {str(e)}")
                        if attempt < MAX_RETRIES:
                            await asyncio.sleep(2)
                        else:
                            log.error(f"💀 All retries failed for {sid}")
                return False
            finally:
                await self.release_lock(sid)

    # ---------- POSTGRES ----------
    async def _insert_to_postgres(self, s: Dict) -> bool:
        async with postgres.acquire() as conn:
            async with conn.transaction():
                ts = now_ist()
                await conn.execute(
                    """
                    INSERT INTO sessions (session_id, session_started_at, created_on, last_activity_at, 
                        updated_on, summary, user_message_count, total_message_count, 
                        total_input_tokens, total_output_tokens)
                    VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)
                    ON CONFLICT (session_id) DO UPDATE SET
                        last_activity_at = EXCLUDED.last_activity_at, updated_on = EXCLUDED.updated_on,
                        summary = EXCLUDED.summary, user_message_count = EXCLUDED.user_message_count,
                        total_message_count = EXCLUDED.total_message_count,
                        total_input_tokens = EXCLUDED.total_input_tokens,
                        total_output_tokens = EXCLUDED.total_output_tokens
                """,
                    s["session_id"],
                    s["created_at"],
                    ts,
                    s["last_activity"],
                    ts,
                    s["summary"],
                    s["user_message_count"],
                    s["total_messages"],
                    s["input_tokens"],
                    s["output_tokens"],
                )

                for i in range(0, len(s["messages"]), self.batch_size):
                    batch = s["messages"][i : i + self.batch_size]
                    values = [
                        (
                            s["session_id"],
                            i + j,
                            m.get("role"),
                            m.get("content"),
                            m.get("tokens", {}).get("input", 0),
                            m.get("tokens", {}).get("output", 0),
                            parse_dt(m.get("timestamp")) or ts,
                            ts,
                            ts,
                        )
                        for j, m in enumerate(batch)
                    ]
                    await conn.executemany(
                        """
                        INSERT INTO session_messages (session_id, message_order, role, content,
                            input_tokens, output_tokens, message_timestamp, created_on, updated_on)
                        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)
                        ON CONFLICT (session_id, message_order) DO NOTHING
                    """,
                        values,
                    )
        return True

    async def _insert_to_dataverse(self, s: Dict) -> bool:
        """Sends session summary and individual messages to Dataverse."""
        try:
            print(f"📡 [DATAVERSE] Archiving session: {s['session_id']}")

            # 1. Create the Parent Engagement History Record
            payload = {
                "zx_chatsummary": s["summary"] or "No summary",
                "zx_totalinputtokens": s["input_tokens"],
                "zx_totalmessagecount": s["total_messages"],
                "zx_totaloutputtokens": s["output_tokens"],
                "zx_usermessagecount": s["user_message_count"],
                "zx_assistantmessagecount": s["assistant_message_count"],
                "zx_postgressessionid": s["session_id"],
            }
            if s["lead_id"]:
                payload["zx_Lead@odata.bind"] = f"/zx_leads({s['lead_id']})"

            response = await dataverse.post_record("zx_engagementhistories", payload)

            if response.status_code not in (201, 204):
                print(f"❌ [DATAVERSE] Parent Record Failed: {response.text}")
                return False

            # Extract Parent ID from Header to link messages
            parent_id = (
                response.headers.get("OData-EntityId", "").split("(")[-1].strip(")")
            )
            print(f"✅ Parent Engagement History created: {parent_id}")

            # 2. Create Individual Message Records (parallelized)
            msg_success = await self._insert_messages_to_dataverse(
                parent_id, s["messages"]
            )
            return msg_success

        except Exception as e:
            print(f"💥 [DATAVERSE] Critical Error: {str(e)}")
            return False

    async def _insert_messages_to_dataverse(
        self, parent_id: str, messages: List[Dict]
    ) -> bool:
        """Insert messages into zx_sessionmessagetables using parallel batches."""
        ROLE_MAP = {"assistant": 128780000, "user": 128780001}
        BATCH_SIZE = 5  # Control concurrency to avoid rate limits

        print(f"📡 [DATAVERSE] Sending {len(messages)} messages in parallel batches...")

        async def insert_single_message(i: int, msg: Dict) -> bool:
            """Insert a single message and return success status."""
            try:
                msg_payload = {
                    "zx_name": f"Msg {i + 1}",
                    "zx_messageorder": i + 1,
                    "zx_content": msg.get("content", ""),
                    "zx_role": ROLE_MAP.get(msg.get("role", "").lower(), 128780001),
                    "zx_inputtokens": msg.get("tokens", {}).get("input", 0),
                    "zx_outputtokens": msg.get("tokens", {}).get("output", 0),
                    "zx_SessionID@odata.bind": f"/zx_engagementhistories({parent_id})",
                }

                resp = await dataverse.post_record(
                    "zx_sessionmessagetables", msg_payload
                )
                if resp.status_code not in (201, 204):
                    print(f"⚠️ Failed message {i + 1}: {resp.text}")
                    return False
                return True
            except Exception as e:
                print(f"❌ Error on message {i + 1}: {str(e)}")
                return False

        # Process messages in parallel batches
        all_results = []
        for batch_start in range(0, len(messages), BATCH_SIZE):
            batch = list(
                enumerate(
                    messages[batch_start : batch_start + BATCH_SIZE], start=batch_start
                )
            )
            results = await asyncio.gather(
                *[insert_single_message(i, msg) for i, msg in batch],
                return_exceptions=True,
            )
            all_results.extend(r if isinstance(r, bool) else False for r in results)

        return all(all_results)

    # ---------- REDIS CLEANUP ----------
    async def _cleanup_redis(self, sid: str):
        self.redis.setex(self.key("archived", sid), self.retention_days * 86400, "1")
        self.redis.delete(
            self.key("messages", sid),
            self.key("summary", sid),
            self.key("count", sid),
            self.key("user_count", sid),
            self.key("last_summarized_index", sid),
            self.key("last_activity", sid),
            self.key("created_at", sid),
            self.key("lead_id", sid),  # CLEANUP LEAD ID
        )

    # ---------- MAIN LOOP ----------
    async def run_archive_cycle(self):
        try:
            sessions = await self.find_inactive_sessions()
            if not sessions:
                log.info("No inactive sessions found")
                return
            log.info(f"🔍 Found {len(sessions)} inactive session(s)")
            await asyncio.gather(
                *[self.archive_session(s) for s in sessions], return_exceptions=True
            )
        except Exception as e:
            log.error(f"❌ Cycle error: {e}")

    async def run_continuously(self):
        log.info("🚀 Archive worker started")
        while not self.shutdown_event.is_set():
            await self.run_archive_cycle()
            try:
                await asyncio.wait_for(
                    self.shutdown_event.wait(), timeout=WORKER_INTERVAL_SECONDS
                )
            except asyncio.TimeoutError:
                pass  # Normal timeout, continue loop
        log.info("Graceful shutdown complete")


if __name__ == "__main__":
    asyncio.run(ArchiveWorker().run_continuously())
