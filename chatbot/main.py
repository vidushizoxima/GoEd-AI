from fastapi import FastAPI, HTTPException, BackgroundTasks
from fastapi.responses import StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
import json
from typing import AsyncGenerator
from contextlib import asynccontextmanager
from pydantic import BaseModel

from agent import process_query
from client.mcp_tools import mcpserver
from client.memory_manager import RedisMessageManager
from state import AgentState


# ==================== LIFESPAN ====================

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage app startup/shutdown."""
    yield
    # Close Redis connection on shutdown
    RedisMessageManager.close_redis()


# ==================== APP SETUP ====================

app = FastAPI(lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

state = AgentState()


# ==================== REQUEST MODELS ====================

class ChatRequest(BaseModel):
    """Chat request model."""
    query: str
    session_id: str


# ==================== HELPER FUNCTIONS ====================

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


async def summarize_in_background(session_id: str, response_text: str):
    """
    Summarize conversation in background without blocking response.
    
    Runs asynchronously after streaming completes.
    """
    try:
        from client.config import llm
        from langchain_core.messages import HumanMessage
        
        manager = RedisMessageManager(session_id)
        
        # Get existing summary
        existing_summary_key = f"transcript:summary:{session_id}"
        existing_summary = manager.redis.get(existing_summary_key)
        if existing_summary:
            existing_summary = existing_summary
        else:
            existing_summary = "No previous summary"
        
        # Create summarization prompt
        summary_prompt = f"""You are a concise conversation summarizer. Combine the existing summary with new messages.

Existing Summary:
{existing_summary}

New Response:
{response_text}...

Provide a brief summary (2-3 sentences max) capturing key points and actions.
Keep it factual and concise."""
        
        # Call LLM for summarization (non-blocking)
        response = await llm.ainvoke([HumanMessage(content=summary_prompt)])
        summary = response.content
        
        # Store summarized version in Redis with TTL
        manager.redis.setex(
            existing_summary_key,
            86400 * 2,  # 2 days
            summary
        )
        
        print(f"✅ Background summarization done for {session_id}")
    
    except Exception as e:
        print(f"⚠️ Background summarization error: {e}")


# ==================== CORE ENDPOINTS ====================

@app.post("/chat")
async def chat(request: ChatRequest, background_tasks: BackgroundTasks):
    """
    Stream agent response with Redis session storage.
    
    - Uses astream() for non-blocking streaming
    - State automatically persisted by LangGraph
    - Analytics tracked in Redis with exact token counts from LLM
    - Summarization runs in background
    """

    if not request.query.strip():
        raise HTTPException(status_code=400, detail="Query cannot be empty")

    if not request.session_id:
        raise HTTPException(status_code=400, detail="session_id is required")

    try:
        prompt = await get_prompt()
    except Exception as e:
        raise HTTPException(
            status_code=500, 
            detail=f"Failed to fetch prompt: {str(e)}"
        )

    async def event_generator() -> AsyncGenerator:
        """Generate streaming events from agent."""
        try:
            full_response = ""

            # ✓ Use astream for non-blocking streaming
            async for chunk in process_query(
                request.query, 
                prompt, 
                request.session_id
            ):
                if chunk.get("type") == "token":
                    full_response += chunk.get("content", "")
                
                yield f"{json.dumps(chunk)}\n"

            # Queue summarization in background (non-blocking)
            if full_response:
                background_tasks.add_task(
                    summarize_in_background,
                    request.session_id,
                    full_response
                )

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


# ==================== ANALYTICS ENDPOINTS ====================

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


# ==================== SERVER ====================

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)