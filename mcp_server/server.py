import os
import json
import time
import logging
from contextlib import asynccontextmanager
from typing import Any, List, Dict, Optional
from email.mime.text import MIMEText
import aiosmtplib
import httpx
from dotenv import load_dotenv
from fastmcp import FastMCP

from client import embeddings, postgres, redis_client

# Configure logger
logging.basicConfig(level=logging.INFO,
                    format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

load_dotenv()

# ============================================================
# CONFIGURATION
# ============================================================
TENANT_ID = os.getenv("AZURE_TENANT_ID")
CLIENT_ID = os.getenv("AZURE_CLIENT_ID")
CLIENT_SECRET = os.getenv("AZURE_CLIENT_SECRET")
SCOPE = os.getenv("AZURE_SCOPE")
TOKEN_FILE = os.getenv("TOKEN_FILE", "azure_token.json")
TOKEN_EXPIRY = int(os.getenv("TOKEN_EXPIRY"))
BASE_URL = os.getenv("DATAVERSE_BASE_URL")

SMTP_HOST = os.getenv("SMTP_HOST")
SMTP_PORT = int(os.getenv("SMTP_PORT"))
SMTP_USER = os.getenv("SMTP_USER")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD")
FROM_EMAIL = os.getenv("FROM_EMAIL")
FROM_NAME = os.getenv("FROM_NAME")


# ============================================================
# TOKEN MANAGEMENT
# ============================================================
async def get_token_from_azure():
    """Fetch a new access token from Azure AD"""
    logger.info("Fetching new token from Azure AD...")
    url = f"https://login.microsoftonline.com/{TENANT_ID}/oauth2/v2.0/token"
    headers = {"Content-Type": "application/x-www-form-urlencoded"}
    data = {
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "scope": SCOPE,
        "grant_type": "client_credentials",
    }

    async with httpx.AsyncClient() as client:
        response = await client.post(url, headers=headers, data=data)
        response.raise_for_status()
        token_data = response.json()
        logger.info("Successfully fetched new token from Azure")
        return token_data["access_token"]


async def save_token(token: str):
    """Save token to JSON file with timestamp"""
    token_data = {
        "token": token,
        "time": time.time(),
        "expires_at": time.time() + TOKEN_EXPIRY
    }
    with open(TOKEN_FILE, "w") as f:
        json.dump(token_data, f, indent=2)
    logger.info(f"Token saved to {TOKEN_FILE}")


async def load_token():
    """Load token from file if it exists and is still valid"""
    if not os.path.exists(TOKEN_FILE):
        return None

    try:
        with open(TOKEN_FILE, "r") as f:
            data = json.load(f)

        if time.time() - data["time"] < TOKEN_EXPIRY:
            return data["token"]
        else:
            return None
    except (json.JSONDecodeError, KeyError) as e:
        logger.error(f"Error loading token file: {e}")
        return None


async def get_token():
    """Get valid token - from cache or fetch new one"""
    token = await load_token()
    if token:
        return token

    token = await get_token_from_azure()
    await save_token(token)
    return token


# ============================================================
# LIFESPAN (CLEANUP)
# ============================================================
@asynccontextmanager
async def lifespan(server: FastMCP):
    yield
    # Shutdown logic
    logger.info("Shutting down... closing connections.")
    await postgres.close()
    redis_client.close()


# Initialize FastMCP
mcp = FastMCP("DB_MCP", lifespan=lifespan)


# ============================================================
# TOOLS
# ============================================================

@mcp.tool()
async def get_knowledge_base(query: str, limit: int = 5) -> Dict[str, Any]:
    """Retrieve relevant document chunks using vector similarity search. Only provide answer for what user has asked."""
    if not query or not query.strip():
        return {"success": False, "error": "Query cannot be empty"}

    limit = max(1, min(limit, 5))

    try:
        # 1. Embed Query
        logger.info(f"Embedding query: '{query[:40]}...'")
        query_embedding = await embeddings.embed_query(query)
        embedding_str = "[" + ",".join(map(str, query_embedding)) + "]"

        # 2. Vector Search (Using connection pool)
        sql = """
            SELECT
                id, document_name, document_url, document_type, content,
                chunk_index,
                1 - (embedding <=> $1::vector)::float as similarity_score
            FROM education_vector_documents
            ORDER BY embedding <=> $1::vector
            LIMIT $2
        """
        async with postgres.acquire() as conn:
            rows = await conn.fetch(sql, embedding_str, limit)

        # 3. Format Results
        documents = [
            {
                "id": str(row["id"]),
                "document_name": row["document_name"],
                "document_url": row["document_url"],
                "document_type": row["document_type"],
                "content": row["content"],
                "chunk_index": row["chunk_index"],
                "similarity_score": round(float(row["similarity_score"]), 4)
            }
            for row in rows
        ]

        logger.info(f"✓ Found {len(documents)} documents")
        return {
            "success": True,
            "query": query,
            "count": len(documents),
            "documents": documents
        }

    except Exception as e:
        logger.error(f"✗ Error: {e}")
        return {"success": False, "error": str(e)}


@mcp.tool()
async def query_postgres(query: str) -> List[Dict[str, Any]] | str:
    """Executes a SQL query against the configured PostgreSQL database."""
    try:
        logger.info(f"Executing query: {query}")
        async with postgres.acquire() as conn:
            results = await conn.fetch(query)
        return [dict(record) for record in results]
    except Exception as e:
        logger.error(f"Database error: {e}")
        return f"Error executing query: {str(e)}"


@mcp.prompt()
async def get_prompt(prompt_id: str) -> str:
    """Retrieve a single prompt_text from PostgreSQL."""
    if not prompt_id:
        return "Error: No prompt_id provided"

    try:
        logger.info(f"Retrieving prompt_id={prompt_id}")
        async with postgres.acquire() as conn:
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

        if not row:
            logger.info(f"Prompt not found: {prompt_id}")
            return f"Error: Prompt not found for ID '{prompt_id}'"

        return row["prompt_text"]

    except Exception as e:
        logger.error(f"Error retrieving prompt: {e}")
        return f"Error: {str(e)}"


# ============================================================
# AZURE / EMAIL / DATAVERSE TOOLS
# ============================================================

@mcp.tool()
async def refresh_azure_token() -> Dict[str, Any]:
    """Fetches a new authentication token from Azure AD."""
    try:
        token = await get_token_from_azure()
        await save_token(token)
        return {
            "status": "success",
            "message": "Token refreshed successfully",
            "token_file": TOKEN_FILE,
            "expires_in_seconds": TOKEN_EXPIRY,
            "expires_at": time.time() + TOKEN_EXPIRY
        }
    except Exception as e:
        logger.error(f"Error refreshing token: {e}")
        return {"status": "error", "message": str(e)}


@mcp.tool()
async def get_token_status() -> Dict[str, Any]:
    """Checks the status of the currently cached Azure AD token."""
    if not os.path.exists(TOKEN_FILE):
        return {"status": "no_token", "message": "No token file found."}

    try:
        with open(TOKEN_FILE, "r") as f:
            data = json.load(f)

        time_remaining = TOKEN_EXPIRY - (time.time() - data["time"])
        is_valid = time_remaining > 0

        return {
            "status": "valid" if is_valid else "expired",
            "token_file": TOKEN_FILE,
            "expires_at": data.get("expires_at", data["time"] + TOKEN_EXPIRY),
            "time_remaining_seconds": max(0, time_remaining),
            "needs_refresh": not is_valid
        }
    except Exception as e:
        return {"status": "error", "message": str(e)}


@mcp.tool()
async def check_lead(
    phone_number: Optional[str] = None, 
    email_id: Optional[str] = None
) -> Dict[str, Any]:
    """
    Checks Dataverse Lead table for the given phone number or email ID. 
    Call this tool whenever a user provides a phone number, an email, or both.
    """
    logger.info(f"Checking lead for phone: {phone_number}, email: {email_id}")

    try:
        # Build the OData Filter dynamically based on what is provided
        filters = []
        if phone_number:
            filters.append(f"zx_mobilenumber eq '{phone_number}'")
        
        if email_id:
            filters.append(f"zx_emailid eq '{email_id}'")

        # Join filters with 'or' logic
        filter_query = " or ".join(filters)

        url = (
            f"{BASE_URL}/zx_leads?"
            f"$filter={filter_query}"
            f"&$select=zx_emailid,zx_leadid,zx_mobilenumber"
        )

        access_token = await get_token()
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json"
        }

        async with httpx.AsyncClient(timeout=60) as client:
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            data = response.json()

        leads = data.get("value", [])

        if not leads:
            return {"status": "not_found", "message": "No lead found"}

        lead = leads[0]
        result = {
            "status": "success",
            "lead_id": lead.get("zx_leadid"),
            "email": lead.get("zx_emailid"),
            "phone": lead.get("zx_mobilenumber"),
        }
        logger.info(f"Lead found: {result}")
        return result

    except Exception as e:
        logger.error(f"Error in check_lead: {str(e)}")
        return {"status": "error", "message": str(e)}


