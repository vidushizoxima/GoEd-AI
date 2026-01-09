"""
Dataverse archival operations for the archive worker.
Handles engagement history and session message creation.
"""
import asyncio
import logging
from typing import Dict, List

log = logging.getLogger("archive_worker")

ROLE_MAP = {"assistant": 128780000, "user": 128780001}


async def create_engagement_history(dataverse_client, data: Dict) -> str | None:
    """
    Create parent engagement history record in Dataverse.
    Returns the parent record ID or None on failure.
    """
    payload = {
        "zx_chatsummary": data["summary"] or "No summary",
        "zx_totalinputtokens": data["input_tokens"],
        "zx_totalmessagecount": data["total_messages"],
        "zx_totaloutputtokens": data["output_tokens"],
        "zx_usermessagecount": data["user_message_count"],
        "zx_assistantmessagecount": data["assistant_message_count"],
        "zx_postgressessionid": data["session_id"],
        "zx_chatstarttime": data["created_at"].isoformat() if data.get("created_at") else None,
        "zx_chatendtime": data["last_activity"].isoformat() if data.get("last_activity") else None,
        "zx_engagementsource": 128780004,
    }
    
    if data.get("lead_id"):
        payload["zx_Lead@odata.bind"] = f"/zx_leads({data['lead_id']})"

    response = await dataverse_client.post_record("zx_engagementhistories", payload)

    if response.status_code not in (201, 204):
        log.error(f"❌ [DATAVERSE] Parent Record Failed: {response.text}")
        return None

    # Extract Parent ID from Header
    parent_id = response.headers.get("OData-EntityId", "").split("(")[-1].strip(")")
    log.info(f"✅ Parent Engagement History created: {parent_id}")
    return parent_id


async def create_single_message(dataverse_client, parent_id: str, index: int, msg: Dict) -> bool:
    """Insert a single message record."""
    try:
        payload = {
            "zx_name": f"Msg {index + 1}",
            "zx_messageorder": index + 1,
            "zx_content": msg.get("content", ""),
            "zx_role": ROLE_MAP.get(msg.get("role", "").lower(), 128780001),
            "zx_inputtokens": msg.get("tokens", {}).get("input", 0),
            "zx_outputtokens": msg.get("tokens", {}).get("output", 0),
            "zx_SessionID@odata.bind": f"/zx_engagementhistories({parent_id})",
        }

        resp = await dataverse_client.post_record("zx_sessionmessagetables", payload)
        if resp.status_code not in (201, 204):
            log.warning(f"⚠️ Failed message {index + 1}: {resp.text}")
            return False
        return True
    except Exception as e:
        log.error(f"❌ Error on message {index + 1}: {str(e)}")
        return False


async def create_session_messages(dataverse_client, parent_id: str, messages: List[Dict], batch_size: int = 5) -> bool:
    """
    Insert messages into Dataverse using parallel batches.
    """
    log.info(f"📡 [DATAVERSE] Sending {len(messages)} messages in parallel batches...")

    all_results = []
    for batch_start in range(0, len(messages), batch_size):
        batch = list(enumerate(messages[batch_start : batch_start + batch_size], start=batch_start))
        results = await asyncio.gather(
            *[create_single_message(dataverse_client, parent_id, i, msg) for i, msg in batch],
            return_exceptions=True,
        )
        all_results.extend(r if isinstance(r, bool) else False for r in results)

    return all(all_results)


async def archive_to_dataverse(dataverse_client, data: Dict) -> bool:
    """
    Full Dataverse archival: parent record + child messages.
    """
    log.info(f"📡 [DATAVERSE] Archiving session: {data['session_id']}")
    
    try:
        # 1. Create parent record
        parent_id = await create_engagement_history(dataverse_client, data)
        if not parent_id:
            return False

        # 2. Create message records
        return await create_session_messages(dataverse_client, parent_id, data["messages"])
    
    except Exception as e:
        log.error(f"💥 [DATAVERSE] Critical Error: {str(e)}")
        return False