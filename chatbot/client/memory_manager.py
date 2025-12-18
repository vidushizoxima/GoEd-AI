import json
import os
from datetime import datetime
from typing import List, Dict, Optional, Tuple
import redis
import asyncio

# ==================== REDIS CONNECTION ====================

class RedisConnectionPool:
    """Singleton Redis connection pool with auto-retry."""

    _instance: Optional[redis.Redis] = None

    @classmethod
    def get_client(cls) -> redis.Redis:
        """Get or create Redis client with built-in connection pooling."""
        if cls._instance is None:
            cls._instance = redis.Redis(
                host=os.getenv("REDIS_HOST"),
                port=int(os.getenv("REDIS_PORT")),
                password=os.getenv("REDIS_PASSWORD"),
                ssl=True,
                socket_timeout=5,
                socket_connect_timeout=5,
                decode_responses=True,
                max_connections=50,
                health_check_interval=30
            )
            try:
                cls._instance.ping()
                print("✅ Redis connected successfully")
            except redis.ConnectionError as e:
                print(f"❌ Redis connection failed: {e}")
                raise

        return cls._instance

    @classmethod
    def close(cls):
        """Close Redis connection pool."""
        if cls._instance is not None:
            cls._instance.close()
            cls._instance = None


# ==================== MESSAGE MANAGER ====================

