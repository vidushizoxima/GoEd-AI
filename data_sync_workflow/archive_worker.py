import os
import json
import asyncio
import signal
import logging
from datetime import datetime, timedelta, timezone
from typing import List, Dict, Optional
from dotenv import load_dotenv
from connection import RedisConnectionPool, postgres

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
    datefmt="%Y-%m-%d %H:%M:%S"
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
        "messages": "messages:list:{}", "summary": "summary:{}", "count": "count:{}",
        "user_count": "user_count:{}", "last_activity": "last_activity:{}",
        "created_at": "created_at:{}", "last_summarized_index": "last_summarized_index:{}",
        "archived": "archived:{}", "lock": "archive_lock:{}"
    }

    def __init__(self):
        self.redis = RedisConnectionPool.get_client()
        self.inactivity_threshold = timedelta(
            minutes=SESSION_INACTIVITY_MINUTES)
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
            cursor, keys = self.redis.scan(
                cursor, match="last_activity:*", count=200)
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
            return await conn.fetchval("SELECT 1 FROM sessions WHERE session_id = $1", sid) is not None

    # ---------- REDIS FETCH ----------
    async def get_session_data(self, sid: str) -> Optional[Dict]:
        pipe = self.redis.pipeline()
        pipe.lrange(self.key("messages", sid), 0, -1)
        pipe.get(self.key("summary", sid))
        pipe.get(self.key("user_count", sid))
        pipe.get(self.key("last_activity", sid))
        pipe.get(self.key("created_at", sid))
        messages_raw, summary, user_count, last_act, created = pipe.execute()

        messages = [json.loads(m) for m in (messages_raw or []) if m]
        actual_user_count = sum(1 for m in messages if m.get("role") == "user")

        return {
            "session_id": sid, "messages": messages, "summary": summary,
            "total_messages": len(messages),
            "user_message_count": int(user_count) if user_count else actual_user_count,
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
                if await self.is_already_archived(sid):
                    return True
                data = await self.get_session_data(sid)
                if not data or not data["messages"]:
                    return False

                # Retry logic for transient failures
                for attempt in range(1, MAX_RETRIES + 1):
                    try:
                        if await self._insert_to_postgres(data):
                            await self._cleanup_redis(sid)
                            log.info(
                                f"✅ Archived: {sid} ({data['total_messages']} msgs)")
                            return True
                    except Exception as e:
                        if attempt < MAX_RETRIES:
                            log.warning(
                                f"⚠️ Retry {attempt}/{MAX_RETRIES} for {sid}: {e}")
                            await asyncio.sleep(1 * attempt)  # Backoff
                        else:
                            log.error(
                                f"❌ Failed after {MAX_RETRIES} attempts: {sid} - {e}")
                return False
            finally:
                await self.release_lock(sid)

    # ---------- POSTGRES ----------
    async def _insert_to_postgres(self, s: Dict) -> bool:
        async with postgres.acquire() as conn:
            async with conn.transaction():
                ts = now_ist()
                await conn.execute("""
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
                """, s["session_id"], s["created_at"], ts, s["last_activity"], ts, s["summary"],
                    s["user_message_count"], s["total_messages"], s["input_tokens"], s["output_tokens"])

                for i in range(0, len(s["messages"]), self.batch_size):
                    batch = s["messages"][i:i + self.batch_size]
                    values = [(s["session_id"], i + j, m.get("role"), m.get("content"),
                               m.get("tokens", {}).get("input", 0), m.get(
                                   "tokens", {}).get("output", 0),
                               parse_dt(m.get("timestamp")) or ts, ts, ts) for j, m in enumerate(batch)]
                    await conn.executemany("""
                        INSERT INTO session_messages (session_id, message_order, role, content,
                            input_tokens, output_tokens, message_timestamp, created_on, updated_on)
                        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)
                        ON CONFLICT (session_id, message_order) DO NOTHING
                    """, values)
        return True

    # ---------- REDIS CLEANUP ----------
    async def _cleanup_redis(self, sid: str):
        self.redis.setex(self.key("archived", sid),
                         self.retention_days * 86400, "1")
        self.redis.delete(
            self.key("messages", sid), self.key(
                "summary", sid), self.key("count", sid),
            self.key("user_count", sid), self.key(
                "last_summarized_index", sid),
            self.key("last_activity", sid), self.key("created_at", sid)
        )

    # ---------- MAIN LOOP ----------
    async def run_archive_cycle(self):
        try:
            sessions = await self.find_inactive_sessions()
            if not sessions:
                log.info("No inactive sessions found")
                return
            log.info(f"🔍 Found {len(sessions)} inactive session(s)")
            await asyncio.gather(*[self.archive_session(s) for s in sessions], return_exceptions=True)
        except Exception as e:
            log.error(f"❌ Cycle error: {e}")

    async def run_continuously(self):
        log.info("🚀 Archive worker started")
        while not self.shutdown_event.is_set():
            await self.run_archive_cycle()
            try:
                await asyncio.wait_for(self.shutdown_event.wait(), timeout=WORKER_INTERVAL_SECONDS)
            except asyncio.TimeoutError:
                pass  # Normal timeout, continue loop
        log.info("Graceful shutdown complete")


if __name__ == "__main__":
    asyncio.run(ArchiveWorker().run_continuously())