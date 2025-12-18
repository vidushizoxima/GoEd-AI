import json
import os
from datetime import datetime
from typing import List, Dict, Optional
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
            # Verify connection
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
    """
    Production-grade session analytics manager.
    
    ✓ Stores accurate token counts using LLM usage_metadata
    ✓ Uses Redis Lists (LPUSH/LRANGE) for efficient message storage - NOT full JSON
    ✓ Fetches only last 3 messages for context (O(1) with LRANGE -3 -1)
    ✓ Summarization triggered ONCE every 5 messages (not after every message)
    ✓ Single summarization logic (no duplication with main.py)
    ✓ Background summarization with asyncio.create_task()
    """

    def __init__(self, session_id: str):
        """Initialize message manager for a session."""
        self.session_id = session_id
        self.redis = RedisConnectionPool.get_client()

        # ✓ Redis keys for this session
        # Using "messages_list" for Redis List (LPUSH/LRANGE) - efficient!
        self.messages_list_key = f"messages:list:{session_id}"
        self.summary_key = f"summary:{session_id}"
        self.message_count_key = f"count:{session_id}"
        self.summary_index_key = f"summary_index:{session_id}"
        self.session_metadata_key = f"metadata:{session_id}"
        self.token_stats_key = f"tokens:{session_id}"
        self.tool_usage_key = f"tools:{session_id}"

        # Configuration
        self.messages_before_summary = 5  # ✓ Summarize EVERY 5 messages (not every message)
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
        
        ✓ Uses Redis List (LPUSH) for O(1) append - NOT deserializing full JSON!
        ✓ Triggers summarization every 5 messages (not every message)
        
        Args:
            role: "user" or "assistant"
            content: Message content
            usage_metadata: Token data from LLM response
            
        Returns:
            Message metadata dict
        """
        message = {
            "timestamp": datetime.now().isoformat(),
            "role": role,
            "content": content
        }

        # ✓ Use exact token counting from LLM metadata
        if usage_metadata:
            message["input_tokens"] = usage_metadata.get("input_tokens", 0)
            message["output_tokens"] = usage_metadata.get("output_tokens", 0)
            message["total_tokens"] = usage_metadata.get("total_tokens", 0)
        else:
            message["input_tokens"] = 0
            message["output_tokens"] = 0
            message["total_tokens"] = 0

        # ✓ OPTIMIZATION: Use Redis List with LPUSH (O(1)) instead of full JSON
        # LPUSH adds to head (newest first), LRANGE -3 -1 gets last 3 efficiently
        self.redis.lpush(
            self.messages_list_key,
            json.dumps(message)
        )
        self.redis.expire(self.messages_list_key, self.ttl)

        # Update token statistics
        self._update_token_stats(role, usage_metadata)

        # Increment message counter
        count = self.redis.incr(self.message_count_key)
        self.redis.expire(self.message_count_key, self.ttl)

        # Update last activity
        self._update_last_activity()

        # ✓ Check if summarization needed (EVERY 5 MESSAGES, not every message)
        summary_index = int(self.redis.get(self.summary_index_key) or 0)
        messages_since_summary = count - summary_index

        if messages_since_summary >= self.messages_before_summary:
            # ✓ FIX 2: Use asyncio.create_task() instead of background_tasks
            # Schedule background summarization WITHOUT blocking streaming
            asyncio.create_task(
                self._async_summarize(count)
            )

        return message

    def _update_token_stats(self, role: str, usage_metadata: Optional[Dict]):
        """Update cumulative token statistics with exact counts from LLM."""
        try:
            stats_json = self.redis.get(self.token_stats_key)
            if stats_json:
                stats = json.loads(stats_json)
            else:
                stats = {
                    "total_input": 0,
                    "total_output": 0,
                    "total_tokens": 0,
                    "user_messages": 0,
                    "assistant_messages": 0
                }

            # ✓ Track role explicitly
            if role == "user":
                stats["user_messages"] += 1
            elif role == "assistant":
                stats["assistant_messages"] += 1
                if usage_metadata:
                    stats["total_input"] += usage_metadata.get("input_tokens", 0)
                    stats["total_output"] += usage_metadata.get("output_tokens", 0)
                    stats["total_tokens"] += usage_metadata.get("total_tokens", 0)

            self.redis.setex(
                self.token_stats_key,
                self.ttl,
                json.dumps(stats)
            )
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

    def get_full_transcript(self) -> List[Dict]:
        """
        Retrieve complete session transcript from Redis.
        
        ✓ Uses LRANGE to get all messages from Redis List
        ✓ Reverses order because LPUSH adds newest first
        """
        try:
            # ✓ Get ALL messages from Redis List (LRANGE key 0 -1)
            message_jsons = self.redis.lrange(
                self.messages_list_key,
                0,
                -1
            )
            if not message_jsons:
                return []
            
            # LPUSH adds newest first, so reverse for chronological order
            messages = [json.loads(msg) for msg in reversed(message_jsons)]
            return messages
        except (json.JSONDecodeError, redis.RedisError) as e:
            print(f"Error retrieving transcript for session {self.session_id}: {e}")
            return []

    def get_context(self) -> str:
        """
        Get agent context: summary + recent messages from Redis.
        
        ✓ OPTIMIZATION: Uses LRANGE -3 -1 to fetch only last 3 messages (O(1))
        ✓ No need to deserialize entire transcript JSON!
        """
        try:
            # Get summary
            summary = self.redis.get(self.summary_key)

            # ✓ OPTIMIZATION: Get only LAST 3 messages using LRANGE -3 -1
            # This is O(1) - doesn't deserialize the entire transcript!
            recent_jsons = self.redis.lrange(
                self.messages_list_key,
                0,   # Most recent (added by LPUSH)
                2    # Get top 3
            )
            
            if recent_jsons:
                recent_messages = [json.loads(msg) for msg in recent_jsons]
                # Reverse for chronological order
                recent_messages.reverse()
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
        ✓ FIX 3: SINGLE summarization logic (no duplication with main.py)
        ✓ Background summarization with asyncio.create_task()
        ✓ Triggered ONCE every 5 messages (not after every message)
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

            # ✓ Call LLM asynchronously (non-blocking)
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

            # Get token stats
            token_stats_json = self.redis.get(self.token_stats_key)
            token_stats = json.loads(token_stats_json) if token_stats_json else {
                "total_input": 0,
                "total_output": 0,
                "total_tokens": 0,
                "user_messages": 0,
                "assistant_messages": 0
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
                    "total_calls": sum(tools.values()),
                    "tools_used": list(tools.keys()),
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