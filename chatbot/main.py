from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from fastapi.middleware.cors import CORSMiddleware
import json
from typing import AsyncGenerator
from contextlib import asynccontextmanager
from pydantic import BaseModel
import logging
import asyncio
from datetime import datetime, timezone
 
 
from agent import process_query
from client.memory_manager import RedisMessageManager, RedisConnectionPool
from client.whatsapp_connection import (
    verify_webhook,
    parse_webhook_payload,
    get_session_id,
    get_lead_id_from_phone,
    mark_as_read,
    send_whatsapp_message,
    get_previous_summary_from_redis
)

from client import facebook_connection as fb
from client import instagram_connection as ig
 
# Setup logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Reduce noisy third-party loggers
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("mcp").setLevel(logging.WARNING)
 
 
# ==================== LIFESPAN ====================
 
@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage app startup/shutdown."""
    logger.info("🚀 Starting FastAPI application...")
    yield
    RedisConnectionPool.close()
    logger.info("🛑 Application shutdown complete")
 
 
# ==================== APP SETUP ====================
 
app = FastAPI(lifespan=lifespan)
 
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
 
 
# ==================== REQUEST MODELS ====================
 
class SessionInitRequest(BaseModel):
    session_id: str
    lead_id: str
 
class ChatRequest(BaseModel):
    """Chat request model."""
    query: str
    session_id: str
 
 
# ==================== CORE ENDPOINTS ====================
 
@app.post("/session/init")
async def init_session(request: SessionInitRequest):
    """
    Handles linking a returning user's lead_id to a new Redis session.
    Also sets a session_initialized flag to track that this session was created.
    """
    try:
        manager = RedisMessageManager(request.session_id)
        # Store the lead_id in Redis for this new session
        manager.redis.set(f"lead_id:{request.session_id}", request.lead_id)
       
        # Set initial activity so the worker doesn't archive it immediately
        now = datetime.now(timezone.utc).isoformat()
        manager.redis.set(f"last_activity:{request.session_id}", now)
       
        # Mark that this session was initialized (to distinguish from archived sessions)
        manager.redis.set(f"session_initialized:{request.session_id}", "true")
       
        logger.info(f"🔗 Linked Lead {request.lead_id} to Session {request.session_id}")
        return {"status": "success", "message": "Session initialized with lead_id"}
    except Exception as e:
        logger.error(f"Failed to init session: {e}")
        raise HTTPException(status_code=500, detail=str(e))
 
 
@app.get("/session/{session_id}/status")
async def get_session_status(session_id: str):
    """
    Check if a session is still active in Redis.
   
    IMPROVED LOGIC:
    - Check if session was ever initialized (has session_initialized flag OR messages)
    - If never initialized → expired = False (brand new session)
    - If was initialized but data gone → expired = True (archived session)
    - If has data → expired = False (active session)
    """
    try:
        manager = RedisMessageManager(session_id)
       
        # Check if activity tracking exists
        has_activity = manager.redis.exists(f"last_activity:{session_id}")
       
        # Check if there are ANY messages (using correct key format)
        message_count = manager.redis.llen(f"messages:list:{session_id}")
       
        # Check if lead_id exists
        has_lead_id = manager.redis.exists(f"lead_id:{session_id}")
       
        # Check if session was ever initialized
        was_initialized = manager.redis.exists(f"session_initialized:{session_id}")
       
        # Check if session has ANY data in Redis
        session_has_data = has_activity or message_count > 0 or has_lead_id or was_initialized
       
        # Determine if session exists and was previously active
        session_was_active = message_count > 0 or was_initialized
       
        if not session_has_data:
            if session_was_active:
                # Session existed before but all data is gone → ARCHIVED/EXPIRED
                logger.info(f"⏰ Session {session_id} expired (was active, now archived)")
                expired = True
                exists = False
            else:
                # Truly new session - never had any data
                logger.info(f"✨ New session {session_id} detected (no Redis data yet)")
                expired = False
                exists = False
        else:
            # Session has data in Redis
            if has_activity and (message_count > 0 or was_initialized):
                # Active session
                logger.info(f"✅ Session {session_id} active (has_activity={has_activity}, messages={message_count})")
                expired = False
                exists = True
            else:
                # Partial data (edge case) - treat as expired if no activity
                logger.warning(f"⚠️ Session {session_id} has partial data (activity={has_activity}, messages={message_count})")
                expired = not has_activity
                exists = True
       
        return {
            "session_id": session_id,
            "expired": expired,
            "exists": exists
        }
    except Exception as e:
        logger.error(f"Error checking session status: {e}")
        # On error, assume session is valid to prevent false expiry
        return {"session_id": session_id, "expired": False, "exists": False}
 
 
@app.post("/chat")
async def chat(request: ChatRequest):
    """
    Stream agent response with Redis session storage.
    Marks session as initialized on first message.
    """
    if not request.query.strip():
        raise HTTPException(status_code=400, detail="Query cannot be empty")
 
    if not request.session_id:
        raise HTTPException(status_code=400, detail="session_id is required")
 
    # Mark session as initialized when first message is sent
    try:
        manager = RedisMessageManager(request.session_id)
        manager.redis.set(f"session_initialized:{request.session_id}", "true")
    except Exception as e:
        logger.warning(f"Could not mark session as initialized: {e}")
 
    async def event_generator() -> AsyncGenerator:
        try:
            async for chunk in process_query(request.query, request.session_id):
                yield f"{json.dumps(chunk)}\n"
 
        except asyncio.CancelledError:
            logger.warning(
                f"⚠️ Client disconnected during stream | session={request.session_id}"
            )
            # Don't re-raise - exit gracefully
            return
 
        except Exception as e:
            logger.error(
                f"Streaming error for session {request.session_id}: {e}",
                exc_info=True
            )
            yield f"{json.dumps({'type': 'error', 'error': str(e)})}\n"
 
 
    return StreamingResponse(
        event_generator(),
        media_type="application/x-ndjson"
    )
 
 
@app.get("/health")
async def health_check():
    """Health check endpoint."""
    try:
        manager = RedisMessageManager("health-check")
        manager.redis.ping()
        return {"status": "healthy", "redis": "connected"}
    except Exception as e:
        return {"status": "unhealthy", "redis": str(e)}
 
 
# ==================== ANALYTICS ENDPOINTS ====================
 
@app.get("/session/{session_id}/transcript")
async def get_transcript(session_id: str):
    """Get complete conversation history with all messages and summary."""
    try:
        manager = RedisMessageManager(session_id)
        transcript = manager.get_full_transcript()
        summary = manager.redis.get(f"summary:{session_id}")
 
        return {
            "session_id": session_id,
            "messages": transcript,
            "message_count": len(transcript),
            "summary": summary if summary else None
        }
    except Exception as e:
        logger.error(f"Error fetching transcript for {session_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))
 
 
@app.get("/session/{session_id}/transcript/formatted")
async def get_transcript_formatted(session_id: str):
    """Get formatted transcript for display (role | content | tokens)."""
    try:
        manager = RedisMessageManager(session_id)
        formatted = manager.get_transcript_formatted()
        return {
            "session_id": session_id,
            "formatted_transcript": formatted
        }
    except Exception as e:
        logger.error(f"Error fetching formatted transcript for {session_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))
 
 
@app.get("/session/{session_id}/stats")
async def get_session_stats(session_id: str):
    """Get session statistics including message counts and token usage."""
    try:
        manager = RedisMessageManager(session_id)
        stats = manager.get_session_stats()
 
        if "error" in stats:
            raise HTTPException(status_code=500, detail=stats["error"])
 
        return stats
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching stats for {session_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))
 
 
@app.delete("/session/{session_id}")
async def clear_session(session_id: str):
    """Clear all session data."""
    try:
        manager = RedisMessageManager(session_id)
        manager.clear_session()
        return {
            "status": "success",
            "message": f"Session {session_id} cleared successfully"
        }
    except Exception as e:
        logger.error(f"Error clearing session {session_id}: {e}")
        raise HTTPException(status_code=500, detail=str(e))
 
 
# ==================== WHATSAPP ENDPOINTS ====================

@app.get("/whatsapp")
async def whatsapp_verify(request: Request):
    """
    WhatsApp webhook verification endpoint.
    Meta calls this once when you register the webhook URL.
    """
    mode = request.query_params.get("hub.mode")
    token = request.query_params.get("hub.verify_token")
    challenge = request.query_params.get("hub.challenge")
    
    success, response = verify_webhook(mode, token, challenge)
    
    if success:
        logger.info(f"✅ WhatsApp webhook verified, returning challenge")
        return int(response)  # Must return challenge as integer
    
    logger.warning(f"❌ WhatsApp webhook verification failed")
    raise HTTPException(status_code=403, detail=response)


@app.post("/whatsapp")
async def whatsapp_webhook(request: Request):
    """
    Handle incoming WhatsApp messages.
    Flow: Parse → Mark Read → Initialize Session → Process → Reply
    """
    try:
        body = await request.json()
        
        # Parse incoming message
        parsed = parse_webhook_payload(body)
        
        if not parsed:
            # Not a text message or invalid payload - acknowledge anyway
            return {"status": "ok"}
        
        phone = parsed["phone"]
        message_text = parsed["message"]
        message_id = parsed["message_id"]
        profile_name = parsed["profile_name"]
        
        logger.info(f"📩 WhatsApp from {phone} ({profile_name}): {message_text[:50]}...")
        
        # Mark message as read (shows ✓✓)
        await mark_as_read(message_id)
        
        # Get session ID (date-based)
        session_id = get_session_id(phone)
        
        # Initialize session
        try:
            manager = RedisMessageManager(session_id)
            
            # Store user info (auto-captured from WhatsApp - no form needed!)
            lead_id_key = f"lead_id:{session_id}"
            if not manager.redis.exists(lead_id_key):
                lead_id = get_lead_id_from_phone(phone)
                manager.redis.set(lead_id_key, lead_id)
                
                # Store WhatsApp user info
                manager.redis.hset(f"user_info:{session_id}", mapping={
                    "phone": phone,
                    "name": profile_name or "WhatsApp User",
                    "source": "whatsapp",
                    "lead_id": lead_id
                })
                logger.info(f"🔗 Created WhatsApp lead: {lead_id} ({profile_name})")
                
                # Check for previous day's context
                previous_summary = get_previous_summary_from_redis(phone, manager.redis)
                if previous_summary:
                    # Store as initial context for today's session
                    manager.redis.set(f"previous_context:{session_id}", previous_summary)
                    logger.info(f"📜 Loaded previous day's context for {phone}")
            
            # Update activity timestamp
            now = datetime.now(timezone.utc).isoformat()
            manager.redis.set(f"last_activity:{session_id}", now)
            manager.redis.set(f"session_initialized:{session_id}", "true")
            
        except Exception as e:
            logger.warning(f"Could not initialize WhatsApp session: {e}")
        
        # Get complete response from agent (non-streaming for WhatsApp)
        full_response = ""
        try:
            async for chunk in process_query(message_text, session_id, channel="whatsapp"):
                # Agent yields type: "token" for text content
                if chunk.get("type") == "token":
                    full_response += chunk.get("content", "")
                    
        except Exception as e:
            logger.error(f"Agent error for WhatsApp: {e}", exc_info=True)
            full_response = "Sorry, I encountered an error processing your request. Please try again."
        
        # Send response if we have one
        if full_response.strip():
            await send_whatsapp_message(phone, full_response)
        else:
            await send_whatsapp_message(phone, "I couldn't generate a response. Please try again.")
        
        return {"status": "ok"}
        
    except Exception as e:
        logger.error(f"WhatsApp webhook error: {e}", exc_info=True)
        # Always return 200 to Meta to prevent retries
        return {"status": "error", "message": str(e)}
   
# ==================== FACEBOOK MESSENGER ENDPOINTS ====================

@app.get("/facebook")
async def facebook_verify(request: Request):
    """
    Facebook Messenger webhook verification endpoint.
    Meta calls this once when you register the webhook URL.
    """
    mode = request.query_params.get("hub.mode")
    token = request.query_params.get("hub.verify_token")
    challenge = request.query_params.get("hub.challenge")
    
    success, response = fb.verify_webhook(mode, token, challenge)
    
    if success:
        logger.info(f"✅ Facebook webhook verified, returning challenge")
        return int(response)  # Must return challenge as integer
    
    logger.warning(f"❌ Facebook webhook verification failed")
    raise HTTPException(status_code=403, detail=response)


@app.post("/facebook")
async def facebook_webhook(request: Request):
    """
    Handle incoming Facebook Messenger messages.
    Flow: Parse → Mark Seen → Show Typing → Initialize Session → Process → Reply
    """
    try:
        body = await request.json()
        
        # Parse incoming message
        parsed = fb.parse_webhook_payload(body)
        
        if not parsed:
            # Not a text message or invalid payload - acknowledge anyway
            return {"status": "ok"}
        
        sender_id = parsed["sender_id"]
        message_text = parsed["message"]
        
        logger.info(f"📩 Facebook from {sender_id}: {message_text[:50]}...")
        
        # Mark message as seen (shows "Seen" indicator)
        await fb.mark_as_seen(sender_id)
        
        # Show typing indicator for better UX
        await fb.send_typing_indicator(sender_id, True)
        
        # Get session ID (date-based)
        session_id = fb.get_session_id(sender_id)
        
        # Initialize session
        try:
            manager = RedisMessageManager(session_id)
            
            # Store user info (auto-captured from Facebook)
            lead_id_key = f"lead_id:{session_id}"
            if not manager.redis.exists(lead_id_key):
                lead_id = fb.get_lead_id_from_sender(sender_id)
                manager.redis.set(lead_id_key, lead_id)
                
                # Try to get user's profile from Facebook
                profile = await fb.get_user_profile(sender_id)
                user_name = "Facebook User"
                if profile:
                    user_name = profile.get('name', 'Facebook User')
                    if not user_name or not user_name.strip():
                        user_name = "Facebook User"
                        logger.warning(f"⚠️ Profile returned but name is empty for {sender_id}, using default")
                
                # Store Facebook user info (same pattern as WhatsApp)
                manager.redis.hset(f"user_info:{session_id}", mapping={
                    "sender_id": sender_id,
                    "name": user_name,
                    "source": "facebook",
                    "lead_id": lead_id
                })
                logger.info(f"🔗 Created Facebook lead: {lead_id} ({user_name})")
                
                # Check for previous day's context
                previous_summary = fb.get_previous_summary_from_redis(sender_id, manager.redis)
                if previous_summary:
                    # Store as initial context for today's session
                    manager.redis.set(f"previous_context:{session_id}", previous_summary)
                    logger.info(f"📜 Loaded previous day's context for {sender_id}")
            else:
                # User returning - refresh their name from Facebook to ensure it's current
                profile = await fb.get_user_profile(sender_id)
                if profile:
                    user_name = profile.get('name', '')
                    if user_name and user_name.strip():
                        manager.redis.hset(f"user_info:{session_id}", "name", user_name)
                        logger.info(f"👤 Updated Facebook name: {user_name}")
            
            # Update activity timestamp
            now = datetime.now(timezone.utc).isoformat()
            manager.redis.set(f"last_activity:{session_id}", now)
            manager.redis.set(f"session_initialized:{session_id}", "true")
            
        except Exception as e:
            logger.warning(f"Could not initialize Facebook session: {e}")
        
        # Get complete response from agent (non-streaming for Facebook)
        full_response = ""
        try:
            async for chunk in process_query(message_text, session_id, channel="facebook"):
                # Agent yields type: "token" for text content
                if chunk.get("type") == "token":
                    full_response += chunk.get("content", "")
                    
        except Exception as e:
            logger.error(f"Agent error for Facebook: {e}", exc_info=True)
            full_response = "Sorry, I encountered an error processing your request. Please try again."
        
        # Turn off typing indicator
        await fb.send_typing_indicator(sender_id, False)
        
        # Send response if we have one
        if full_response.strip():
            await fb.send_facebook_message(sender_id, full_response)
        else:
            await fb.send_facebook_message(sender_id, "I couldn't generate a response. Please try again.")
        
        return {"status": "ok"}
        
    except Exception as e:
        logger.error(f"Facebook webhook error: {e}", exc_info=True)
        # Always return 200 to Meta to prevent retries
        return {"status": "error", "message": str(e)}
# ==================== INSTAGRAM ENDPOINTS ====================

@app.get("/instagram")
async def instagram_verify(request: Request):
    """
    Instagram webhook verification endpoint.
    Meta calls this once when you register the webhook URL.
    """
    mode = request.query_params.get("hub.mode")
    token = request.query_params.get("hub.verify_token")
    challenge = request.query_params.get("hub.challenge")
    
    success, response = ig.verify_webhook(mode, token, challenge)
    
    if success:
        logger.info(f"✅ Instagram webhook verified, returning challenge")
        return int(response)  # Must return challenge as integer
    
    logger.warning(f"❌ Instagram webhook verification failed")
    raise HTTPException(status_code=403, detail=response)


@app.post("/instagram")
async def instagram_webhook(request: Request):
    """
    Handle incoming Instagram DM messages.
    Flow: Parse → Mark Seen → Show Typing → Initialize Session → Process → Reply
    """
    try:
        body = await request.json()
        logger.info(f"Meta post request body {body}")
        # Parse incoming message

        # 30-01-2026 , 12:22 by Munish
        parsed = ig.parse_webhook_payload(body)
        
        if not parsed:
            # Not a text message or invalid payload - acknowledge anyway
            return {"status": "ok"}
        
        sender_id = parsed["sender_id"]
        # sender_id = body["entry"][0]["messaging"][0]["sender"]["id"]

        # recipient_id=body["entry"][0]["messaging"][0]["recipient"]["id"]

        message_text = parsed["message"]
        # message_text =body["entry"][0]["messaging"][0]["message"]["text"]
        
        
        # message_type = parsed["message_type"]
        
        logger.info(f"📩 Instagram from {sender_id}: {message_text[:50]}...")
        
        # Mark message as seen (shows "Seen" indicator)
        await ig.mark_as_seen(sender_id)
        
        # Show typing indicator for better UX
        await ig.send_typing_indicator(sender_id, True)
        
        # Get session ID (date-based)
        session_id = ig.get_session_id(sender_id)
        
        # Initialize session
        try:
            manager = RedisMessageManager(session_id)
            
            # Store user info (auto-captured from Instagram)
            lead_id_key = f"lead_id:{session_id}"
            if not manager.redis.exists(lead_id_key):
                lead_id = ig.get_lead_id_from_sender(sender_id)
                manager.redis.set(lead_id_key, lead_id)
                
                # Try to get user's profile from Instagram
                profile = await ig.get_user_profile(sender_id)
                user_name = "Instagram User"
                if profile:
                    user_name = profile.get('name', 'Instagram User')
                
                # Store Instagram user info
                manager.redis.hset(f"user_info:{session_id}", mapping={
                    "sender_id": sender_id,
                    "name": user_name,
                    "source": "instagram",
                    "lead_id": lead_id
                })
                logger.info(f"🔗 Created Instagram lead: {lead_id} ({user_name})")
                
                # Check for previous day's context
                previous_summary = ig.get_previous_summary_from_redis(sender_id, manager.redis)
                if previous_summary:
                    # Store as initial context for today's session
                    manager.redis.set(f"previous_context:{session_id}", previous_summary)
                    logger.info(f"📜 Loaded previous day's context for {sender_id}")
            
            # Update activity timestamp
            now = datetime.now(timezone.utc).isoformat()
            manager.redis.set(f"last_activity:{session_id}", now)
            manager.redis.set(f"session_initialized:{session_id}", "true")
            
        except Exception as e:
            logger.warning(f"Could not initialize Instagram session: {e}")
        
        # Get complete response from agent (non-streaming for Instagram)
        full_response = ""
        try:
            async for chunk in process_query(message_text, session_id, channel="instagram"):
                # Agent yields type: "token" for text content
                if chunk.get("type") == "token":
                    full_response += chunk.get("content", "")
                    
        except Exception as e:
            logger.error(f"Agent error for Instagram: {e}", exc_info=True)
            full_response = "Sorry, I encountered an error processing your request. Please try again."
        
        # Turn off typing indicator
        await ig.send_typing_indicator(sender_id, False)
        
        # Send response if we have one
        if full_response.strip():
            await ig.send_instagram_message(sender_id, full_response)
        else:
            await ig.send_instagram_message(sender_id, "I couldn't generate a response. Please try again.")
        
        return {"status": "ok"}
        
    except Exception as e:
        logger.error(f"Instagram webhook error: {e}", exc_info=True)
        # Always return 200 to Meta to prevent retries
        return {"status": "error", "message": str(e)}        


# ==================== SERVER ====================
 
if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)