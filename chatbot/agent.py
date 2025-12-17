# agent.py
from langchain.agents import create_agent
from client.config import llm
from client.mcp_tools import mcpserver
from state import AgentState

async def get_agent(prompt: str):
    """Create agent with prompt from state."""
    client = await mcpserver()
    tools = await client.get_tools()
    
    selected_tool_names = ["update_lead"]
    selected_tools = [tool for tool in tools if tool.name in selected_tool_names]
    
    agent = create_agent(
        model=llm,
        tools=selected_tools,
        system_prompt=prompt
    )
    return agent

async def process_query(query: str, prompt: str):
    """Process query with token-level streaming."""
    agent = await get_agent(prompt)
    
    for token, metadata in agent.stream(
        {"messages": [{"role": "user", "content": query}]},
        stream_mode="messages"
    ):
        if hasattr(token, 'content') and token.content:
            yield {
                "type": "token",
                "content": token.content,
                "node": metadata.get('langgraph_node')
            }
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
