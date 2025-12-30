"""
Background Worker for Archiving Inactive Sessions from Redis to PostgreSQL

Features:
- Scans Redis for sessions with inactivity > threshold
- Uses distributed locking (Redis SETNX) to prevent race conditions
- Batch inserts messages (50 per batch)
- Idempotent archive operations
- Soft delete from Redis (mark as archived, keep for retention period)

"""
import os
import sys
import json
import asyncio
from datetime import datetime, timedelta, timezone
from typing import List, Dict, Optional
from dotenv import load_dotenv
from connection import RedisConnectionPool, postgres

# Indian Standard Time (IST) - UTC+5:30
IST = timezone(timedelta(hours=5, minutes=30))

load_dotenv()

# ==================== CONFIGURATION ====================
SESSION_INACTIVITY_MINUTES = int(os.getenv("SESSION_INACTIVITY_MINUTES"))
ARCHIVE_BATCH_SIZE = int(os.getenv("ARCHIVE_BATCH_SIZE"))
REDIS_ARCHIVE_RETENTION_DAYS = int(os.getenv("REDIS_ARCHIVE_RETENTION_DAYS"))
WORKER_INTERVAL_SECONDS = int(os.getenv("ARCHIVE_WORKER_INTERVAL_SECONDS"))


class ArchiveWorker:
    """
    Background worker that archives inactive sessions from Redis to PostgreSQL.
    """
    
    def __init__(self):
        self.redis = RedisConnectionPool.get_client()
        self.inactivity_threshold = timedelta(minutes=SESSION_INACTIVITY_MINUTES)
        self.batch_size = ARCHIVE_BATCH_SIZE
        self.retention_days = REDIS_ARCHIVE_RETENTION_DAYS
        
    async def find_inactive_sessions(self) -> List[str]:
        """
        Find all sessions with last_activity older than threshold.
        Scans Redis keys matching pattern 'last_activity:*'
        """
        inactive_sessions = []
        cutoff_time = datetime.now(IST) - self.inactivity_threshold
        
        try:
            # Get all last_activity keys
            pattern = "last_activity:*"
            cursor = 0
            
            while True:
                cursor, keys = self.redis.scan(cursor, match=pattern, count=100)
                
                for key in keys:
                    # Handle both string and bytes
                    key_str = key.decode() if isinstance(key, bytes) else key
                    session_id = key_str.replace("last_activity:", "")
                    
                    # Get last activity timestamp
                    last_activity_str = self.redis.get(key_str)
                    if not last_activity_str:
                        continue
                    
                    try:
                        last_activity = datetime.fromisoformat(last_activity_str)
                        if last_activity < cutoff_time:
                            inactive_sessions.append(session_id)
                    except (ValueError, TypeError):
                        # Invalid timestamp, skip
                        continue
                
                if cursor == 0:
                    break
                    
        except Exception as e:
            print(f"⚠️ Error finding inactive sessions: {e}")
            
        return inactive_sessions
    
    async def acquire_lock(self, session_id: str) -> bool:
        """
        Acquire distributed lock using Redis SETNX.
        Returns True if lock acquired, False otherwise.
        """
        lock_key = f"archive_lock:{session_id}"
        lock_ttl = 300  # 5 minutes
        
        try:
            # SETNX with expiration
            result = self.redis.set(lock_key, "1", nx=True, ex=lock_ttl)
            return result is True
        except Exception as e:
            print(f"⚠️ Error acquiring lock for {session_id}: {e}")
            return False
    
    async def release_lock(self, session_id: str):
        """Release distributed lock."""
        lock_key = f"archive_lock:{session_id}"
        try:
            self.redis.delete(lock_key)
        except Exception as e:
            print(f"⚠️ Error releasing lock for {session_id}: {e}")
    
    async def is_already_archived(self, session_id: str) -> bool:
        """
        Check if session is already archived in PostgreSQL.
        Idempotency check.
        """
        try:
            async with postgres.acquire() as conn:
                result = await conn.fetchval(
                    "SELECT session_id FROM sessions WHERE session_id = $1",
                    session_id
                )
                return result is not None
        except Exception as e:
            print(f"⚠️ Error checking archive status for {session_id}: {e}")
            # If check fails, assume not archived (safer to retry)
            return False
    
    async def get_session_data_from_redis(self, session_id: str) -> Optional[Dict]:
        """
        Fetch all session data from Redis.
        Returns dict with messages, summary, stats, etc.
        """
        try:
            print(f"\n📥 FETCHING DATA FROM REDIS for session: {session_id}")
            print(f"   Keys to fetch:")
            print(f"   - messages:list:{session_id}")
            print(f"   - summary:{session_id}")
            print(f"   - count:{session_id}")
            print(f"   - user_count:{session_id}")
            print(f"   - last_activity:{session_id}")
            print(f"   - created_at:{session_id}")
            print(f"   - last_summarized_index:{session_id}")
            
            # Fetch all data in parallel using pipeline
            pipe = self.redis.pipeline()
            pipe.lrange(f"messages:list:{session_id}", 0, -1)
            pipe.get(f"summary:{session_id}")
            pipe.get(f"count:{session_id}")
            pipe.get(f"user_count:{session_id}")
            pipe.get(f"last_activity:{session_id}")
            pipe.get(f"created_at:{session_id}")
            pipe.get(f"last_summarized_index:{session_id}")
            
            results = pipe.execute()
            
            print(f"\n📊 REDIS RAW RESULTS:")
            print(f"   messages_json count: {len(results[0]) if results[0] else 0}")
            print(f"   summary: {results[1][:100] if results[1] else 'None'}...")
            print(f"   count: {results[2]}")
            print(f"   user_count: {results[3]}")
            print(f"   last_activity: {results[4]}")
            print(f"   created_at: {results[5]}")
            print(f"   last_summarized_index: {results[6]}")
            
            messages_json = results[0] or []
            summary = results[1]
            stored_count = int(results[2] or 0)
            user_count = int(results[3] or 0)
            last_activity_str = results[4]
            created_at_str = results[5]
            last_summarized_index_str = results[6]
            
            # Parse messages
            messages = []
            if messages_json:
                for msg_json in messages_json:
                    try:
                        messages.append(json.loads(msg_json))
                    except json.JSONDecodeError:
                        continue
            
            # Validate count consistency
            actual_count = len(messages)
            if stored_count != actual_count and stored_count > 0:
                print(f"⚠️ Count mismatch for {session_id}: stored={stored_count}, actual={actual_count}")
            total_count = actual_count  # Use actual as source of truth
            
            # Parse timestamps (ensure IST timezone)
            last_activity = None
            if last_activity_str:
                try:
                    last_activity = datetime.fromisoformat(last_activity_str)
                    # Ensure timezone-aware (IST)
                    if last_activity.tzinfo is None:
                        last_activity = last_activity.replace(tzinfo=IST)
                except (ValueError, TypeError):
                    pass
            
            created_at = None
            if created_at_str:
                try:
                    created_at = datetime.fromisoformat(created_at_str)
                    # Ensure timezone-aware (IST)
                    if created_at.tzinfo is None:
                        created_at = created_at.replace(tzinfo=IST)
                except (ValueError, TypeError):
                    pass
            
            # Parse last_summarized_index
            last_summarized_index = None
            if last_summarized_index_str:
                try:
                    last_summarized_index = int(last_summarized_index_str)
                except (ValueError, TypeError):
                    pass
            
            # Calculate token totals
            total_tokens = sum(m.get('tokens', {}).get('total', 0) for m in messages)
            input_tokens = sum(m.get('tokens', {}).get('input', 0) for m in messages)
            output_tokens = sum(m.get('tokens', {}).get('output', 0) for m in messages)
            
            # Calculate actual user message count (in case counter is off)
            actual_user_count = len([m for m in messages if m.get('role', '').lower() == 'user'])
            
            session_data = {
                "session_id": session_id,
                "messages": messages,
                "summary": summary,
                "total_messages": total_count,
                "user_message_count": user_count or actual_user_count,
                "total_tokens": total_tokens,
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "last_activity": last_activity or datetime.now(IST),
                "created_at": created_at or datetime.now(IST),
                "last_summarized_index": last_summarized_index
            }
            
            print(f"\n✅ PARSED SESSION DATA:")
            print(f"   session_id: {session_data['session_id']}")
            print(f"   total_messages: {session_data['total_messages']}")
            print(f"   user_message_count: {session_data['user_message_count']}")
            print(f"   assistant_message_count: {session_data['total_messages'] - session_data['user_message_count']}")
            print(f"   total_tokens: {session_data['total_tokens']} (input: {session_data['input_tokens']}, output: {session_data['output_tokens']})")
            print(f"   summary: {session_data['summary'][:100] if session_data['summary'] else 'None'}...")
            print(f"   created_at: {session_data['created_at']}")
            print(f"   last_activity: {session_data['last_activity']}")
            print(f"   last_summarized_index: {session_data['last_summarized_index']}")
            print(f"   messages[0]: {messages[0] if messages else 'No messages'}")
            
            return session_data
            
        except Exception as e:
            print(f"⚠️ Error fetching Redis data for {session_id}: {e}")
            return None
    
    async def archive_session(self, session_id: str) -> bool:
        """
        Archive a single session from Redis to PostgreSQL.
        Returns True if successful, False otherwise.
        """
        print(f"\n{'='*80}")
        print(f"🔄 ARCHIVING SESSION: {session_id}")
        print(f"{'='*80}")
        
        # Acquire lock FIRST (prevents race conditions)
        print(f"\n🔒 Attempting to acquire lock...")
        if not await self.acquire_lock(session_id):
            print(f"❌ Could not acquire lock for {session_id}, skipping")
            return False
        
        print(f"✅ Lock acquired for {session_id}")
        
        try:
            # Check if already archived AFTER acquiring lock
            print(f"\n🔍 Checking if already archived in PostgreSQL...")
            if await self.is_already_archived(session_id):
                print(f"⏭️  Session {session_id} already archived, skipping")
                return True
            
            print(f"✅ Session not yet archived, proceeding...")
            
            # Fetch data from Redis
            session_data = await self.get_session_data_from_redis(session_id)
            if not session_data:
                print(f"❌ No data found for session {session_id}")
                return False
            
            # Archive to PostgreSQL
            success = await self._insert_to_postgres(session_data)
            
            if success:
                # Mark as archived in Redis and cleanup
                await self._mark_archived_in_redis(session_id)
                print(f"\n{'='*80}")
                print(f"✅ SUCCESSFULLY ARCHIVED SESSION: {session_id}")
                print(f"{'='*80}\n")
            else:
                print(f"\n{'='*80}")
                print(f"❌ FAILED TO ARCHIVE SESSION: {session_id}")
                print(f"{'='*80}\n")
            
            return success
            
        finally:
            # Always release lock
            print(f"\n🔓 Releasing lock for {session_id}")
            await self.release_lock(session_id)
    
    async def _insert_to_postgres(self, session_data: Dict) -> bool:
        """
        Insert session data into PostgreSQL.
        Uses batch inserts for messages (50 per batch).
        """
        try:
            print(f"\n💾 INSERTING TO POSTGRESQL:")
            print(f"   session_id: {session_data['session_id']}")
            
            async with postgres.acquire() as conn:
                async with conn.transaction():
                    # Prepare data for insertion
                    assistant_message_count = session_data['total_messages'] - session_data['user_message_count']
                    archive_timestamp = datetime.now(IST)
                    
                    print(f"\n📋 SESSIONS TABLE (HEADER) DATA:")
                    print(f"   session_id: {session_data['session_id']}")
                    print(f"   session_started_at: {session_data['created_at']}")
                    print(f"   created_on: {archive_timestamp} (archive timestamp)")
                    print(f"   last_activity_at: {session_data['last_activity']}")
                    print(f"   updated_on: {archive_timestamp}")
                    print(f"   summary: {session_data['summary'][:100] if session_data['summary'] else 'None'}...")
                    print(f"   user_message_count: {session_data['user_message_count']}")
                    print(f"   total_message_count: {session_data['total_messages']}")
                    print(f"   assistant_message_count: {assistant_message_count} (auto-calculated by DB)")
                    print(f"   total_input_tokens: {session_data['input_tokens']}")
                    print(f"   total_output_tokens: {session_data['output_tokens']}")
                    
                    # Insert session metadata (header)
                    # NOTE: assistant_message_count is a GENERATED COLUMN - don't insert it
                    await conn.execute(
                        """
                        INSERT INTO sessions (
                            session_id, 
                            session_started_at, 
                            created_on, 
                            last_activity_at, 
                            updated_on,
                            summary, 
                            user_message_count, 
                            total_message_count,
                            total_input_tokens, 
                            total_output_tokens
                        ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
                        ON CONFLICT (session_id) DO UPDATE SET
                            last_activity_at = EXCLUDED.last_activity_at,
                            updated_on = EXCLUDED.updated_on,
                            summary = EXCLUDED.summary,
                            user_message_count = EXCLUDED.user_message_count,
                            total_message_count = EXCLUDED.total_message_count,
                            total_input_tokens = EXCLUDED.total_input_tokens,
                            total_output_tokens = EXCLUDED.total_output_tokens
                        """,
                        session_data["session_id"],
                        session_data["created_at"],           # session_started_at
                        archive_timestamp,                    # created_on (archive timestamp)
                        session_data["last_activity"],        # last_activity_at
                        archive_timestamp,                    # updated_on
                        session_data["summary"],              # summary
                        session_data["user_message_count"],   # user_message_count
                        session_data["total_messages"],       # total_message_count
                        session_data["input_tokens"],         # total_input_tokens
                        session_data["output_tokens"]         # total_output_tokens
                    )
                    
                    print(f"   ✅ Session header inserted/updated")
                    
                    # Insert messages in batches (lines)
                    messages = session_data["messages"]
                    if messages:
                        print(f"\n📨 SESSION_MESSAGES TABLE (LINES) DATA:")
                        print(f"   Total messages to insert: {len(messages)}")
                        print(f"   Batch size: {self.batch_size}")
                        print(f"   Number of batches: {(len(messages) + self.batch_size - 1) // self.batch_size}")
                        
                        # Split into batches
                        batch_num = 1
                        for i in range(0, len(messages), self.batch_size):
                            batch = messages[i:i + self.batch_size]
                            print(f"   Batch {batch_num}: messages {i} to {i + len(batch) - 1}")
                            await self._insert_message_batch(conn, session_data["session_id"], batch, i)
                            batch_num += 1
                        
                        print(f"   ✅ All {len(messages)} messages inserted")
                    else:
                        print(f"   ⚠️ No messages to insert")
                    
                    print(f"\n✅ PostgreSQL insert completed successfully")
                    return True
                    
        except Exception as e:
            print(f"⚠️  Error inserting to PostgreSQL: {e}")
            return False
        
    async def _insert_message_batch(self, conn, session_id: str, messages: List[Dict], start_index: int):
        """
        Insert a batch of messages using bulk INSERT.
        """
        if not messages:
            return
        
        # Prepare values for bulk insert
        values = []
        for idx, msg in enumerate(messages):
            message_order = start_index + idx
            role = msg.get('role', 'unknown')
            content = msg.get('content', '')
            timestamp_str = msg.get('timestamp')
            
            # Parse timestamp (ensure IST)
            try:
                if timestamp_str:
                    timestamp = datetime.fromisoformat(timestamp_str)
                    # Ensure timezone-aware (IST)
                    if timestamp.tzinfo is None:
                        timestamp = timestamp.replace(tzinfo=IST)
                else:
                    timestamp = datetime.now(IST)
            except (ValueError, TypeError):
                timestamp = datetime.now(IST)
            
            tokens = msg.get('tokens', {})
            input_tokens = tokens.get('input', 0)
            output_tokens = tokens.get('output', 0)
            
            values.append((
                session_id,              # session_id
                message_order,           # message_order
                role,                    # role
                content,                 # content
                input_tokens,            # input_tokens
                output_tokens,           # output_tokens
                timestamp,               # message_timestamp
                datetime.now(IST),       # created_on
                datetime.now(IST)        # updated_on
            ))
            
            # Log first and last message in batch for debugging
            if idx == 0:
                print(f"      First message in batch:")
                print(f"         order: {message_order}, role: {role}")
                print(f"         content: {content[:50]}...")
                print(f"         tokens: in={input_tokens}, out={output_tokens}")
                print(f"         timestamp: {timestamp}")
            elif idx == len(messages) - 1:
                print(f"      Last message in batch:")
                print(f"         order: {message_order}, role: {role}")
                print(f"         content: {content[:50]}...")
                print(f"         tokens: in={input_tokens}, out={output_tokens}")
        
        # Bulk insert using executemany
        await conn.executemany(
            """
            INSERT INTO session_messages (
                session_id, 
                message_order, 
                role, 
                content, 
                input_tokens, 
                output_tokens,
                message_timestamp,
                created_on,
                updated_on
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
            ON CONFLICT (session_id, message_order) DO NOTHING
            """,
            values
        )
    
    async def _mark_archived_in_redis(self, session_id: str):
        """
        Mark session as archived in Redis and clean up keys to save memory.
        Matches the keys from memory_manager.py
        """
        try:
            archived_key = f"archived:{session_id}"
            retention_seconds = self.retention_days * 86400
            
            print(f"\n🗑️  CLEANING UP REDIS:")
            print(f"   Setting archived flag: {archived_key} (TTL: {self.retention_days} days)")
            
            # Set archived flag with retention TTL
            self.redis.setex(archived_key, retention_seconds, "1")
            
            # Clean up all session keys to free memory
            keys_to_delete = [
                f"messages:list:{session_id}",
                f"summary:{session_id}",
                f"count:{session_id}",
                f"user_count:{session_id}",
                f"last_summarized_index:{session_id}",
                f"summary_in_progress:{session_id}",
                f"last_activity:{session_id}",
                f"created_at:{session_id}"
            ]
            
            print(f"   Deleting keys:")
            for key in keys_to_delete:
                print(f"      - {key}")
            
            pipe = self.redis.pipeline()
            pipe.delete(*keys_to_delete)
            result = pipe.execute()
            
            deleted_count = result[0]
            print(f"   ✅ Deleted {deleted_count} keys from Redis")
            print(f"   📝 Session {session_id} marked as archived")
            
        except Exception as e:
            print(f"⚠️  Error marking archived in Redis: {e}")
    
    async def run_archive_cycle(self):
        """
        Run one archive cycle: find inactive sessions and archive them.
        """
        print(f"\n🔄 Starting archive cycle at {datetime.now(IST)}")
        
        # Find inactive sessions
        inactive_sessions = await self.find_inactive_sessions()
        print(f"📊 Found {len(inactive_sessions)} inactive sessions")
        
        if not inactive_sessions:
            return
        
        # Archive each session
        success_count = 0
        fail_count = 0
        
        for session_id in inactive_sessions:
            try:
                success = await self.archive_session(session_id)
                if success:
                    success_count += 1
                else:
                    fail_count += 1
            except Exception as e:
                print(f"❌ Error archiving {session_id}: {e}")
                fail_count += 1
        
        print(f"✅ Archive cycle complete: {success_count} succeeded, {fail_count} failed")
    
    async def run_continuously(self):
        """
        Run archive worker continuously with interval.
        """
        print(f"🚀 Archive worker started")
        print(f"   Timezone: IST (UTC+5:30)")
        print(f"   Inactivity threshold: {SESSION_INACTIVITY_MINUTES} minutes")
        print(f"   Batch size: {ARCHIVE_BATCH_SIZE} messages")
        print(f"   Retention: {REDIS_ARCHIVE_RETENTION_DAYS} days")
        print(f"   Interval: {WORKER_INTERVAL_SECONDS} seconds")
        
        while True:
            try:
                await self.run_archive_cycle()
            except Exception as e:
                print(f"❌ Error in archive cycle: {e}")
            
            # Wait for next cycle
            await asyncio.sleep(WORKER_INTERVAL_SECONDS)


# ==================== MAIN ENTRY POINT ====================
async def main():
    """Main entry point for running the archive worker."""
    worker = ArchiveWorker()
    await worker.run_continuously()


if __name__ == "__main__":
    asyncio.run(main())