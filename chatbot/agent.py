# agent.py
from langchain.agents import create_agent
from client.config import llm
from client.mcp_tools import mcpserver
from client.memory_manager import RedisMessageManager

async def get_agent(prompt: str, session_id: str):
    """Create agent with session-specific context from Redis."""
    client = await mcpserver()
    tools = await client.get_tools()
    
    selected_tool_names = ["update_lead","check_lead","create_lead","send_email","get_knowledge_base "]
    selected_tools = [tool for tool in tools if tool.name in selected_tool_names]
    
    # Load session context from Redis
    message_manager = RedisMessageManager(session_id)
    context = message_manager.get_context()
    
    # Enhance system prompt with session context
    enhanced_prompt = f"{prompt}\n\n### Session Context\n{context}"
    
    agent = create_agent(
        model=llm,
        tools=selected_tools,
        system_prompt=enhanced_prompt
    )
    return agent, message_manager

async def process_query(query: str, prompt: str, session_id: str):
    """Process query with streaming and Redis session storage."""
    agent, message_manager = await get_agent(prompt, session_id)
    
    # Store user message in Redis
    await message_manager.add_message("user", query)
    
    full_response = ""
    
    # FIXED: Add config with thread_id for streaming
    config = {"configurable": {"thread_id": session_id}}
    
    for token, metadata in agent.stream(
        {"messages": [{"role": "user", "content": query}]},
        config=config,  # ✓ Required for streaming
        stream_mode="messages"
    ):
        if hasattr(token, 'content') and token.content:
            full_response += token.content
            yield {
                "type": "token",
                "content": token.content,
                "node": metadata.get('langgraph_node', 'model')  # Fallback to 'model'
            }
    
    # Store assistant response in Redis
    await message_manager.add_message("assistant", full_response)