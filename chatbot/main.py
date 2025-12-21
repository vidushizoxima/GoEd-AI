from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
import json
from typing import AsyncGenerator
from contextlib import asynccontextmanager
from pydantic import BaseModel
import logging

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
    
    # Optionally: Pre-warm agent singleton on startup
    # from agent import get_or_create_agent
    # await get_or_create_agent()
    # logger.info("✅ Agent singleton pre-warmed")
    
    yield
    
    # Close Redis connection on shutdown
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

class ChatRequest(BaseModel):
    """Chat request model."""
    query: str
    session_id: str


# ==================== CORE ENDPOINTS ====================

@app.post("/chat")
async def chat(request: ChatRequest):
    """
    Stream agent response with Redis session storage.
    
    Improvements:
    -------------
    ✅ Agent created ONCE (singleton) - not per request
    ✅ Context injected dynamically as system message
    ✅ No need to fetch prompt per request (cached in agent)
    ✅ Uses astream() for non-blocking streaming
    ✅ Stores user and assistant messages with exact token counts
    ✅ Triggers summary after every 5 USER messages
    ✅ Summary includes last 5 user messages + previous context
    ✅ State automatically persisted by Redis (no LangGraph checkpointer)
    """

    if not request.query.strip():
        raise HTTPException(status_code=400, detail="Query cannot be empty")

    if not request.session_id:
        raise HTTPException(status_code=400, detail="session_id is required")

    async def event_generator() -> AsyncGenerator:
        """Generate streaming events from agent."""
        try:
            # Process query with singleton agent + dynamic context
            async for chunk in process_query(request.query, request.session_id):
                yield f"{json.dumps(chunk)}\n"

        except Exception as e:
            # Log error server-side
            logger.error(
                f"Streaming error for session {request.session_id}: {e}", 
                exc_info=True
            )
            # Send error to client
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
    """
    Get session statistics including message counts and token usage.
    
    ✅ OPTIMIZED: Uses pipeline internally for faster Redis reads
    """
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
    """
    Clear all session data.
    
    ✅ OPTIMIZED: Uses pipeline for batch deletion
    """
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