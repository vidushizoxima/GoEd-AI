"""
Archive Worker - Session Archival Orchestrator

Orchestrates the archival of inactive chat sessions from Redis to:
- PostgreSQL (primary storage)
- Dataverse (CRM integration)

Features:
- LLM-based final summary generation
- Batch processing for efficiency
- Graceful shutdown handling
"""
import os
import sys
import json
import asyncio
import signal
import logging
from datetime import timedelta
from typing import List, Dict, Optional
from dotenv import load_dotenv

from connection import RedisConnectionPool, postgres, dataverse, llm
from postgres_ops import archive_to_postgres
from dataverse_ops import archive_to_dataverse
from llm_ops import batch_summarize_sessions
from utils import now_ist, parse_dt

# ==================== CONFIG ====================
load_dotenv()

SESSION_INACTIVITY_MINUTES = int(os.getenv("SESSION_INACTIVITY_MINUTES"))
ARCHIVE_BATCH_SIZE = int(os.getenv("ARCHIVE_BATCH_SIZE"))
WORKER_INTERVAL_SECONDS = int(os.getenv("ARCHIVE_WORKER_INTERVAL_SECONDS"))
ARCHIVED_KEY_TTL_SECONDS = 2 * 3600  # 2 hours - Redis auto-expires archived:{sid} keys
MAX_PARALLEL_ARCHIVES = 10
MAX_RETRIES = 3
LLM_CONCURRENCY = 5  # Max concurrent LLM summarization calls

