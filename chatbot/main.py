from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
import json
from agent import process_query
from client.mcp_tools import mcpserver
from state import AgentState
from pydantic import BaseModel

app = FastAPI()

# Add CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # In production, replace with your frontend URL
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

state = AgentState()

class QueryRequest(BaseModel):
    query: str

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

@app.post("/chat")
async def chat(request: QueryRequest):
    """Stream agent response as newline-delimited JSON."""
    
    if not request.query.strip():
        raise HTTPException(status_code=400, detail="Query cannot be empty")
    
    try:
        prompt = await get_prompt()
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch prompt: {str(e)}")
    
    async def event_generator():
        try:
            async for chunk in process_query(request.query, prompt):
                # Send as newline-delimited JSON
                yield f"{json.dumps(chunk)}\n"
        except Exception as e:
            yield f"{json.dumps({'error': str(e)})}\n"
    
    return StreamingResponse(
        event_generator(),
        media_type="application/x-ndjson"  # Newline-delimited JSON
    )

@app.get("/health")
async def health_check():
    return {"status": "ok"}

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)