from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
import json
from typing import AsyncGenerator
from contextlib import asynccontextmanager
from pydantic import BaseModel
import logging
import asyncio
from datetime import datetime, timezone


from agent import process_query
from client.memory_manager import RedisMessageManager, RedisConnectionPool

# Setup logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


# ==================== LIFESPAN ====================

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage app startup/shutdown."""
    logger.info("🚀 Starting FastAPI application...")
    yield
    RedisConnectionPool.close()
    logger.info("🛑 Application shutdown complete")


# ==================== APP SETUP ====================

app = FastAPI(lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# ==================== REQUEST MODELS ====================

class SessionInitRequest(BaseModel):
    session_id: str
    lead_id: str

class ChatRequest(BaseModel):
    """Chat request model."""
    query: str
    session_id: str


# ==================== CORE ENDPOINTS ====================

@app.post("/session/init")
async def init_session(request: SessionInitRequest):
    """
    Handles linking a returning user's lead_id to a new Redis session.
    Also sets a session_initialized flag to track that this session was created.
    """
    try:
        manager = RedisMessageManager(request.session_id)
        # Store the lead_id in Redis for this new session
        manager.redis.set(f"lead_id:{request.session_id}", request.lead_id)
        
        # Set initial activity so the worker doesn't archive it immediately
        now = datetime.now(timezone.utc).isoformat()
        manager.redis.set(f"last_activity:{request.session_id}", now)
        
        # Mark that this session was initialized (to distinguish from archived sessions)
        manager.redis.set(f"session_initialized:{request.session_id}", "true")
        
        logger.info(f"🔗 Linked Lead {request.lead_id} to Session {request.session_id}")
        return {"status": "success", "message": "Session initialized with lead_id"}
    except Exception as e:
        logger.error(f"Failed to init session: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/session/{session_id}/status")
async def get_session_status(session_id: str):
    """
    Check if a session is still active in Redis.
    
    IMPROVED LOGIC:
    - Check if session was ever initialized (has session_initialized flag OR messages)
    - If never initialized → expired = False (brand new session)
    - If was initialized but data gone → expired = True (archived session)
    - If has data → expired = False (active session)
    """
    try:
        manager = RedisMessageManager(session_id)
        
        # Check if activity tracking exists
        has_activity = manager.redis.exists(f"last_activity:{session_id}")
        
        # Check if there are ANY messages (using correct key format)
        message_count = manager.redis.llen(f"messages:list:{session_id}")
        
        # Check if lead_id exists
        has_lead_id = manager.redis.exists(f"lead_id:{session_id}")
        
        # Check if session was ever initialized
        was_initialized = manager.redis.exists(f"session_initialized:{session_id}")
        
        # Check if session has ANY data in Redis
        session_has_data = has_activity or message_count > 0 or has_lead_id or was_initialized
        
        # Determine if session exists and was previously active
        session_was_active = message_count > 0 or was_initialized
        
        if not session_has_data:
            if session_was_active:
                # Session existed before but all data is gone → ARCHIVED/EXPIRED
                logger.info(f"⏰ Session {session_id} expired (was active, now archived)")
                expired = True
                exists = False
            else:
                # Truly new session - never had any data
                logger.info(f"✨ New session {session_id} detected (no Redis data yet)")
                expired = False
                exists = False
        else:
            # Session has data in Redis
            if has_activity and (message_count > 0 or was_initialized):
                # Active session
                logger.info(f"✅ Session {session_id} active (has_activity={has_activity}, messages={message_count})")
                expired = False
                exists = True
            else:
                # Partial data (edge case) - treat as expired if no activity
                logger.warning(f"⚠️ Session {session_id} has partial data (activity={has_activity}, messages={message_count})")
                expired = not has_activity
                exists = True
        
        return {
            "session_id": session_id, 
            "expired": expired,
            "exists": exists
        }
    except Exception as e:
        logger.error(f"Error checking session status: {e}")
        # On error, assume session is valid to prevent false expiry
        return {"session_id": session_id, "expired": False, "exists": False}


@app.post("/chat")
async def chat(request: ChatRequest):
    """
    Stream agent response with Redis session storage.
    Marks session as initialized on first message.
    """
    if not request.query.strip():
        raise HTTPException(status_code=400, detail="Query cannot be empty")

    if not request.session_id:
        raise HTTPException(status_code=400, detail="session_id is required")

    # Mark session as initialized when first message is sent
    try:
        manager = RedisMessageManager(request.session_id)
        manager.redis.set(f"session_initialized:{request.session_id}", "true")
    except Exception as e:
        logger.warning(f"Could not mark session as initialized: {e}")

    async def event_generator() -> AsyncGenerator:
        try:
            async for chunk in process_query(request.query, request.session_id):
                yield f"{json.dumps(chunk)}\n"

        except asyncio.CancelledError:
            # ✅ Log but DON'T re-raise - let stream close gracefully
            logger.warning(
                f"⚠️ Client disconnected during stream | session={request.session_id}"
            )
            # Stream will close naturally, no re-raise needed
            return

        except Exception as e:
            logger.error(
                f"Streaming error for session {request.session_id}: {e}",
                exc_info=True
            )
            yield f"{json.dumps({'type': 'error', 'error': str(e)})}\n"

    return StreamingResponse(
        event_generator(),
        media_type="application/x-ndjson"
    )


@app.get("/health")
async def health_check():
    """Health check endpoint."""
    try:
        manager = RedisMessageManager("health-check")
        manager.redis.ping()
        return {"status": "healthy", "redis": "connected"}
    except Exception as e:
        return {"status": "unhealthy", "redis": str(e)}


# ==================== ANALYTICS ENDPOINTS ====================

@app.get("/session/{session_id}/transcript")
async def get_transcript(session_id: str):
    """Get complete conversation history with all messages and summary."""
    try:
        manager = RedisMessageManager(session_id)
        transcript = manager.get_full_transcript()
        summary = manager.redis.get(f"summary:{session_id}")

        return {
            "session_id": session_id,
            "messages": transcript,
            "message_count": len(transcript),
            "summary": summary if summary else None
        }
    except Exception as e:
        logger.error(f"Error fetching transcript for {session_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/session/{session_id}/transcript/formatted")
async def get_transcript_formatted(session_id: str):
    """Get formatted transcript for display (role | content | tokens)."""
    try:
        manager = RedisMessageManager(session_id)
        formatted = manager.get_transcript_formatted()
        return {
            "session_id": session_id,
            "formatted_transcript": formatted
        }
    except Exception as e:
        logger.error(f"Error fetching formatted transcript for {session_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/session/{session_id}/stats")
async def get_session_stats(session_id: str):
    """Get session statistics including message counts and token usage."""
    try:
        manager = RedisMessageManager(session_id)
        stats = manager.get_session_stats()

        if "error" in stats:
            raise HTTPException(status_code=500, detail=stats["error"])

        return stats
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching stats for {session_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/session/{session_id}")
async def clear_session(session_id: str):
    """Clear all session data."""
    try:
        manager = RedisMessageManager(session_id)
        manager.clear_session()
        return {
            "status": "success",
            "message": f"Session {session_id} cleared successfully"
        }
    except Exception as e:
        logger.error(f"Error clearing session {session_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


# ==================== SERVER ====================

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)