# ==================== LOGGING ====================
# Use StreamHandler with explicit flush to avoid buffering issues
handler = logging.StreamHandler(sys.stdout)
handler.setFormatter(logging.Formatter(
    "%(asctime)s | %(levelname)-7s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
))
handler.flush = sys.stdout.flush  # Force immediate flush
logging.basicConfig(level=logging.INFO, handlers=[handler])
log = logging.getLogger("archive_worker")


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
        "lead_id": "lead_id:{}",
        "summary_in_progress": "summary_in_progress:{}",
    }

    def __init__(self):
        self.redis = RedisConnectionPool.get_client()
        self.inactivity_threshold = timedelta(minutes=SESSION_INACTIVITY_MINUTES)
        self.batch_size = ARCHIVE_BATCH_SIZE
        self.semaphore = asyncio.Semaphore(MAX_PARALLEL_ARCHIVES)
        self.shutdown_event = asyncio.Event()
        self._setup_signal_handlers()

    def _setup_signal_handlers(self):
        """Handle graceful shutdown on SIGINT/SIGTERM."""
        for sig in (signal.SIGINT, signal.SIGTERM):
            signal.signal(sig, lambda s, f: self.shutdown_event.set())

    def key(self, name: str, sid: str) -> str:
        return self.KEYS[name].format(sid)

    # ---------- ASYNC REDIS HELPERS ----------
    async def _redis_scan(self, cursor: int, match: str, count: int):
        """Async wrapper for Redis SCAN."""
        return await asyncio.to_thread(self.redis.scan, cursor, match=match, count=count)

    async def _redis_get(self, key: str):
        """Async wrapper for Redis GET."""
        return await asyncio.to_thread(self.redis.get, key)

    async def _redis_set(self, key: str, value: str, **kwargs):
        """Async wrapper for Redis SET."""
        return await asyncio.to_thread(self.redis.set, key, value, **kwargs)

    async def _redis_setex(self, key: str, ttl: int, value: str):
        """Async wrapper for Redis SETEX."""
        return await asyncio.to_thread(self.redis.setex, key, ttl, value)

    async def _redis_delete(self, *keys: str):
        """Async wrapper for Redis DELETE."""
        return await asyncio.to_thread(self.redis.delete, *keys)

    async def _redis_pipeline_execute(self, pipe):
        """Async wrapper for pipeline execution."""
        return await asyncio.to_thread(pipe.execute)

    # ---------- SESSION DISCOVERY ----------
    async def find_inactive_sessions(self) -> List[str]:
        cutoff = now_ist() - self.inactivity_threshold
        inactive = []
        cursor = 0
        while True:
            cursor, keys = await self._redis_scan(cursor, "last_activity:*", 200)
            for key in keys:
                key = key.decode() if isinstance(key, bytes) else key
                session_id = key.split("last_activity:")[-1]
                last_activity = parse_dt(await self._redis_get(key))
                if last_activity and last_activity < cutoff:
                    inactive.append(session_id)
            if cursor == 0:
                break
        return inactive

    # NOTE: Archived session cleanup is now automatic via Redis TTL (2 hours)
    # No manual cleanup needed - keys expire automatically

    # ---------- LOCKING ----------
    async def acquire_lock(self, sid: str) -> bool:
        result = await self._redis_set(self.key("lock", sid), "1", nx=True, ex=300)
        return result is True

    async def release_lock(self, sid: str):
        await self._redis_delete(self.key("lock", sid))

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
        pipe.get(self.key("lead_id", sid))
        pipe.get(self.key("last_summarized_index", sid))

        results = await self._redis_pipeline_execute(pipe)
        messages_raw, summary, user_count, last_act, created, lead_id, last_summarized_idx = results

        messages = [json.loads(m) for m in (messages_raw or []) if m]
        actual_user_count = sum(1 for m in messages if m.get("role") == "user")

        u_count = int(user_count) if user_count else actual_user_count
        total_msg = len(messages)

        return {
            "session_id": sid,
            "messages": messages,
            "summary": summary,
            "last_summarized_index": int(last_summarized_idx) if last_summarized_idx else None,
            "lead_id": lead_id,
            "total_messages": total_msg,
            "user_message_count": u_count,
            "assistant_message_count": total_msg - u_count,
            "input_tokens": sum(m.get("tokens", {}).get("input", 0) for m in messages),
            "output_tokens": sum(m.get("tokens", {}).get("output", 0) for m in messages),
            "created_at": parse_dt(created) or now_ist(),
            "last_activity": parse_dt(last_act) or now_ist(),
        }

    # ---------- ARCHIVE WITH RETRY ----------
    async def archive_session_with_data(self, data: Dict) -> bool:
        """
        Archive a session using pre-fetched and pre-summarized data.
        Summary is already generated via batch_summarize_sessions().
        """
        sid = data["session_id"]
        
        async with self.semaphore:
            if not await self.acquire_lock(sid):
                return False
            try:
                # 1. Check if already archived
                if await self.is_already_archived(sid):
                    log.info(f"⏩ Session {sid} already in Postgres. Cleaning Redis...")
                    await self._cleanup_redis(sid)
                    return True

                for attempt in range(1, MAX_RETRIES + 1):
                    try:
                        log.info(f"🔄 Archival Attempt {attempt} for {sid}...")

                        # 2. Archive to Postgres (Priority 1)
                        pg_success = await archive_to_postgres(postgres, data, self.batch_size)

                        # 3. Archive to Dataverse (Priority 2)
                        dv_success = await archive_to_dataverse(dataverse, data)

                        if pg_success:
                            await self._cleanup_redis(sid)
                            status_msg = "SUCCESS" if dv_success else "FAILED"
                            log.info(f"🏁 Cycle Complete: {sid} | Postgres: OK | Dataverse: {status_msg}")
                            return True
                        else:
                            raise Exception("PostgreSQL insertion returned False")

                    except Exception as e:
                        log.error(f"❌ Attempt {attempt} failed: {str(e)}")
                        if attempt < MAX_RETRIES:
                            await asyncio.sleep(2)
                        else:
                            log.error(f"💀 All retries failed for {sid}")
                return False
            finally:
                await self.release_lock(sid)

    # ---------- REDIS CLEANUP ----------
    async def _cleanup_redis(self, sid: str):
        """Clean up all session keys from Redis after archival."""
        # Set archived marker with 2hr TTL - auto-expires, no cleanup scheduler needed
        await self._redis_setex(self.key("archived", sid), ARCHIVED_KEY_TTL_SECONDS, "1")
        await self._redis_delete(
            self.key("messages", sid),
            self.key("summary", sid),
            self.key("count", sid),
            self.key("user_count", sid),
            self.key("last_summarized_index", sid),
            self.key("last_activity", sid),
            self.key("created_at", sid),
            self.key("lead_id", sid),
            self.key("summary_in_progress", sid),
        )

    # ---------- MAIN LOOP ----------
    async def run_archive_cycle(self):
        try:
            await self._archive_inactive_sessions()
        except Exception as e:
            log.error(f"❌ Cycle error: {e}")

    async def _archive_inactive_sessions(self):
        """Find and archive inactive sessions with batch summarization."""
        sessions = await self.find_inactive_sessions()
        if not sessions:
            log.info("No inactive sessions found")
            return

        log.info(f"🔍 Found {len(sessions)} inactive session(s)")

        # Fetch all session data
        session_data_list = []
        for sid in sessions:
            data = await self.get_session_data(sid)
            if data and data["messages"]:
                session_data_list.append(data)

        if not session_data_list:
            return

        # Batch summarize all sessions with concurrency control
        try:
            await batch_summarize_sessions(llm, postgres, session_data_list, LLM_CONCURRENCY)
        except Exception as e:
            log.error(f"⚠️ Batch summarization failed: {e}. Proceeding with archival...")
            # Set fallback summary for sessions without one
            for data in session_data_list:
                if not data.get("summary"):
                    data["summary"] = "Summary generation failed."

        # Archive each session with pre-summarized data
        await asyncio.gather(
            *[self.archive_session_with_data(data) for data in session_data_list],
            return_exceptions=True
        )

    async def run_continuously(self):
        log.info("🚀 Archive worker started")
        while not self.shutdown_event.is_set():
            await self.run_archive_cycle()
            try:
                await asyncio.wait_for(
                    self.shutdown_event.wait(), timeout=WORKER_INTERVAL_SECONDS
                )
            except asyncio.TimeoutError:
                pass
        log.info("Graceful shutdown complete")


if __name__ == "__main__":
    asyncio.run(ArchiveWorker().run_continuously())
