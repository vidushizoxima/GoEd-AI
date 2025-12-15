import os
import json
import time
import logging
import base64
from contextlib import asynccontextmanager
from typing import Any, List, Dict, Optional
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from email.mime.base import MIMEBase
from email import encoders
import aiosmtplib
import asyncpg
import httpx
from dotenv import load_dotenv
from fastmcp import FastMCP
 
# Configure logger
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)
 
load_dotenv()
 
# Global variable to hold the database pool
POOL: asyncpg.Pool | None = None
 
# Azure AD Configuration
TENANT_ID = os.getenv("AZURE_TENANT_ID")
CLIENT_ID = os.getenv("AZURE_CLIENT_ID")
CLIENT_SECRET = os.getenv("AZURE_CLIENT_SECRET")
SCOPE = os.getenv("AZURE_SCOPE")
TOKEN_FILE = os.getenv("TOKEN_FILE", "azure_token.json")
TOKEN_EXPIRY = int(os.getenv("TOKEN_EXPIRY", "3600"))  # 1 hour default
BASE_URL = os.getenv("DATAVERSE_BASE_URL")

# Email Configuration
SMTP_HOST = os.getenv("SMTP_HOST")
SMTP_PORT = int(os.getenv("SMTP_PORT"))
SMTP_USER = os.getenv("SMTP_USER")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD")
FROM_EMAIL = os.getenv("FROM_EMAIL")
FROM_NAME = os.getenv("FROM_NAME")
 
 
# Token Management Functions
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
        logger.info(f"Token file {TOKEN_FILE} not found")
        return None
 
    try:
        with open(TOKEN_FILE, "r") as f:
            data = json.load(f)
 
        # Check if token is still valid
        if time.time() - data["time"] < TOKEN_EXPIRY:
            logger.info("Using cached token")
            return data["token"]
        else:
            logger.info("Cached token expired")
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
 
 
@asynccontextmanager
async def lifespan(server: FastMCP):
    """
    Lifespan context manager to handle database connection pooling.
    This runs before the server starts accepting requests and cleans up after shutdown.
    """
    global POOL
 
    # Construct Database URL or parameters
    pg_user = os.getenv("POSTGRES_USER")
    pg_password = os.getenv("POSTGRES_PASSWORD")
    pg_host = os.getenv("POSTGRES_HOST")
    pg_db = os.getenv("POSTGRES_DATABASE")
    pg_port = os.getenv("POSTGRES_PORT")
 
    try:
        logger.info("Creating PostgreSQL connection pool...")
        POOL = await asyncpg.create_pool(
            user=pg_user,
            password=pg_password,
            host=pg_host,
            port=pg_port,
            database=pg_db,
            min_size=1,
            max_size=10,
        )
        logger.info("Database connection pool created successfully.")
        yield
    except Exception as e:
        logger.error(f"Failed to initialize database pool: {e}")
        raise
    finally:
        if POOL:
            logger.info("Closing database connection pool...")
            await POOL.close()
            logger.info("Database pool closed.")
 
 
# Initialize FastMCP
mcp = FastMCP("DB_MCP", lifespan=lifespan)
 
 
# PostgreSQL Tool
@mcp.tool()
async def query_postgres(query: str) -> List[Dict[str, Any]] | str:
    """
    Executes a SQL query against the configured PostgreSQL database.
    Use this tool to fetch data using SELECT statements.
    """
    global POOL
    if POOL is None:
        return "Database pool is not initialized."
 
    try:
        async with POOL.acquire() as connection:
            logger.info(f"Executing query: {query}")
            results = await connection.fetch(query)
            return [dict(record) for record in results]
 
    except asyncpg.PostgresError as e:
        logger.error(f"Database error: {e}")
        return f"Error executing query: {str(e)}"
    except Exception as e:
        logger.error(f"Unexpected error: {e}")
        return f"Unexpected error: {str(e)}"
 
 
