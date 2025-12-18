import json
import os
from datetime import datetime
from typing import List, Dict, Optional
import redis
from client.config import llm
from langchain_core.messages import HumanMessage

# =========================
# REDIS CONNECTION (PRODUCTION-READY)
# =========================
class RedisConnectionPool:
    """Singleton Redis connection pool with auto-retry."""
    
    _instance: Optional[redis.Redis] = None
    
    @classmethod
    def get_client(cls) -> redis.Redis:
        """Get or create Redis client with built-in connection pooling."""
        if cls._instance is None:
            cls._instance = redis.Redis(
                host=os.getenv("REDIS_HOST", "zx-n8n.redis.cache.windows.net"),
                port=int(os.getenv("REDIS_PORT", 6380)),
                password=os.getenv("REDIS_PASSWORD", ""),
                ssl=True,
                socket_timeout=5,
                socket_connect_timeout=5,
                decode_responses=True,
                max_connections=50,
                health_check_interval=30  # Health check every 30s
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

# =========================
# MESSAGE MANAGER
# =========================
class RedisMessageManager:
    """Production-grade session message storage with automatic summarization."""
    
    def __init__(self, session_id: str):
        """Initialize message manager for a session."""
        self.session_id = session_id
        self.redis = RedisConnectionPool.get_client()
        
        # Redis keys for this session
        self.full_transcript_key = f"transcript:full:{session_id}"
        self.summary_key = f"transcript:summary:{session_id}"
        self.message_count_key = f"transcript:count:{session_id}"
        self.summary_index_key = f"transcript:summary_index:{session_id}"
        
        # Configuration
        self.max_messages_before_summary = 5
        self.ttl = 86400 * 7  # 7 days
    
    async def add_message(self, role: str, content: str) -> Dict:
        """Add message to session transcript and trigger summarization if needed."""
        message = {
            "timestamp": datetime.now().isoformat(),
            "role": role,
            "content": content
        }
        
        # Get current transcript
        messages = self.get_full_transcript()
        messages.append(message)
        
        # Store updated transcript with TTL
        self.redis.setex(
            self.full_transcript_key,
            self.ttl,
            json.dumps(messages)
        )
        
        # Increment message counter
        count = self.redis.incr(self.message_count_key)
        self.redis.expire(self.message_count_key, self.ttl)
        
        # Check if summarization needed
        summary_index = int(self.redis.get(self.summary_index_key) or 0)
        messages_since_summary = count - summary_index
        
        if messages_since_summary >= self.max_messages_before_summary:
            await self.summarize_messages(messages, summary_index)
        
        return message
    
    def get_full_transcript(self) -> List[Dict]:
        """Retrieve complete session transcript from Redis."""
        try:
            transcript_json = self.redis.get(self.full_transcript_key)
            if not transcript_json:
                return []
            return json.loads(transcript_json)
        except (json.JSONDecodeError, redis.RedisError) as e:
            print(f"Error retrieving transcript for session {self.session_id}: {e}")
            return []
    
    def get_context(self) -> str:
        """Get agent context: summary + recent messages from Redis."""
        try:
            # Get summary
            summary = self.redis.get(self.summary_key)
            if summary:
                summary = summary if isinstance(summary, str) else summary.decode()
            
            # Get full transcript
            full_messages = self.get_full_transcript()
            
            # Get last 3 messages for immediate context
            recent = full_messages[-3:] if len(full_messages) > 3 else full_messages
            recent_text = "\n".join([
                f"{m['role'].upper()}: {m['content'][:100]}..." 
                if len(m['content']) > 100 
                else f"{m['role'].upper()}: {m['content']}"
                for m in recent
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
    
    async def summarize_messages(self, messages: List[Dict], start_index: int):
        """Summarize conversation asynchronously and store in Redis."""
        messages_to_summarize = messages[start_index:]
        
        if not messages_to_summarize:
            return
        
        # Format messages for LLM
        text_to_summarize = "\n".join([
            f"{m['role'].upper()}: {m['content']}" 
            for m in messages_to_summarize
        ])
        
        # Get existing summary from Redis
        try:
            existing_summary = self.redis.get(self.summary_key)
            if existing_summary:
                existing_summary = existing_summary if isinstance(existing_summary, str) else existing_summary.decode()
            else:
                existing_summary = "No previous summary"
        except redis.RedisError as e:
            print(f"Error retrieving existing summary: {e}")
            existing_summary = "No previous summary"
        
        # Create summarization prompt
        summary_prompt = f"""You are a concise conversation summarizer. Combine the existing summary with new messages.

Existing Summary:
{existing_summary}

New Messages:
{text_to_summarize}

Provide a brief summary (2-3 sentences max) capturing:
- Key topics discussed
- User preferences/needs
- Important decisions or context
Keep it factual and concise."""
        
        try:
            # Call LLM for summarization
            response = await llm.ainvoke([HumanMessage(content=summary_prompt)])
            summary = response.content
            
            # Store summarized version in Redis with TTL
            self.redis.setex(
                self.summary_key,
                self.ttl,
                summary
            )
            
            # Update summary index in Redis
            self.redis.setex(
                self.summary_index_key,
                self.ttl,
                len(messages)
            )
            
            print(f"✅ Summarized {len(messages_to_summarize)} messages for session {self.session_id}")
        
        except Exception as e:
            # Log error but don't crash - summarization is non-critical
            print(f"⚠️ Summarization error for session {self.session_id}: {e}")
    
    def get_full_transcript_display(self) -> str:
        """Get formatted transcript for display/export."""
        messages = self.get_full_transcript()
        if not messages:
            return "No messages in this session."
        
        formatted = []
        for msg in messages:
            timestamp = msg.get('timestamp', 'unknown')
            role = msg['role'].upper()
            content = msg['content']
            formatted.append(f"[{timestamp}] {role}:\n{content}\n")
        
        return "\n".join(formatted)
    
    def get_session_stats(self) -> Dict:
        """Get session statistics from Redis."""
        try:
            message_count = int(self.redis.get(self.message_count_key) or 0)
            summary_index = int(self.redis.get(self.summary_index_key) or 0)
            
            return {
                "session_id": self.session_id,
                "total_messages": message_count,
                "messages_since_summary": message_count - summary_index,
                "has_summary": bool(self.redis.get(self.summary_key)),
                "transcript_size_bytes": len(self.get_full_transcript_display())
            }
        except redis.RedisError as e:
            print(f"Error retrieving session stats: {e}")
            return {"error": str(e)}
    
    def clear_session(self):
        """Delete all data for this session from Redis."""
        try:
            keys_to_delete = [
                self.full_transcript_key,
                self.summary_key,
                self.message_count_key,
                self.summary_index_key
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