class RedisMessageManager:

    def __init__(self, session_id: str):
        """Initialize message manager for a session."""
        self.session_id = session_id
        self.redis = RedisConnectionPool.get_client()

        # ✅ Redis keys for this session
        # Using "messages_list" with RPUSH for natural append order
        self.messages_list_key = f"messages:list:{session_id}"
        self.summary_key = f"summary:{session_id}"
        self.message_count_key = f"count:{session_id}"
        self.summary_index_key = f"summary_index:{session_id}"
        self.session_metadata_key = f"metadata:{session_id}"
        self.token_stats_key = f"tokens:{session_id}"  # Now a Hash, not String
        self.tool_usage_key = f"tools:{session_id}"

        # Configuration
        self.messages_before_summary = 5
        self.ttl = 86400 * 7  # 7 days

        # Initialize session metadata if new
        self._initialize_session()

    def _initialize_session(self):
        """Initialize session metadata on first use."""
        if not self.redis.exists(self.session_metadata_key):
            metadata = {
                "created_at": datetime.now().isoformat(),
                "last_activity": datetime.now().isoformat()
            }
            self.redis.setex(
                self.session_metadata_key,
                self.ttl,
                json.dumps(metadata)
            )

    def _update_last_activity(self):
        """Update last activity timestamp."""
        try:
            metadata_json = self.redis.get(self.session_metadata_key)
            if metadata_json:
                metadata = json.loads(metadata_json)
                metadata["last_activity"] = datetime.now().isoformat()
                self.redis.setex(
                    self.session_metadata_key,
                    self.ttl,
                    json.dumps(metadata)
                )
        except Exception as e:
            print(f"Error updating last activity: {e}")

    async def add_message(self, role: str, content: str, usage_metadata: Optional[Dict] = None) -> Dict:
        """
        Add message to session transcript with exact token counting.
        
        ✅ Uses RPUSH for natural append order
        ✅ Uses Redis Hashes for atomic token stat updates
        ✅ Triggers summarization atomically (no race conditions)
        """
        message = {
            "timestamp": datetime.now().isoformat(),
            "role": role,
            "content": content
        }

        # Add token counts from LLM metadata
        if usage_metadata:
            message["input_tokens"] = usage_metadata.get("input_tokens", 0)
            message["output_tokens"] = usage_metadata.get("output_tokens", 0)
            message["total_tokens"] = usage_metadata.get("total_tokens", 0)
        else:
            message["input_tokens"] = 0
            message["output_tokens"] = 0
            message["total_tokens"] = 0

        # ✅ Use RPUSH instead of LPUSH (natural append order)
        self.redis.rpush(
            self.messages_list_key,
            json.dumps(message)
        )
        self.redis.expire(self.messages_list_key, self.ttl)

        # ✅ Update token stats using Hashes (atomic per field)
        self._update_token_stats(role, usage_metadata)

        # ✅ Check if summarization needed (atomically)
        should_summarize, current_count = self._should_summarize_atomic()

        # Update last activity
        self._update_last_activity()

        # Schedule background summarization WITHOUT blocking streaming
        if should_summarize:
            asyncio.create_task(
                self._async_summarize(current_count)
            )

        return message

    # ✅ RECOMMENDATION 1: Redis Transactions for atomic summarization check
    def _should_summarize_atomic(self) -> Tuple[bool, int]:
        """
        Atomically check and update summarization trigger using WATCH/MULTI/EXEC.
        
        Returns:
            Tuple of (should_summarize, current_count)
        """
        max_retries = 3
        retry_count = 0

        while retry_count < max_retries:
            try:
                pipeline = self.redis.pipeline()
                
                # WATCH the message counter to detect concurrent modifications
                pipeline.watch(self.message_count_key)
                
                # Read current values
                current_count_str = pipeline.get(self.message_count_key)
                current_count = int(current_count_str) if current_count_str else 0
                
                summary_index_str = self.redis.get(self.summary_index_key)
                summary_index = int(summary_index_str) if summary_index_str else 0
                
                messages_since_summary = current_count - summary_index
                should_summarize = messages_since_summary >= self.messages_before_summary
                
                # Begin transaction
                pipeline.multi()
                pipeline.incr(self.message_count_key)
                pipeline.expire(self.message_count_key, self.ttl)
                pipeline.execute()
                
                # Transaction succeeded
                return should_summarize, current_count + 1

            except redis.WatchError:
                # Another client modified the watched key, retry
                retry_count += 1
                if retry_count >= max_retries:
                    print(f"⚠️ Failed to acquire summarization lock after {max_retries} retries")
                    return False, -1
                continue

    # ✅ RECOMMENDATION 2: Redis Hashes for atomic token stat updates
    def _update_token_stats(self, role: str, usage_metadata: Optional[Dict]):
        """
        Update cumulative token statistics atomically using Redis Hashes.
        
        ✅ HINCRBY is atomic per field (no JSON serialization race conditions)
        ✅ O(1) operations instead of deserialize/modify/serialize cycle
        """
        try:
            # Track role explicitly using HINCRBY (atomic increment)
            if role == "user":
                self.redis.hincrby(self.token_stats_key, "user_messages", 1)
            elif role == "assistant":
                self.redis.hincrby(self.token_stats_key, "assistant_messages", 1)
                
                # Update token counts atomically
                if usage_metadata:
                    input_tokens = usage_metadata.get("input_tokens", 0)
                    output_tokens = usage_metadata.get("output_tokens", 0)
                    total_tokens = usage_metadata.get("total_tokens", 0)
                    
                    # Each HINCRBY is atomic, no race conditions
                    if input_tokens > 0:
                        self.redis.hincrby(
                            self.token_stats_key,
                            "total_input",
                            input_tokens
                        )
                    if output_tokens > 0:
                        self.redis.hincrby(
                            self.token_stats_key,
                            "total_output",
                            output_tokens
                        )
                    if total_tokens > 0:
                        self.redis.hincrby(
                            self.token_stats_key,
                            "total_tokens",
                            total_tokens
                        )
            
            # Set TTL on the Hash
            self.redis.expire(self.token_stats_key, self.ttl)
            
        except Exception as e:
            print(f"Error updating token stats: {e}")

    def track_tool_usage(self, tool_name: str):
        """Track tool usage in session."""
        try:
            tools_json = self.redis.get(self.tool_usage_key)
            if tools_json:
                tools = json.loads(tools_json)
            else:
                tools = {}

            tools[tool_name] = tools.get(tool_name, 0) + 1

            self.redis.setex(
                self.tool_usage_key,
                self.ttl,
                json.dumps(tools)
            )
        except Exception as e:
            print(f"Error tracking tool usage: {e}")

    # ✅ RECOMMENDATION 3: RPUSH + LRANGE -3 -1 for intuitive semantics
    def get_full_transcript(self) -> List[Dict]:
        """
        Retrieve complete session transcript from Redis.
        
        ✅ Uses LRANGE 0 -1 (all messages)
        ✅ Already in chronological order with RPUSH (no reverse needed)
        """
        try:
            # Get ALL messages from Redis List (0 to -1)
            message_jsons = self.redis.lrange(
                self.messages_list_key,
                0,
                -1
            )
            if not message_jsons:
                return []
            
            # Already in chronological order with RPUSH!
            # No need to reverse like we did with LPUSH
            messages = [json.loads(msg) for msg in message_jsons]
            return messages
            
        except (json.JSONDecodeError, redis.RedisError) as e:
            print(f"Error retrieving transcript for session {self.session_id}: {e}")
            return []

    def get_context(self) -> str:
        """
        Get agent context: summary + recent 3 messages from Redis.
        
        ✅ Uses LRANGE -3 -1 for last 3 messages (intuitive semantics)
        ✅ No reverse() needed because RPUSH appends in natural order
        ✅ O(1) operation - doesn't fetch entire transcript
        """
        try:
            # Get summary
            summary = self.redis.get(self.summary_key)

            # ✅ Get LAST 3 messages using LRANGE -3 -1
            # With RPUSH, this returns them in chronological order
            recent_jsons = self.redis.lrange(
                self.messages_list_key,
                -3,   # Start from 3rd from end
                -1    # To the last element
            )
            
            if recent_jsons:
                recent_messages = [json.loads(msg) for msg in recent_jsons]
                # NO REVERSE NEEDED! Already in chronological order with RPUSH
            else:
                recent_messages = []
            
            recent_text = "\n".join([
                f"{m['role'].upper()}: {m['content'][:100]}..."
                if len(m['content']) > 100
                else f"{m['role'].upper()}: {m['content']}"
                for m in recent_messages
            ])

            context = ""
            if summary:
                context = f"### Conversation Summary\n{summary}\n\n"

            if recent_text:
                context += f"### Recent Messages\n{recent_text}"

            return context if context else "No previous context."

        except redis.RedisError as e:
            print(f"Error getting context for session {self.session_id}: {e}")
            return "No previous context."

    async def _async_summarize(self, current_count: int):
        """
        Background summarization triggered atomically every 5 messages.
        
        ✅ Uses asyncio.create_task() for non-blocking execution
        ✅ Fetches transcript once and summarizes all new messages
        """
        try:
            messages = self.get_full_transcript()
            summary_index = int(self.redis.get(self.summary_index_key) or 0)
            messages_to_summarize = messages[summary_index:]

            if not messages_to_summarize:
                return

            # Format messages for LLM
            text_to_summarize = "\n".join([
                f"{m['role'].upper()}: {m['content']}"
                for m in messages_to_summarize
            ])

            # Get existing summary
            existing_summary = self.redis.get(self.summary_key) or "No previous summary"

            # Create summarization prompt
            summary_prompt = f"""You are a concise conversation summarizer. Combine the existing summary with new messages.

Existing Summary:
{existing_summary}

New Messages:
{text_to_summarize}

Provide a brief summary capturing:
- Key topics discussed
- User preferences/needs
- Important decisions or context

Keep it factual and concise (max 3 sentences)."""

            from client.config import llm
            from langchain_core.messages import HumanMessage

            # Call LLM asynchronously (non-blocking)
            response = await llm.ainvoke([HumanMessage(content=summary_prompt)])
            summary = response.content

            # Store summarized version in Redis with TTL
            self.redis.setex(
                self.summary_key,
                self.ttl,
                summary
            )

            # Update summary index
            self.redis.setex(
                self.summary_index_key,
                self.ttl,
                str(current_count)
            )

            print(
                f"✅ Summarized {len(messages_to_summarize)} messages "
                f"for session {self.session_id} (total: {current_count})"
            )

        except Exception as e:
            print(f"⚠️ Summarization error for session {self.session_id}: {e}")

    def get_session_analytics(self) -> Dict:
        """Get comprehensive session analytics with exact token counts from LLM."""
        try:
            # Get metadata
            metadata_json = self.redis.get(self.session_metadata_key)
            metadata = json.loads(metadata_json) if metadata_json else {}

            # ✅ Get token stats from Hash (no JSON deserialization needed)
            token_stats_dict = self.redis.hgetall(self.token_stats_key)
            token_stats = {
                "total_input": int(token_stats_dict.get("total_input", 0)),
                "total_output": int(token_stats_dict.get("total_output", 0)),
                "total_tokens": int(token_stats_dict.get("total_tokens", 0)),
                "user_messages": int(token_stats_dict.get("user_messages", 0)),
                "assistant_messages": int(token_stats_dict.get("assistant_messages", 0))
            }

            # Get tool usage
            tools_json = self.redis.get(self.tool_usage_key)
            tools = json.loads(tools_json) if tools_json else {}

            # Calculate totals
            total_tokens = token_stats["total_tokens"]
            total_messages = (
                token_stats["user_messages"] + token_stats["assistant_messages"]
            )

            # Calculate duration
            duration_minutes = 0
            if metadata.get("created_at") and metadata.get("last_activity"):
                created = datetime.fromisoformat(metadata["created_at"])
                last = datetime.fromisoformat(metadata["last_activity"])
                duration_minutes = int((last - created).total_seconds() / 60)

            return {
                "session_id": self.session_id,
                "created_at": metadata.get("created_at"),
                "last_activity": metadata.get("last_activity"),
                "duration_minutes": duration_minutes,

                "messages": {
                    "total": total_messages,
                    "user_messages": token_stats["user_messages"],
                    "assistant_messages": token_stats["assistant_messages"]
                },

                "tokens": {
                    "total_input": token_stats["total_input"],
                    "total_output": token_stats["total_output"],
                    "total": total_tokens,
                    "average_per_message": (
                        int(total_tokens / total_messages)
                        if total_messages > 0
                        else 0
                    )
                },

                "memory": {
                    "has_summary": bool(self.redis.get(self.summary_key)),
                    "messages_since_last_summary": (
                        int(self.redis.get(self.message_count_key) or 0) -
                        int(self.redis.get(self.summary_index_key) or 0)
                    ),
                    "transcript_size_bytes": (
                        sum(len(msg) for msg in self.redis.lrange(
                            self.messages_list_key, 0, -1
                        ))
                    )
                },

                "tools": {
                    "total_calls": sum(tools.values()) if tools else 0,
                    "tools_used": list(tools.keys()) if tools else [],
                    "usage_breakdown": tools
                }
            }
        except Exception as e:
            print(f"Error getting session analytics: {e}")
            return {"error": str(e)}

    def clear_session(self):
        """Delete all data for this session from Redis."""
        try:
            keys_to_delete = [
                self.messages_list_key,
                self.summary_key,
                self.message_count_key,
                self.summary_index_key,
                self.session_metadata_key,
                self.token_stats_key,
                self.tool_usage_key
            ]
            if keys_to_delete:
                self.redis.delete(*keys_to_delete)
            print(f"✅ Cleared session {self.session_id}")
        except redis.RedisError as e:
            print(f"Error clearing session: {e}")

    @staticmethod
    def close_redis():
        """Close Redis connection pool (call on application shutdown)."""
        RedisConnectionPool.close()