# Azure Token Management Tools
@mcp.tool()
async def refresh_azure_token() -> Dict[str, Any]:
    """
    Fetches a new authentication token from Azure AD and saves it to a JSON file.
    This tool forces a token refresh regardless of the cached token's validity.
   
    Returns information about the newly fetched token including expiration time.
    """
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
        return {
            "status": "error",
            "message": str(e)
        }
 
 
@mcp.tool()
async def get_token_status() -> Dict[str, Any]:
    """
    Checks the status of the currently cached Azure AD token.
   
    Returns information about token validity, expiration time, and whether a refresh is needed.
    """
    if not os.path.exists(TOKEN_FILE):
        return {
            "status": "no_token",
            "message": "No token file found. Use refresh_azure_token to fetch a new token.",
            "token_file": TOKEN_FILE
        }
   
    try:
        with open(TOKEN_FILE, "r") as f:
            data = json.load(f)
       
        time_remaining = TOKEN_EXPIRY - (time.time() - data["time"])
        is_valid = time_remaining > 0
       
        return {
            "status": "valid" if is_valid else "expired",
            "token_file": TOKEN_FILE,
            "created_at": data["time"],
            "expires_at": data.get("expires_at", data["time"] + TOKEN_EXPIRY),
            "time_remaining_seconds": max(0, time_remaining),
            "needs_refresh": not is_valid
        }
    except Exception as e:
        logger.error(f"Error checking token status: {e}")
        return {
            "status": "error",
            "message": str(e)
        }

@mcp.tool()
async def check_lead(phone_number: str) -> Dict[str, Any]:
    """
    Checks Dataverse Lead table for the given phone number and returns:
    - name
    - email
    - graduation status
    - course details

    Args:
        phone_number: The phone number to search for in Dataverse Lead table
    """

    logger.info(f"Checking lead for phone: {phone_number}")

    try:
        # 1. Validate phone number before calling Dataverse
        if not phone_number.isdigit() or len(phone_number) != 10:
            return {
                "status": "error",
                "message": "Invalid phone number. Must be 10 digits."
            }

      
        url = (
            f"{BASE_URL}/zx_leads?"
            f"$filter=zx_mobilenumber eq '{phone_number}'"
            f"&$select=zx_emailid,zx_leadid"
        )

        logger.info(f"Dataverse URL: {url}")

        # 3. Get access token
        access_token = await get_token()
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json"
        }

        # 4. Call Dataverse
        async with httpx.AsyncClient(timeout=60) as client:
            response = await client.get(url, headers=headers)
            response.raise_for_status()
            data = response.json()

        leads = data.get("value", [])

        # 5. If no lead found
        if not leads:
            return {
                "status": "not_found",
                "message": "No lead found with this phone number"
            }

        # 6. Lead found → return essential fields
        lead = leads[0]

        result = {
            "status": "success",
            "lead_id": lead.get("zx_leadid"),
            "email": lead.get("zx_emailid"),
         
        }

        logger.info(f"Lead found: {result}")
        return result

    except httpx.HTTPStatusError as e:
        logger.error(f"HTTP error in check_lead: {e}")
        return {
            "status": "error",
            "message": f"HTTP {e.response.status_code}: {str(e)}"
        }

    except Exception as e:
        logger.error(f"Error in check_lead: {str(e)}")
        return {
            "status": "error",
            "message": str(e)
        }