@mcp.tool()
async def send_email(to_email: str, subject: str, html_body: str) -> str:
    """Sends a email when user provides email id to send brochure. Based on conversation this tool will be called."""
    logger.info(f"Sending email to: {to_email}")

    if not SMTP_USER or not SMTP_PASSWORD:
        return "Error: SMTP credentials missing. Check .env file."

    try:
        msg = MIMEText(html_body, 'html', 'utf-8')
        msg['Subject'] = subject
        msg['From'] = f"{FROM_NAME} <{FROM_EMAIL}>"
        msg['To'] = to_email

        await aiosmtplib.send(
            msg,
            hostname=SMTP_HOST,
            port=SMTP_PORT,
            username=SMTP_USER,
            password=SMTP_PASSWORD,
            start_tls=True,
        )

        logger.info(f"Success: Email sent to {to_email}")
        return f"Email sent successfully to {to_email}"

    except Exception as e:
        logger.error(f"Email failed: {e}")
        return f"Error sending email: {str(e)}"


@mcp.tool()
async def create_lead(
    phone: str,
    firstname: Optional[str] = None,
    lastname: Optional[str] = None,
    email: Optional[str] = None,
    city: Optional[str] = None,
    pincode: Optional[str] = None,
    dob: Optional[str] = None,
    gender: Optional[int] = None,
    leadsource: Optional[int] = None,
    leadtype: Optional[int] = None,
    leadstatus: Optional[int] = None,
    priority: Optional[int] = None,
    highestqualification: Optional[int] = None,
    interested_course_id: Optional[str] = None,
    interested_branch_id: Optional[str] = None
) -> Dict[str, Any]:
    """
   reates a lead in Dataverse. Once agent has collected relevant information from user, lead will be created with all the available data. Lead will only be created only if user is new to the system.Create lead with whatever information you have, phone number and name is mandatory.

    """

    logger.info(f"Creating lead with phone: {phone}")

    # -------------------------
    # VALIDATION
    # -------------------------
    if not phone or not phone.isdigit() or len(phone) != 10:
        return {
            "status": "error",
            "message": "Phone number is mandatory and must be exactly 10 digits."
        }

    # -------------------------
    # BUILD PAYLOAD
    # -------------------------
    payload = {
        "zx_mobilenumber": phone,
        "zx_firstname": firstname,
        "zx_lastname": lastname,
        "zx_emailid": email,
        "zx_city": city,
        "zx_pincode": pincode
    }

    if dob:
        payload["zx_dateofbirth"] = dob

    if gender is not None:
        payload["zx_gender"] = int(gender)

    if leadsource is not None:
        payload["zx_leadsource"] = int(leadsource)

    if leadtype is not None:
        payload["zx_leadtype"] = int(leadtype)

    if leadstatus is not None:
        payload["zx_leadstatus"] = int(leadstatus)

    if priority is not None:
        payload["zx_priority"] = int(priority)

    if highestqualification is not None:
        payload["zx_highestqualification"] = int(highestqualification)

    if interested_course_id:
        payload["zx_InterestedCourse@odata.bind"] = f"/zx_courses({interested_course_id})"

    if interested_branch_id:
        payload["zx_InterestedBranch@odata.bind"] = f"/zx_branchs({interested_branch_id})"

    # Remove None values
    payload = {k: v for k, v in payload.items() if v is not None}

    logger.info(f"Dataverse payload: {payload}")

    # -------------------------
    # CALL DATAVERSE
    # -------------------------
    try:
        access_token = await get_token()

        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "OData-MaxVersion": "4.0",
            "OData-Version": "4.0"
        }

        url = f"{BASE_URL}/zx_leads"

        async with httpx.AsyncClient(timeout=60) as client:
            response = await client.post(url, headers=headers, json=payload)

            if response.status_code not in (201, 204):
                logger.error(f"Dataverse error {response.status_code}: {response.text}")
                return {
                    "status": "error",
                    "message": f"Dataverse error {response.status_code}",
                    "details": response.text
                }

        lead_id = response.headers.get("OData-EntityId")
        if lead_id:
            lead_id = lead_id.split("(")[-1].strip(")")

        return {
            "status": "success",
            "message": "Lead created successfully",
            "lead_id": lead_id,
            "created_at": time.time()
        }

    except Exception as e:
        logger.error(f"Create lead failed: {str(e)}")
        return {
            "status": "error",
            "message": str(e)
        }


