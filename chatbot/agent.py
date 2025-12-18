from langchain.agents import create_agent
from client.config import llm
from client.mcp_tools import mcpserver
from state import AgentState


async def get_agent(prompt: str, session_id: str):
    """
    Create agent with session-specific context from Redis.
    
    Args:
        prompt: System prompt for the agent
        session_id: Session ID for context and persistence
        
    Returns:
        Tuple of (agent, message_manager) for streaming
    """
    client = await mcpserver()
    tools = await client.get_tools()
    
    # Select only approved tools
    selected_tool_names = [
        "update_lead",
        "check_lead",
        "create_lead",
        "send_email",
        "get_knowledge_base"
    ]
    selected_tools = [tool for tool in tools if tool.name in selected_tool_names]
    
    # Load session context from Redis for enhanced prompting
    from client.memory_manager import RedisMessageManager
    message_manager = RedisMessageManager(session_id)
    context = message_manager.get_context()
    
    # Enhance system prompt with session context
    enhanced_prompt = f"{prompt}\n\n### Session Context\n{context}"
    
    # ✓ Create agent with LangGraph (state managed automatically)
    agent = create_agent(
        model=llm,
        tools=selected_tools,
        system_prompt=enhanced_prompt
    )
    
    return agent, message_manager


async def process_query(query: str, prompt: str, session_id: str):
    """
    Process query with async streaming and Redis session storage.
    
    Uses .astream() for non-blocking token streaming instead of .stream().
    State is automatically persisted by LangGraph.
    Extracts exact token counts from LLM usage_metadata.
    
    Args:
        query: User query string
        prompt: System prompt
        session_id: Session ID for persistence
        
    Yields:
        Dict with token chunks and metadata
    """
    agent, message_manager = await get_agent(prompt, session_id)
    
    # Store user message in Redis (for analytics only, not source of truth)
    await message_manager.add_message("user", query)
    
    full_response = ""
    usage_metadata = None
    
    # ✓ Add config with thread_id for streaming and persistence
    config = {"configurable": {"thread_id": session_id}}
    
    # ✓ Use astream() instead of stream() - non-blocking async iteration
    # This prevents event loop blocking and improves performance
    async for token, metadata in agent.astream(
        {"messages": [{"role": "user", "content": query}]},
        config=config,  # ✓ Required for streaming with checkpointer
        stream_mode="messages"  # Stream individual LLM tokens
    ):
        if hasattr(token, 'content') and token.content:
            full_response += token.content
            yield {
                "type": "token",
                "content": token.content,
                # Get node name from metadata, fallback to 'model'
                "node": metadata.get('langgraph_node', 'model')
            }
        
        # ✓ Extract exact token counts from LLM usage_metadata
        if hasattr(token, 'usage_metadata') and token.usage_metadata:
            usage_metadata = token.usage_metadata
    
    # Store assistant response in Redis with exact token counts from LLM
    await message_manager.add_message(
        "assistant", 
        full_response, 
        usage_metadata=usage_metadata  # ✓ Pass exact counts
    )