from langsmith import traceable
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, ToolMessage
from client.config import llm
from client.mcp_tools import mcpserver
from state import AgentState
import os


@traceable(
    run_type="tool",
    name="get_agent",
    project_name=os.getenv("LANGSMITH_PROJECT")
)
async def get_agent(prompt: str, session_id: str):
    """
    Create agent with session-specific context from Redis.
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
    selected_tools = [
        tool for tool in tools if tool.name in selected_tool_names]

    # Load session context from Redis
    from client.memory_manager import RedisMessageManager
    message_manager = RedisMessageManager(session_id)
    context = message_manager.get_context_for_chat()

    # ✅ IMPORTANT: Emphasize using the context
    if context:
        enhanced_prompt = f"""{prompt}

        ================================
        CONVERSATION CONTEXT
        ================================

        {context}

        ================================
        INSTRUCTIONS
        ================================

        1. You have access to the conversation history above.
        2. Use the Context Summary to understand what the user has already told you.
        3. Use the Recent Conversation to see what we just discussed.
        4. DO NOT ask for information already provided in the context.
        5. DO NOT repeat previous questions - refer to answers already given.
        6. CONTINUE the conversation naturally from where it left off.
        7. If user mentioned their name, use it in responses.
        8. If user mentioned preferences, remember them.

        IMPORTANT: DO NOT say "May I know your name?" if they already provided it in the context above."""
    else:
        enhanced_prompt = prompt

    # Create agent with LangGraph
    agent = create_agent(
        model=llm,
        tools=selected_tools,
        system_prompt=enhanced_prompt
    )

    return agent, message_manager


@traceable(
    run_type="chain",
    name="process_query",
    project_name=os.getenv("LANGSMITH_PROJECT", "default")
)
async def process_query(query: str, prompt: str, session_id: str):
    """
    Process query with async streaming and Redis session storage.

    ✅ Uses astream() for non-blocking streaming
    ✅ Filters for AIMessage only
    ✅ Extracts usage_metadata ONCE from final AIMessage
    ✅ State automatically persisted by LangGraph
    ✅ Token counts stored atomically in Redis
    ✅ Summarization triggered ONCE every 5 messages
    """
    agent, message_manager = await get_agent(prompt, session_id)

    # Store user message in Redis
    await message_manager.add_message(
        "user",
        query,
        input_tokens=0,
        output_tokens=0
    )

    full_response = ""
    usage_metadata = None
    config = {"configurable": {"thread_id": session_id}}

    # Use astream for non-blocking streaming
    async for token, metadata in agent.astream(
        {"messages": [{"role": "user", "content": query}]},
        config=config,
        stream_mode="messages"
    ):
        # Only accumulate content from AIMessage
        if isinstance(token, AIMessage):
            if token.content:
                if isinstance(token.content, str):
                    full_response += token.content
                    yield {
                        "type": "token",
                        "content": token.content,
                        "node": metadata.get('langgraph_node', 'model')
                    }

            # Capture usage stats from AIMessage ONLY
            if token.usage_metadata:
                usage_metadata = token.usage_metadata

        elif isinstance(token, ToolMessage):
            # Optional: Emit tool calls for visibility
            tool_content = token.content
            if isinstance(tool_content, list):
                tool_content = " ".join([str(item) for item in tool_content])

            yield {
                "type": "tool_result",
                "tool_name": token.name or "unknown",
                "content": str(tool_content),
                "node": metadata.get('langgraph_node', 'tools')
            }

    # Save assistant response with exact token counts
    input_tokens = usage_metadata.get(
        "input_tokens", 0) if usage_metadata else 0
    output_tokens = usage_metadata.get(
        "output_tokens", 0) if usage_metadata else 0

    await message_manager.add_message(
        "assistant",
        full_response,
        input_tokens=input_tokens,
        output_tokens=output_tokens
    )
