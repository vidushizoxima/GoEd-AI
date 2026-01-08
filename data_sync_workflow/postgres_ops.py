"""
PostgreSQL operations for the archive worker.
Handles session/message insertions and prompt retrieval.
"""
import logging
from typing import Dict, List, Optional
from utils import now_ist, parse_dt

log = logging.getLogger("archive_worker")

# Default fallback prompt
DEFAULT_SUMMARY_PROMPT = """Summarize this chat session in 2-3 sentences:

USER MESSAGES:
{messages_text}

INSTRUCTIONS:
- Be concise and specific
- Include: what user asked, key info provided, outcome
- Return ONLY the summary, no extra text

Summary:"""


async def get_summary_prompt(postgres_client, prompt_id: str, cache: dict) -> str:
    """
    Retrieve prompt from PostgreSQL by prompt_id.
    Uses the provided cache dict to store the result for reuse during the run.
    Cache is passed externally so it resets each scheduler cycle.
    """
    if "prompt" in cache:
        return cache["prompt"]
    
    try:
        log.info(f"📄 Retrieving prompt: {prompt_id}")
        async with postgres_client.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT prompt_text
                FROM public.prompts
                WHERE prompt_id = $1
                ORDER BY version DESC
                LIMIT 1
                """,
                prompt_id
            )
        
        if row:
            cache["prompt"] = row["prompt_text"]
            log.info("✅ Summary prompt loaded from database")
        else:
            log.warning(f"⚠️ {prompt_id} not found. Using default.")
            cache["prompt"] = DEFAULT_SUMMARY_PROMPT
            
    except Exception as e:
        log.error(f"❌ Error retrieving prompt: {e}. Using default.")
        cache["prompt"] = DEFAULT_SUMMARY_PROMPT
    
    return cache["prompt"]


async def insert_session(conn, data: Dict) -> bool:
    """
    Insert session record into Postgres.
    Uses UPSERT to handle duplicates.
    """
    ts = now_ist()
    await conn.execute(
        """
        INSERT INTO sessions (session_id, session_started_at, created_on, last_activity_at, 
            updated_on, summary, user_message_count, total_message_count, 
            total_input_tokens, total_output_tokens)
        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10)
        ON CONFLICT (session_id) DO UPDATE SET
            last_activity_at = EXCLUDED.last_activity_at, updated_on = EXCLUDED.updated_on,
            summary = EXCLUDED.summary, user_message_count = EXCLUDED.user_message_count,
            total_message_count = EXCLUDED.total_message_count,
            total_input_tokens = EXCLUDED.total_input_tokens,
            total_output_tokens = EXCLUDED.total_output_tokens
        """,
        data["session_id"],
        data["created_at"],
        ts,
        data["last_activity"],
        ts,
        data["summary"],
        data["user_message_count"],
        data["total_messages"],
        data["input_tokens"],
        data["output_tokens"],
    )
    return True


async def insert_messages(conn, session_id: str, messages: List[Dict], batch_size: int = 50) -> bool:
    """
    Batch insert messages into session_messages table.
    """
    ts = now_ist()
    
    for i in range(0, len(messages), batch_size):
        batch = messages[i : i + batch_size]
        values = [
            (
                session_id,
                i + j,
                m.get("role"),
                m.get("content"),
                m.get("tokens", {}).get("input", 0),
                m.get("tokens", {}).get("output", 0),
                parse_dt(m.get("timestamp")) or ts,
                ts,
                ts,
            )
            for j, m in enumerate(batch)
        ]
        await conn.executemany(
            """
            INSERT INTO session_messages (session_id, message_order, role, content,
                input_tokens, output_tokens, message_timestamp, created_on, updated_on)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)
            ON CONFLICT (session_id, message_order) DO NOTHING
            """,
            values,
        )
    return True


async def archive_to_postgres(postgres_client, data: Dict, batch_size: int = 50) -> bool:
    """
    Full PostgreSQL archival: session + messages in single transaction.
    """
    async with postgres_client.acquire() as conn:
        async with conn.transaction():
            await insert_session(conn, data)
            await insert_messages(conn, data["session_id"], data["messages"], batch_size)
    log.info(f"✅ Postgres archived: {data['session_id']}")
    return True