@mcp.tool()
async def send_email(to_email: str, subject: str, html_body: str) -> str:
    """
    Sends a simple HTML email to a single recipient.
    
    Args:
        to_email: The recipient's email address.
        subject: The subject line of the email.
        html_body: The content of the email (HTML supported).
    """
    logger.info(f"Sending email to: {to_email}")

    # 1. Check Configuration
    if not SMTP_USER or not SMTP_PASSWORD:
        return "Error: SMTP credentials missing. Check .env file."

    try:
        # 2. Construct the Message
        msg = MIMEText(html_body, 'html', 'utf-8')
        msg['Subject'] = subject
        msg['From'] = f"{FROM_NAME} <{FROM_EMAIL}>"
        msg['To'] = to_email

        # 3. Send via SMTP - Use the same approach as your working test
        await aiosmtplib.send(
            msg,
            hostname=SMTP_HOST,
            port=SMTP_PORT,
            username=SMTP_USER,
            password=SMTP_PASSWORD,
            start_tls=True,  # This works with aiosmtplib.send()
        )

        logger.info(f"Success: Email sent to {to_email}")
        return f"Email sent successfully to {to_email}"

    except aiosmtplib.SMTPAuthenticationError:
        logger.error("SMTP Authentication failed.")
        return "Error: Authentication failed. Check your email and App Password."
        
    except Exception as e:
        logger.error(f"Email failed: {e}")
        return f"Error sending email: {str(e)}"
async def create_lead(lead: Dict[str, Any]) -> Dict[str, Any]:
    """
    Creates a lead in Dataverse.

    """

    logger.info(f"Creating lead with data: {lead}")

    try:
        # 1. Mandatory validations
        phone = lead.get("phone")
        if not phone or not phone.isdigit() or len(phone) != 10:
            return {
                "status": "error",
                "message": "Invalid or missing phone number"
            }

        # 2. Construct Dataverse payload
        payload = {
            "zx_firstname": lead.get("firstname"),
            "zx_lastname": lead.get("lastname"),
            "zx_emailid": lead.get("email"),
            "zx_city": lead.get("city"),
            "zx_pincode": lead.get("pincode"),    
            "zx_mobilenumber": phone
        }


        # Choice fields (numeric only)
        if lead.get("gender") is not None:
            payload["zx_gender"] = int(lead["gender"])

        if lead.get("leadscore") is not None:
            payload["zx_leadscore"] = int(lead["leadscore"])

        if lead.get("leadsource") is not None:
            payload["zx_leadsource"] = int(lead["leadsource"])    

        if lead.get("leadtype") is not None:
            payload["zx_leadtype"] = int(lead["leadtype"])   

        if lead.get("leadstate") is not None:
            payload["zx_leadstate"] = int(lead["leadstate"]) 

        if lead.get("highestqualification") is not None:
            payload["zx_highestqualification"] = int(lead["highestqualification"]) 

        if lead.get("interestedprogram") is not None:
            payload["zx_interestedprogram"] = int(lead["interestedprogram"])        

        # Lookup fields (@odata.bind)
        # if lead.get("course_id"):
        #     payload["zx_courseid@odata.bind"] = (
        #         f"/zx_courses({lead['course_id']})"
        #     )

        # if lead.get("college_id"):
        #     payload["zx_collegeid@odata.bind"] = (
        #         f"/zx_colleges({lead['college_id']})"
        #     )

        logger.info(f"Dataverse payload: {payload}")

        # 3. Dataverse call
        url = f"{BASE_URL}/zx_leads"
        access_token = await get_token()

        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "OData-MaxVersion": "4.0",
            "OData-Version": "4.0"
        }

        async with httpx.AsyncClient(timeout=60) as client:
            response = await client.post(url, headers=headers, json=payload)
            response.raise_for_status()

        # 4. Extract created lead ID
        lead_id = response.headers.get("OData-EntityId")
        if lead_id:
            lead_id = lead_id.split("(")[-1].strip(")")

        return {
            "status": "success",
            "message": "Lead created successfully",
            "lead_id": lead_id
        }

    except httpx.HTTPStatusError as e:
        logger.error(f"Dataverse error: {e.response.text}")
        return {
            "status": "error",
            "message": f"HTTP {e.response.status_code}: {e.response.text}"
        }

    except Exception as e:
        logger.error(f"Unexpected error in create_lead: {e}")
        return {
            "status": "error",
            "message": str(e)
        }

if __name__ == "__main__":
    # Run the MCP server with HTTP transport
    mcp.run(transport="streamable-http", port=8001,host="0.0.0.0", path="/education")