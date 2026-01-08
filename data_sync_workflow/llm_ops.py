"""
LLM summarization for archive worker.
Uses LangChain's abatch() for parallel async processing.
"""
import logging
from typing import Dict, List, Optional
from langchain_core.messages import HumanMessage
from postgres_ops import get_summary_prompt

log = logging.getLogger("archive_worker")


def _build_summary_prompt(session: Dict, template: str) -> Optional[str]:
    """Build a summary prompt from session's user messages."""
    user_messages = [
        m for m in session.get("messages", []) 
        if m.get("role", "").lower() == "user"
    ]
    
    if not user_messages:
        return None
    
    messages_text = "\n".join([
        f"{i+1}. {m['content']}" 
        for i, m in enumerate(user_messages)
    ])
    
    # Replace placeholder in template
    return template.replace("{messages_text}", messages_text)


async def batch_summarize_sessions(llm, postgres_client, sessions: List[Dict], max_concurrency: int = 5) -> List[Dict]:
    """
    Batch summarize sessions using LangChain's abatch().
    
    max_concurrency controls parallel LLM calls (default: 5).
    """
    log.info(f"🧠 Summarizing {len(sessions)} sessions (max_concurrency={max_concurrency})")
    
    # Per-cycle cache - resets each scheduler run (every 5 mins)
    prompt_cache = {}
    
    # Retrieve prompt template (cached for this cycle only)
    template = await get_summary_prompt(postgres_client, "Prompt-8", prompt_cache)
    
    # Build index - dict avoids parallel list confusion
    todo = {}
    for i, s in enumerate(sessions):
        prompt = _build_summary_prompt(s, template)
        if prompt:
            todo[i] = prompt
        else:
            s["summary"] = "No user messages in session."
    
    if not todo:
        log.info("No sessions to summarize")
        return sessions
    
    # Batch LLM call
    try:
        responses = await llm.abatch(
            [[HumanMessage(content=p)] for p in todo.values()],
            config={"max_concurrency": max_concurrency}
        )
        
        for (idx, _), resp in zip(todo.items(), responses):
            sessions[idx]["summary"] = resp.content
            log.info(f"✅ Summarized {sessions[idx].get('session_id')}")
    
    except Exception as e:
        log.error(f"❌ Batch summarization failed: {e}")
        raise  # Don't hide errors - let caller handle
    
    return sessions
