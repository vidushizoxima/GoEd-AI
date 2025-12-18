from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
import json
from typing import AsyncGenerator
from contextlib import asynccontextmanager
from pydantic import BaseModel

from agent import process_query
from client.mcp_tools import mcpserver
from state import AgentState
from client.memory_manager import RedisMessageManager

# =========================
# LIFESPAN & APP SETUP
# =========================
@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    RedisMessageManager.close_redis()

app = FastAPI(lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

state = AgentState()

# =========================
# REQUEST MODELS
# =========================
class ChatRequest(BaseModel):
    query: str
    session_id: str

# =========================
# HELPER FUNCTIONS
# =========================
async def get_prompt():
    """Fetch prompt from MCP if not cached."""
    if state.prompt is None:
        client = await mcpserver()
        prompt_response = await client.get_prompt(
            server_name="DB_MCP",
            prompt_name="get_prompt",
            arguments={"prompt_id": "Prompt-1"}
        )
        state.prompt = prompt_response[0].content
    return state.prompt

# =========================
# CORE ENDPOINTS
# =========================
@app.post("/chat")
async def chat(request: ChatRequest):
    """Stream agent response with Redis session storage."""
    
    if not request.query.strip():
        raise HTTPException(status_code=400, detail="Query cannot be empty")
    
    if not request.session_id:
        raise HTTPException(status_code=400, detail="session_id is required")
    
    try:
        prompt = await get_prompt()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch prompt: {str(e)}")
    
    async def event_generator() -> AsyncGenerator:
        try:
            async for chunk in process_query(
                request.query, 
                prompt, 
                request.session_id
            ):
                yield f"{json.dumps(chunk)}\n"
        except Exception as e:
            yield f"{json.dumps({'error': str(e)})}\n"
    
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

# =========================
# ANALYTICS ENDPOINTS
# =========================
@app.get("/session/{session_id}/transcript")
async def get_transcript(session_id: str):
    """Get complete conversation history with messages and summary."""
    try:
        manager = RedisMessageManager(session_id)
        transcript = manager.get_full_transcript()
        summary = manager.redis.get(f"transcript:summary:{session_id}")
        
        return {
            "session_id": session_id,
            "messages": transcript,
            "message_count": len(transcript),
            "summary": summary if summary else None
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/session/{session_id}/analytics")
async def get_session_analytics(session_id: str):
    """Get comprehensive session analytics including tokens, messages, and tool usage."""
    try:
        manager = RedisMessageManager(session_id)
        analytics = manager.get_session_analytics()
        
        if "error" in analytics:
            raise HTTPException(status_code=500, detail=analytics["error"])
        
        return analytics
    except HTTPException:
        raise
    except Exception as e:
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
        raise HTTPException(status_code=500, detail=str(e))

# =========================
# SERVER
# =========================
if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)