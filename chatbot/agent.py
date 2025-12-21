import asyncio
from langsmith import traceable
from langchain.agents import create_agent
from langchain_core.messages import AIMessage, ToolMessage
from client.config import llm
from client.mcp_tools import mcpserver
import os


# ==================== AGENT SINGLETON ====================

_agent_instance = None
_agent_lock = asyncio.Lock()
_base_prompt = None


async def get_or_create_agent():

    global _agent_instance, _base_prompt

    # Fast path: Agent already exists, no locking needed
    if _agent_instance is not None:
        return _agent_instance

    # Slow path: Need to create agent, acquire lock
    async with _agent_lock:
        # Double-check: Another coroutine might have created it while we waited
        if _agent_instance is None:
            print("🔧 Creating agent singleton (first time only)...")

            # Fetch tools once from MCP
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
                tool for tool in tools
                if tool.name in selected_tool_names
            ]

            # Fetch base prompt once
            prompt_response = await client.get_prompt(
                server_name="DB_MCP",
                prompt_name="get_prompt",
                arguments={"prompt_id": "Prompt-1"}
            )
            _base_prompt = prompt_response[0].content

            # Create agent ONCE with base prompt (no session context here)
            _agent_instance = create_agent(
                model=llm,
                tools=selected_tools,
                system_prompt=_base_prompt
            )

            print("✅ Agent singleton created and cached")

    return _agent_instance


# ==================== CONTEXT INJECTION ====================

@traceable(
    run_type="chain",
    name="process_query",
    project_name=os.getenv("LANGSMITH_PROJECT", "default")
)
async def process_query(query: str, session_id: str):
    """
    Process query with async streaming and dynamic context injection.

    Key Changes:
    -----------
    1. Agent created ONCE (singleton) - not per request
    2. Context injected DYNAMICALLY as system message
    3. Redis context fetched on-demand per request
    4. Base prompt stays constant, context varies

    Flow:
    -----
    1. Get singleton agent (already initialized)
    2. Get Redis message manager for this session
    3. Store user message in Redis
    4. Fetch current context from Redis
    5. Inject context as transient system message
    6. Stream agent response
    7. Store assistant response with exact tokens
    """

    # Get singleton agent (fast - already created)
    agent = await get_or_create_agent()

    # Get Redis manager for this session
    from client.memory_manager import RedisMessageManager
    message_manager = RedisMessageManager(session_id)

    # Store user message in Redis (triggers summary if needed)
    await message_manager.add_message(
        "user",
        query,
        input_tokens=0,
        output_tokens=0
    )

    # Fetch context from Redis (summary + recent messages)
    context = message_manager.get_context_for_chat()

    # Build messages array with dynamic context injection
    messages = []

    if context:
        # Inject context as a system message (transient - not stored in Redis)
        # This is MORE EFFICIENT than recreating agent with context in prompt
        messages.append({
            "role": "system",
            "content": f"""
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

            IMPORTANT: DO NOT say "May I know your name?" if they already provided it in the context above.
            """
        })

    # Add current user query
    messages.append({"role": "user", "content": query})

    # Stream response
    full_response = ""
    usage_metadata = None
    config = {"configurable": {"thread_id": session_id}}

    # Use astream for non-blocking streaming
    async for token, metadata in agent.astream(
        {"messages": messages},  # ← Dynamic messages with injected context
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