@mcp.tool()
async def get_courses_with_branches(search_query: str = "") -> Dict[str, Any]:
    """Retrieves Courses and their associated Branches."""
    COURSE_ENTITY_SET = "zx_courses"
    BRANCH_ENTITY_SET = "zx_branchs"
    COURSE_NAME_COL = "zx_coursename"
    BRANCH_NAME_COL = "zx_branchname"
    BRANCH_TO_COURSE_FILTER_COL = "_zx_courseid_value"

    try:
        access_token = await get_token()
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
            "Prefer": "odata.include-annotations=\"*\""
        }

        async with httpx.AsyncClient(timeout=60) as client:
            filter_query = f"?$filter=contains({COURSE_NAME_COL}, '{search_query}')" if search_query else ""
            course_url = f"{BASE_URL}/{COURSE_ENTITY_SET}{filter_query}"
            connector = "&" if "?" in course_url else "?"
            course_url += f"{connector}$select=zx_courseid,{COURSE_NAME_COL}"

            course_res = await client.get(course_url, headers=headers)
            courses = course_res.json().get("value", [])

            if not courses:
                return {"status": "success", "data": []}

            final_results = []
            for course in courses:
                course_id = course.get("zx_courseid")
                branch_url = (
                    f"{BASE_URL}/{BRANCH_ENTITY_SET}?"
                    f"$filter={BRANCH_TO_COURSE_FILTER_COL} eq '{course_id}'"
                    f"&$select=zx_branchid,{BRANCH_NAME_COL}"
                )
                branch_res = await client.get(branch_url, headers=headers)
                raw_branches = branch_res.json().get(
                    "value", []) if branch_res.status_code == 200 else []
                branches_list = [{"branch_name": b.get(BRANCH_NAME_COL), "branch_id": b.get(
                    "zx_branchid")} for b in raw_branches]

                final_results.append({
                    "course_name": course.get(COURSE_NAME_COL),
                    "course_id": course_id,
                    "available_branches": branches_list
                })

            return {"status": "success", "count": len(final_results), "data": final_results}

    except Exception as e:
        return {"status": "error", "message": str(e)}


