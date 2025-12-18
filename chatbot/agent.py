from langchain.agents import create_agent
from client.config import llm
from client.mcp_tools import mcpserver
from client.memory_manager import RedisMessageManager

async def get_agent(prompt: str, session_id: str):
    """Create agent with session-specific context from Redis."""
    client = await mcpserver()
    tools = await client.get_tools()
    
    selected_tool_names = ["update_lead"]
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
    """Process query with token-level streaming and Redis session storage."""
    agent, message_manager = await get_agent(prompt, session_id)
    
    # Store user message in Redis
    await message_manager.add_message("user", query)
    
    full_response = ""
    
    for token, metadata in agent.stream(
        {"messages": [{"role": "user", "content": query}]},
        stream_mode="messages"
    ):
        if hasattr(token, 'content') and token.content:
            full_response += token.content
            yield {
                "type": "token",
                "content": token.content,
                "node": metadata.get('langgraph_node')
            }
    
    # Store assistant response in Redis
    await message_manager.add_message("assistant", full_response)
# from langchain.agents import create_agent
# from client.config import llm
# from client.mcp_tools import mcpserver
# from langchain_core.messages import BaseMessage


# async def get_agent():
#     """Create agent with MCP tools."""
#     client = await mcpserver()
#     tools = await client.get_tools()
#     #print(tools)

#     agent = create_agent(
#         model=llm,
#         tools=tools,
#         system_prompt="You are a helpful assistant with database access."
#     )

#     return agent


# async def process_query(query: str):
#     """Process query with token-level streaming."""
#     agent = await get_agent()
    
#     # Use stream_mode="messages" for token-level streaming
#     for token, metadata in agent.stream(
#         {"messages": [{"role": "user", "content": query}]},
#         stream_mode="messages"
#     ):
#         # Extract token content
#         if hasattr(token, 'content') and token.content:
#             yield {
#                 "type": "token",
#                 "content": token.content,
#                 "node": metadata.get('langgraph_node')
#             }
