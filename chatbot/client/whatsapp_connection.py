"""
WhatsApp Business API Connection Manager

Handles all WhatsApp-related functionality including:
- Webhook verification
- Message parsing
- Sending messages
- Session ID generation
- Cross-day context fetching
"""

import os
import httpx
import logging
from datetime import datetime, timezone, timedelta
from typing import Optional, Tuple, Dict

logger = logging.getLogger(__name__)

# ==================== CONFIGURATION ====================

WHATSAPP_TOKEN = os.getenv("WHATSAPP_TOKEN")
WHATSAPP_PHONE_NUMBER_ID = os.getenv("WHATSAPP_PHONE_NUMBER_ID")
WHATSAPP_VERIFY_TOKEN = os.getenv("WHATSAPP_VERIFY_TOKEN")

GRAPH_API_VERSION = "v19.0"
GRAPH_API_URL = f"https://graph.facebook.com/{GRAPH_API_VERSION}"


# ==================== WEBHOOK VERIFICATION ====================

def verify_webhook(mode: Optional[str], token: Optional[str], challenge: Optional[str]) -> Tuple[bool, str]:
    """
    Verify Meta webhook subscription.
    
    Args:
        mode: hub.mode from query params
        token: hub.verify_token from query params  
        challenge: hub.challenge from query params
        
    Returns:
        Tuple of (success: bool, response: str)
    """
    if mode == "subscribe" and token == WHATSAPP_VERIFY_TOKEN:
        logger.info("✅ WhatsApp webhook verified successfully")
        return True, challenge or ""
    
    logger.warning(f"❌ WhatsApp webhook verification failed. Mode: {mode}, Token match: {token == WHATSAPP_VERIFY_TOKEN}")
    return False, "Verification failed"


# ==================== MESSAGE PARSING ====================

def parse_webhook_payload(body: dict) -> Optional[Dict]:
    """
    Extract message details from Meta webhook payload.
    
    Args:
        body: Raw webhook JSON body
        
    Returns:
        Dict with phone, message, message_id, profile_name, timestamp
        or None if not a valid text message
    """
    try:
        entry = body.get("entry", [{}])[0]
        changes = entry.get("changes", [{}])[0]
        value = changes.get("value", {})
        messages = value.get("messages", [])
        contacts = value.get("contacts", [])
        
        if not messages:
            return None
            
        msg = messages[0]
        message_type = msg.get("type")
        
        # Only handle text messages for now
        if message_type != "text":
            logger.info(f"📎 Received non-text message type: {message_type}")
            return None
        
        # Get user's WhatsApp profile name
        profile_name = None
        if contacts:
            profile_name = contacts[0].get("profile", {}).get("name")
            
        return {
            "phone": msg.get("from"),
            "message": msg.get("text", {}).get("body", ""),
            "message_id": msg.get("id"),
            "message_type": message_type,
            "profile_name": profile_name,
            "timestamp": msg.get("timestamp")
        }
        
    except Exception as e:
        logger.error(f"Error parsing webhook payload: {e}")
        return None


# ==================== SESSION MANAGEMENT ====================

def get_session_id(phone: str) -> str:
    """
    Generate date-based session ID for WhatsApp conversations.
    Format: whatsapp:{phone}:{YYYY-MM-DD}
    
    Args:
        phone: WhatsApp phone number (e.g., "919876543210")
        
    Returns:
        Session ID string
    """
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    return f"whatsapp:{phone}:{today}"


def get_yesterday_session_id(phone: str) -> str:
    """
    Get yesterday's session ID for fetching previous context.
    
    Args:
        phone: WhatsApp phone number
        
    Returns:
        Yesterday's session ID string
    """
    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).strftime("%Y-%m-%d")
    return f"whatsapp:{phone}:{yesterday}"


def get_lead_id_from_phone(phone: str) -> str:
    """
    Generate a consistent lead_id for WhatsApp users.
    Can be enhanced later to link with CRM.
    
    Args:
        phone: WhatsApp phone number
        
    Returns:
        Lead ID string
    """
    return f"wa-{phone}"


# ==================== WHATSAPP API CALLS ====================

async def mark_as_read(message_id: str) -> bool:
    """
    Mark incoming message as read (shows blue ticks ✓✓).
    
    Args:
        message_id: WhatsApp message ID from webhook
        
    Returns:
        Success status
    """
    if not WHATSAPP_TOKEN or not WHATSAPP_PHONE_NUMBER_ID:
        logger.error("WhatsApp credentials not configured")
        return False
    
    url = f"{GRAPH_API_URL}/{WHATSAPP_PHONE_NUMBER_ID}/messages"
    
    try:
        async with httpx.AsyncClient() as client:
            response = await client.post(
                url,
                headers={
                    "Authorization": f"Bearer {WHATSAPP_TOKEN}",
                    "Content-Type": "application/json"
                },
                json={
                    "messaging_product": "whatsapp",
                    "status": "read",
                    "message_id": message_id
                },
                timeout=10.0
            )
            
            if response.status_code == 200:
                logger.debug(f"✓✓ Marked message {message_id} as read")
                return True
            else:
                logger.warning(f"Failed to mark as read: {response.text}")
                return False
                
    except Exception as e:
        logger.error(f"Error marking message as read: {e}")
        return False


async def send_whatsapp_message(phone: str, text: str) -> bool:
    """
    Send text message via WhatsApp Business API.
    
    Args:
        phone: Recipient phone number (e.g., "919876543210")
        text: Message text to send
        
    Returns:
        Success status
    """
    if not WHATSAPP_TOKEN or not WHATSAPP_PHONE_NUMBER_ID:
        logger.error("WhatsApp credentials not configured")
        return False
    
    url = f"{GRAPH_API_URL}/{WHATSAPP_PHONE_NUMBER_ID}/messages"
    
    # WhatsApp has a 4096 character limit per message
    MAX_LENGTH = 4096
    if len(text) > MAX_LENGTH:
        text = text[:MAX_LENGTH - 50] + "\n\n... (message truncated)"
        logger.warning(f"Message truncated to {MAX_LENGTH} characters")
    
    try:
        async with httpx.AsyncClient() as client:
            response = await client.post(
                url,
                headers={
                    "Authorization": f"Bearer {WHATSAPP_TOKEN}",
                    "Content-Type": "application/json"
                },
                json={
                    "messaging_product": "whatsapp",
                    "to": phone,
                    "type": "text",
                    "text": {"body": text}
                },
                timeout=30.0
            )
            
            if response.status_code == 200:
                logger.info(f"✅ WhatsApp message sent to {phone}")
                return True
            else:
                logger.error(f"Failed to send WhatsApp message: {response.status_code} - {response.text}")
                return False
                
    except Exception as e:
        logger.error(f"Error sending WhatsApp message: {e}")
        return False


# ==================== CROSS-DAY CONTEXT ====================

def get_previous_summary_from_redis(phone: str, redis_client) -> Optional[str]:
    """
    Try to get yesterday's summary from Redis (if not yet archived).
    
    Args:
        phone: WhatsApp phone number
        redis_client: Redis client instance
        
    Returns:
        Summary string or None
    """
    try:
        yesterday_session_id = get_yesterday_session_id(phone)
        summary_key = f"summary:{yesterday_session_id}"
        summary = redis_client.get(summary_key)
        if summary:
            logger.info(f"📜 Found yesterday's summary in Redis for {phone}")
            return summary
    except Exception as e:
        logger.warning(f"Could not fetch yesterday's summary from Redis: {e}")
    return None


# Note: get_previous_summary_from_postgres() would be added when 
# Postgres archival is implemented. For now, we use Redis.