@mcp.tool()
async def update_lead(lead_id: str, email: Optional[str] = None, phone: Optional[str] = None, city: Optional[str] = None, dob: Optional[str] = None, interested_course_id: Optional[str] = None, interested_branch_id: Optional[str] = None) -> Dict[str, Any]:
    """Updates specific fields of an existing lead. Whenever existing user comes, if any new information is provided then always update that particular lead with new information using this tool"""
    if not lead_id:
        return {"status": "error", "message": "lead_id is mandatory."}

    payload = {}
    if email:
        payload["zx_emailid"] = email
    if phone:
        if phone.isdigit() and len(phone) == 10:
            payload["zx_mobilenumber"] = phone
        else:
            return {"status": "error", "message": "Phone must be 10 digits."}
    if city:
        payload["zx_city"] = city
    if dob:
        payload["zx_dateofbirth"] = dob
    if interested_course_id:
        payload["zx_InterestedCourse@odata.bind"] = f"/zx_courses({interested_course_id})"
    if interested_branch_id:
        payload["zx_InterestedBranch@odata.bind"] = f"/zx_branchs({interested_branch_id})"

    if not payload:
        return {"status": "success", "message": "No fields to update."}

    try:
        access_token = await get_token()
        headers = {"Authorization": f"Bearer {access_token}",
                   "Content-Type": "application/json", "If-Match": "*"}
        clean_id = lead_id.strip("()").strip()
        url = f"{BASE_URL}/zx_leads({clean_id})"

        async with httpx.AsyncClient(timeout=60) as client:
            response = await client.patch(url, headers=headers, json=payload)
            if response.status_code == 204:
                return {"status": "success", "message": "Lead updated successfully", "lead_id": clean_id, "updated_fields": list(payload.keys())}
            else:
                return {"status": "error", "message": f"HTTP {response.status_code}: {response.text}"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@mcp.tool()
async def clear_redis(clear_all: bool, session_id: str = None) -> Dict[str, Any]:
    """
    Clear Redis cache data.
    
    Args:
        clear_all: If True, clears the entire Redis database. If False, clears only the specified session(s).
        session_id: Required when clear_all is False - the session ID(s) to clear. Can be comma-separated for multiple sessions.
    
    Returns:
        Status of the clear operation
    """
    logger.info(f"Redis clear requested: clear_all={clear_all}, session_id={session_id}")
    
    try:
        if clear_all:
            redis_client.client.flushdb()
            logger.info("✓ Redis: All data cleared")
            return {"status": "success", "message": "All Redis data cleared successfully"}
        
        else:
            if not session_id:
                return {
                    "status": "error",
                    "message": "session_id is required when clear_all is False"
                }
            
            # Split comma-separated session IDs and strip whitespace
            session_ids = [sid.strip() for sid in session_id.split(",") if sid.strip()]
            
            total_deleted = 0
            cleared_sessions = []
            
            for sid in session_ids:
                # Define all possible session-related key patterns
                session_keys = [
                    f"messages:list:{sid}",
                    f"summary:{sid}",
                    f"user_count:{sid}",
                    f"last_summarized_index:{sid}",
                    f"count:{sid}",
                    f"summary_in_progress:{sid}",
                    f"last_activity:{sid}",
                    f"created_at:{sid}"
                ]
                
                # Delete all session keys
                deleted_count = 0
                for key in session_keys:
                    deleted_count += redis_client.client.delete(key)
                
                total_deleted += deleted_count
                cleared_sessions.append(sid)
                logger.info(f"✓ Redis: Session {sid} cleared ({deleted_count} keys deleted)")
            
            return {
                "status": "success",
                "message": f"{len(cleared_sessions)} session(s) cleared successfully",
                "sessions_cleared": cleared_sessions,
                "keys_deleted": total_deleted
            }
    
    except Exception as e:
        logger.error(f"✗ Redis clear error: {e}")
        return {"status": "error", "message": str(e)}


if __name__ == "__main__":
    mcp.run(transport="streamable-http", port=8001,
            host="0.0.0.0", path="/education")
