import os
import time
import logging
import base64
import tempfile
import httpx
from contextlib import asynccontextmanager
from typing import Any, Dict, Optional
from email.mime.text import MIMEText
from dotenv import load_dotenv
from fastmcp import FastMCP
from starlette.responses import JSONResponse
import aiosmtplib
from openpyxl import load_workbook
from datetime import datetime
import asyncio
from email.mime.text import MIMEText
import aiosmtplib
from typing import Dict, Any


from client import embeddings, postgres, redis_client, dataverse

# Configure logger
logging.basicConfig(level=logging.INFO,format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

load_dotenv()

# ============================================================
# SMTP CONFIGURATION
# ============================================================
SMTP_HOST = os.getenv("SMTP_HOST")
SMTP_PORT = int(os.getenv("SMTP_PORT"))
SMTP_USER = os.getenv("SMTP_USER")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD")
FROM_EMAIL = os.getenv("FROM_EMAIL")
FROM_NAME = os.getenv("FROM_NAME")
# ============================================================
# EXCEL LEAD CONFIG
# ============================================================
EXCEL_PATH = os.path.abspath("data/Goedaileads.xlsx")

excel_lock = asyncio.Lock()

LEAD_NOTIFY_EMAIL = "vidushi.sharma@zoxima.com"



# ============================================================
# WHATSAPP CONFIGURATION
# ============================================================
WHATSAPP_TOKEN = os.getenv("WHATSAPP_TOKEN")
WHATSAPP_PHONE_NUMBER_ID = os.getenv("WHATSAPP_PHONE_NUMBER_ID")


# ============================================================
# LIFESPAN (CLEANUP)
# ============================================================
@asynccontextmanager
async def lifespan(server: FastMCP):
    yield
    # Shutdown logic
    logger.info("Shutting down... closing connections.")
    await postgres.close()
    await dataverse.close()
    redis_client.close()


# Initialize FastMCP
mcp = FastMCP("DB_MCP", lifespan=lifespan)


# ============================================================
# HEALTH CHECK ENDPOINT
# ============================================================

@mcp.custom_route("/education/health", methods=["GET"])
async def health_check(request):
    """Health check endpoint for Kubernetes liveness/readiness probes."""
    return JSONResponse({"status": "healthy", "service": "education-mcp-server"})


# ============================================================
# TOOLS
# ============================================================
@mcp.tool()
async def check_excel_lead(
    name: str,
    email: str
) -> Dict[str, Any]:
    """
    TOOL PROMPT:
    Call this tool when BOTH name and email are available.
    Use it to check if the user already exists.
    If found, greet user as returning.
    If not found, proceed to create a new lead.
    """

    async with excel_lock:
        wb = load_workbook(EXCEL_PATH)
        ws = wb.active

        for row in ws.iter_rows(min_row=2, values_only=True):
            row_name, row_email, row_phone, row_question, created_at = row

            if (
                row_name
                and row_email
                and row_name.lower() == name.lower()
                and row_email.lower() == email.lower()
            ):
                return {
                    "status": "found",
                    "lead": {
                        "name": row_name,
                        "email": row_email,
                        "phone": row_phone,
                        "question": row_question,
                        "created_at": created_at
                    }
                }

    return {"status": "not_found"}



    
async def _send_email_internal(
    to_email: str,
    subject: str,
    html_body: str
) -> Dict[str, Any]:
    """
    Internal SMTP email sender.
    This function MUST NOT be decorated with @mcp.tool().
    It is safe to call from other MCP tools.
    """

    # Basic safety check
    if not SMTP_HOST or not SMTP_PORT or not SMTP_USER or not SMTP_PASSWORD:
        return {
            "success": False,
            "error": "SMTP configuration missing in environment variables"
        }

    try:
        msg = MIMEText(html_body, "html", "utf-8")
        msg["Subject"] = subject
        msg["From"] = f"{FROM_NAME} <{FROM_EMAIL}>"
        msg["To"] = to_email

        await aiosmtplib.send(
            msg,
            hostname=SMTP_HOST,
            port=SMTP_PORT,
            username=SMTP_USER,
            password=SMTP_PASSWORD,
            start_tls=(SMTP_PORT == 587),
            use_tls=(SMTP_PORT == 465),
            timeout=30
        )

        logger.info(f"✓ Email sent successfully to {to_email}")

        return {
            "success": True,
            "to": to_email
        }

    except Exception as e:
        logger.exception("✗ SMTP SEND FAILED")

        return {
            "success": False,
            "error": str(e),
            "to": to_email
        }



@mcp.tool()
async def create_excel_lead_and_notify(
    name: str,
    email: str,
    phone: str,
    question: str = ""
) -> Dict[str, Any]:
    """
    Creates a lead in Excel and sends internal email notification.
    Excel write is atomic. Email failure is explicitly reported.
    """

    if not name or not email or not phone:
        return {
            "status": "error",
            "message": "Name, email, and phone are required"
        }

    created_at = datetime.utcnow().isoformat()

    # ---------------------------
    # 1️⃣ WRITE TO EXCEL
    # ---------------------------
    try:
        async with excel_lock:
            wb = load_workbook(EXCEL_PATH)
            ws = wb.active

            ws.append([
                name.strip(),
                email.strip(),
                phone.strip(),
                question.strip(),
                created_at
            ])

            wb.save(EXCEL_PATH)

        logger.info(f"✓ Excel lead created for {email}")

    except Exception as e:
        logger.exception("✗ Excel write failed")
        return {
            "status": "error",
            "message": "Failed to save lead in Excel",
            "error": str(e)
        }

    # ---------------------------
    # 2️⃣ SEND EMAIL NOTIFICATION
    # ---------------------------
    email_body = f"""
    <h3>New Lead Created</h3>
    <p><b>Name:</b> {name}</p>
    <p><b>Email:</b> {email}</p>
    <p><b>Phone:</b> {phone}</p>
    <p><b>Question:</b> {question or "N/A"}</p>
    <p><b>Created At:</b> {created_at}</p>
    """

    email_result = await _send_email_internal(
        to_email=LEAD_NOTIFY_EMAIL,
        subject="New Lead Created – Internal Notification",
        html_body=email_body
    )

    if not email_result.get("success"):
        logger.error(f"✗ Email failed: {email_result.get('error')}")
        return {
            "status": "partial_success",
            "message": "Lead created, but email notification failed",
            "email_error": email_result.get("error")
        }

    # ---------------------------
    # 3️⃣ FINAL SUCCESS
    # ---------------------------
    return {
        "status": "success",
        "message": "Lead created and email notification sent successfully"
    }

@mcp.tool()
async def get_knowledge_base(
    query: str, 
    limit: int = 5,
    source: str = "Zox-edu-ai"
) -> Dict[str, Any]:
    """
    Retrieve relevant document chunks using vector similarity search. 
    Only provide answer for what user has asked.
    
    Args:
        query: The search query text
        limit: Maximum number of results (1-5)
        source: Filter by source system - 'Product-AI' or 'Zox-edu-ai' (default: 'Zox-edu-ai')
    """
    if not query or not query.strip():
        return {"success": False, "error": "Query cannot be empty"}

    limit = max(1, min(limit, 5))
    
    # Validate source
    valid_sources = ["Product-AI", "Zox-edu-ai"]
    if source not in valid_sources:
        return {"success": False, "error": f"Invalid source. Must be one of: {valid_sources}"}

    try:
        # 1. Embed Query
        logger.info(f"Embedding query: '{query[:40]}...' (source: {source})")
        query_embedding = await embeddings.embed_query(query)
        embedding_str = "[" + ",".join(map(str, query_embedding)) + "]"

        # 2. Vector Search with source filter
        sql = """
            SELECT
                id, document_name, document_url, document_type, content,
                chunk_index, source,
                1 - (embedding <=> $1::vector)::float as similarity_score
            FROM education_vector_documents
            WHERE source = $3::source_enum
            ORDER BY embedding <=> $1::vector
            LIMIT $2
        """
        async with postgres.acquire() as conn:
            rows = await conn.fetch(sql, embedding_str, limit, source)

        # 3. Format Results
        documents = [
            {
                "id": str(row["id"]),
                "document_name": row["document_name"],
                "document_url": row["document_url"],
                "document_type": row["document_type"],
                "content": row["content"],
                "chunk_index": row["chunk_index"],
                "source": row["source"],
                "similarity_score": round(float(row["similarity_score"]), 4)
            }
            for row in rows
        ]

        logger.info(f"✓ Found {len(documents)} documents for source '{source}'")
        return {
            "success": True,
            "query": query,
            "source": source,
            "count": len(documents),
            "documents": documents
        }

    except Exception as e:
        logger.error(f"✗ Error: {e}")
        return {"success": False, "error": str(e)}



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




@mcp.tool()
async def check_lead(
    phone_number: Optional[str] = None, 
    email_id: Optional[str] = None
) -> Dict[str, Any]:
    """
    Checks Dataverse Lead table for the given phone number or email ID. 
    Call this tool whenever a user provides a phone number, an email, or both.
    Returns lead information including previous conversation context to avoid asking duplicate questions.
    """
    logger.info(f"Checking lead for phone: {phone_number}, email: {email_id}")

    try:
        # Build the OData Filter dynamically
        filters = []
        if phone_number:
            filters.append(f"zx_mobilenumber eq '{phone_number}'")
        if email_id:
            filters.append(f"zx_emailid eq '{email_id}'")

        if not filters:
            return {"status": "error", "message": "No search criteria provided"}

        filter_query = " or ".join(filters)
        # UPDATED: Added zx_context to the select query
        endpoint = f"zx_leads?$filter={filter_query}&$select=zx_emailid,zx_leadid,zx_mobilenumber,zx_context"
        
        # Use dataverse client
        data = await dataverse.get(endpoint)
        leads = data.get("value", [])

        if not leads:
            return {"status": "not_found", "message": "No lead found"}

        # Extract Lead ID and context for the Orchestrator
        lead = leads[0]
        context = lead.get("zx_context", "")
        
        result = {
            "status": "success",
            "lead_id": lead.get("zx_leadid"),
            "email": lead.get("zx_emailid"),
            "phone": lead.get("zx_mobilenumber"),
            "previous_context": context if context else None,  # Include previous chat context
        }
        
        if context:
            logger.info(f"Lead found with previous context: {result}")
        else:
            logger.info(f"Lead found (no previous context): {result}")
            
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
async def create_enquiry_lead(
    phone: str,
    leadname: str,
    email: Optional[str] = None,
    # Standard choice fields
    leadtype: int = 128780003, # Defaulting to Enquiry/Student context
    leadsource: int = 128780000, # Website
) -> Dict[str, Any]:
    """
    Creates an initial ENQUIRY lead with basic contact information.

    - IMPORTANT: You MUST store this lead_id internally to use for any subsequent 
  calls to 'create_complete_lead'. Never ask the user for this ID.
    
    **When to call:**
    - After getting Name + Phone/Email from a NEW user (check_lead returned not_found)
    - This creates a basic lead record
    
    **What it does:**
    - Creates lead with type = ENQUIRY (128780003)
    - Returns lead_id for future updates
    
    **Next step:**
    - Save the lead_id
    - Collect profiling information (10th%, 12th%, etc.)
    - Call create_complete_lead with all collected info
    """
    if not phone or not phone.isdigit() or len(phone) != 10:
        return {"status": "error", "message": "Valid 10-digit phone required."}
    
    payload = {
        "zx_mobilenumber": phone,
        "zx_leadname": leadname,
        "zx_emailid": email,
        "zx_leadtype": leadtype, # Set as Enquiry value
        "zx_leadsource": leadsource
    }
    
    try:
        status_code, headers, body = await dataverse.post("zx_leads", payload)
        lead_id = headers.get("OData-EntityId", "").split("(")[-1].strip(")")
        return {"status": "success", "lead_id": lead_id, "message": "Enquiry lead created."}
    except Exception as e:
        return {"status": "error", "message": str(e)}        
    
@mcp.tool()
async def create_complete_lead(
    lead_id: str, 
    email: Optional[str] = None, 
    phone: Optional[str] = None, 
    city: Optional[str] = None, 
    zx_thpercentage: Optional[float] = None, # 10th %
    zx_th: Optional[float] = None,           # 12th %
    highestqualification: Optional[int] = None,
    leadtype: Optional[int] = None,
    leadscore: Optional[int] = None,
    priority: Optional[int] = None,
    interested_course_id: Optional[str] = None, 
    interested_branch_id: Optional[str] = None
) -> Dict[str, Any]:
    """
    Updates an ENQUIRY lead with profile information and upgrades lead type. Call this tool after collecting relevant information from conversation.
    Do not forget to invoke this tool when it's a new lead.
    **in lead_id always pass the GUID/lead_id captured when create_enquiry_lead was called earlier**
    
    **When to call:**
    - AFTER collecting ALL profiling information (10th%, 12th%, stream, exams, etc.)
    - Uses the lead_id from create_enquiry_lead
    
    **What it does:**
    - Updates lead with academic info
    - Automatically upgrades lead type:
      * LEAD (128780004) if 10th & 12th > 60% AND graduated
      * SUSPECT/PROSPECT (128780005) if not graduated or 12th appearing

        <field_mappings>
        <highestqualification description="Educational level of the lead">
            <option value="128780000">12th - High school completed</option>
            <option value="128780001">Diploma - Vocational diploma</option>
            <option value="128780002">Graduation - Bachelor's degree</option>
            <option value="128780003">Post Graduation - Master's or higher</option>
            <option value="128780004">Other - Any other qualification</option>
        </highestqualification>
        
        <leadtype description="Category of the lead">
            <option value="128780000">Student - Current student or recent graduate</option>
            <option value="128780001">Parent - Guardian inquiring for child</option>
            <option value="128780002">Working Professional - Employed individual seeking courses</option>
        </leadtype>
        
        <leadsource description="Fixed value for website source">
            <option value="128780000">Website - All leads come from website currently</option>
        </leadsource>

        <leadscore description="Fixed value for website source">
            - score of lead will be determined based on entrance exam scores, 10th & 12th percentage,graduation score, job experience.
        </leadscore>
        
        <priority description="Lead quality score based on academic performance">
            Choose based on overall lead quality:
            <option value="128780000">High Priority - Excellent scores (90%+), top entrance ranks, clear goals, relevant experience</option>
            <option value="128780001">Medium Priority - Good scores (70-89%), decent entrance results, some clarity</option>
            <option value="128780002">Low Priority - Average/below scores (below 70%), unclear background or goals</option>
        </priority>
    </field_mappings>  

    <lead_type_logic_mapping>
        - ENQUIRY: Value 128780003 (Initial state after Name/Phone)
        - LEAD: Value 128780004 (Update to this if 10th & 12th > 60% AND Graduated/Exp)
        - SUSPECT/PROSPECT: Value 128780005 (Update to this if not graduated or 12th appearing)
    </lead_type_logic_mapping>
    
    <qualification_logic>
    1. LEAD: If 10th(zx_thpercentage) & 12th(zx_th) > 60% AND (Graduated OR has Job Experience/Entrance Exam).
    2. SUSPECT/PROSPECT: If user is not graduated, pursuing graduation, or will pass 12th this year.
    3. ENQUIRY: Initial status for all new contacts.
    </qualification_logic>
    """
    if not lead_id:
        return {"status": "error", "message": "lead_id is mandatory."}

    payload = {}
    if email: payload["zx_emailid"] = email
    if phone: payload["zx_mobilenumber"] = phone
    if city: payload["zx_city"] = city
    if zx_thpercentage is not None: payload["zx_thpercentage"] = zx_thpercentage
    if zx_th is not None: payload["zx_th"] = zx_th
    if leadtype is not None: payload["zx_leadtype"] = leadtype
    if leadscore is not None: payload["zx_leadscore"] = leadscore
    if priority is not None: payload["zx_priority"] = priority
    if highestqualification is not None: payload["zx_highestqualification"] = highestqualification
    
    if interested_course_id:
        payload["zx_InterestedCourse@odata.bind"] = f"/zx_courses({interested_course_id})"
    if interested_branch_id:
        payload["zx_InterestedBranch@odata.bind"] = f"/zx_branchs({interested_branch_id})"

    try:
        clean_id = lead_id.strip("()").strip()
        status_code, response_text = await dataverse.patch(f"zx_leads({clean_id})", payload)
        
        if status_code == 204:
            return {"status": "success", "lead_id": clean_id, "updated_fields": list(payload.keys())}
        return {"status": "error", "message": f"Dataverse error: {status_code}"}
    except Exception as e:
        return {"status": "error", "message": str(e)}    


# @mcp.tool()
# async def create_lead(
#     phone: str,
#     leadname: Optional[str] = None,
#     email: Optional[str] = None,
#     city: Optional[str] = None,
#     pincode: Optional[str] = None,
#     dob: Optional[str] = None,
#     gender: Optional[int] = None,
#     leadsource: Optional[int] = None,
#     leadscore: Optional[str] = None,
#     leadtype: Optional[int] = None,
#     leadstatus: Optional[int] = None,
#     priority: Optional[int] = None,
#     highestqualification: Optional[int] = None,
#     interested_course_id: Optional[str] = None,
#     interested_branch_id: Optional[str] = None
# ) -> Dict[str, Any]:
#     """
#     Creates a lead in Dataverse after collecting relevant information from conversation.
    
#     <required_fields>
#         - phone: 10-digit mobile number (mandatory)
#         - leadname: Full name of the lead
#     </required_fields>
    
#     <field_mappings>
#         <highestqualification description="Educational level of the lead">
#             <option value="128780000">12th - High school completed</option>
#             <option value="128780001">Diploma - Vocational diploma</option>
#             <option value="128780002">Graduation - Bachelor's degree</option>
#             <option value="128780003">Post Graduation - Master's or higher</option>
#             <option value="128780004">Other - Any other qualification</option>
#         </highestqualification>
        
#         <leadtype description="Category of the lead">
#             <option value="128780000">Student - Current student or recent graduate</option>p
#             <option value="128780001">Parent - Guardian inquiring for child</option>
#             <option value="128780002">Working Professional - Employed individual seeking courses</option>
#         </leadtype>
        
#         <leadsource description="Fixed value for website source">
#             <option value="128780000">Website - All leads come from website currently</option>
#         </leadsource>

#         <leadscore description="Fixed value for website source">
#             - score of lead will be determined based on entrance exam scores, 10th & 12th percentage,graduation score, job experience.
#         </leadscore>
        
#         <priority description="Lead quality score based on academic performance">
#             Choose based on overall lead quality:
#             <option value="128780000">High Priority - Excellent scores (90%+), top entrance ranks, clear goals, relevant experience</option>
#             <option value="128780001">Medium Priority - Good scores (70-89%), decent entrance results, some clarity</option>
#             <option value="128780002">Low Priority - Average/below scores (below 70%), unclear background or goals</option>
#         </priority>
#     </field_mappings>
    
#     <instructions>
#         - Infer highestqualification and leadtype from conversation context
#         - Always set leadsource to 128780000 (website)
#         - Evaluate priority based on academic performance, entrance scores, work experience, and career clarity
#         - Send numeric values without commas (e.g., 1287880000)
#         - Call this tool once sufficient information is gathered
#     </instructions>
#     """
#     logger.info(f"Creating lead with phone: {phone}")
    
#     if not phone or not phone.isdigit() or len(phone) != 10:
#         return {
#             "status": "error",
#             "message": "Phone number is mandatory and must be exactly 10 digits."
#         }
    
#     payload = {
#         "zx_mobilenumber": phone,
#         "zx_leadname": leadname,
#         "zx_emailid": email,
#         "zx_city": city,
#         "zx_pincode": pincode
#     }
    
#     # if dob: payload["zx_dateofbirth"] = dob
#     # if gender is not None: payload["zx_gender"] = int(gender)
#     if leadscore is not None: payload["zx_leadscore"] = int(leadscore)
#     if leadsource is not None: payload["zx_leadsource"] = int(leadsource)
#     if leadtype is not None: payload["zx_leadtype"] = int(leadtype)
#     if leadstatus is not None: payload["zx_leadstatus"] = int(leadstatus)
#     if priority is not None: payload["zx_priority"] = int(priority)
#     if highestqualification is not None: payload["zx_highestqualification"] = int(highestqualification)
    
#     # if interested_course_id:
#     #     payload["zx_InterestedCourse@odata.bind"] = f"/zx_courses({interested_course_id})"
#     # if interested_branch_id:
#     #     payload["zx_InterestedBranch@odata.bind"] = f"/zx_branchs({interested_branch_id})"
   
#     payload = {k: v for k, v in payload.items() if v is not None}
    
#     try:
#         status_code, headers, body = await dataverse.post("zx_leads", payload)
#         if status_code not in (201, 204):
#             return {
#                 "status": "error",
#                 "message": f"Dataverse error {status_code}",
#                 "details": body
#             }
        
#         lead_id = headers.get("OData-EntityId") or headers.get("odata-entityid")
#         if lead_id:
#             lead_id = lead_id.split("(")[-1].strip(")")
        
#         return {
#             "status": "success",
#             "message": "Lead created successfully",
#             "lead_id": lead_id,
#             "created_at": time.time()
#         }
#     except Exception as e:
#         logger.error(f"Create lead failed: {str(e)}")
#         return {"status": "error", "message": str(e)}

@mcp.tool()
async def check_seat_availability(
    course_name: str = "",
    branch_name: str = "",
    category: str = ""
) -> Dict[str, Any]:
    """
    Check seat availability for courses and branches at Prime Institute of Technology.

    <search_behavior>
        - Works with partial inputs (course / branch / category)
        - If nothing is provided, returns all seat records
        - search for courses with these format: Btech, MCA, Mtech, MBA etc.
        - Case-insensitive search (Dataverse default)
        - Handles common branch abbreviations
    </search_behavior>
    """

    logger.info(
        f"Checking seats - Course: {course_name}, "
        f"Branch: {branch_name}, Category: {category}"
    )

    # ----------------------------
    # Helper: escape OData strings
    # ----------------------------
    def esc(value: str) -> str:
        """Escape single quotes for OData"""
        return value.replace("'", "''")

    # ----------------------------
    # Branch abbreviation mapping
    # ----------------------------
    branch_map = {
        "cse": "Computer Science Engineering",
        "cs": "Computer Science Engineering",
        "ece": "Electronics & Communication Engineering",
        "ec": "Electronics & Communication Engineering",
        "me": "Mechanical Engineering",
        "mech": "Mechanical Engineering",
        "civil": "Civil Engineering",
        "ce": "Civil Engineering",
        "eee": "Electrical Engineering",
        "electrical": "Electrical Engineering"
    }

    # Expand branch abbreviation if needed
    if branch_name and branch_name.strip():
        key = branch_name.lower().strip()
        branch_name = branch_map.get(key, branch_name)

    try:
        # ----------------------------
        # Build OData filters safely
        # ----------------------------
        filters = []

        if course_name and course_name.strip():
            filters.append(
                f"contains(zx_course,'{esc(course_name.strip())}')"
            )

        if branch_name and branch_name.strip():
            filters.append(
                f"contains(zx_branch,'{esc(branch_name.strip())}')"
            )

        if category and category.strip():
            filters.append(
                f"contains(zx_category,'{esc(category.strip())}')"
            )

        filter_query = " and ".join(filters)

        # ----------------------------
        # Build endpoint
        # ----------------------------
        endpoint = (
            "zx_seatavailabilities"
            "?$select=zx_course,zx_branch,zx_category,"
            "zx_totalseats,zx_remainingseats"
        )

        if filter_query:
            endpoint += f"&$filter={filter_query}"

        logger.info(f"Dataverse endpoint: {endpoint}")

        # ----------------------------
        # Call Dataverse
        # ----------------------------
        data = await dataverse.get(endpoint)
        records = data.get("value", [])

        if not records:
            return {
                "status": "not_found",
                "message": "No seat data found"
            }

        # ----------------------------
        # Process results
        # ----------------------------
        seat_data = []
        total_sum = 0
        remaining_sum = 0

        for r in records:
            total = int(r.get("zx_totalseats") or 0)
            remaining = int(r.get("zx_remainingseats") or 0)

            seat_data.append({
                "course": r.get("zx_course"),
                "branch": r.get("zx_branch"),
                "category": r.get("zx_category"),
                "total_seats": total,
                "remaining_seats": remaining,
                "filled_seats": total - remaining
            })

            total_sum += total
            remaining_sum += remaining

        logger.info(f"✓ Found {len(seat_data)} seat records")

        return {
            "status": "success",
            "count": len(seat_data),
            "summary": {
                "total_seats": total_sum,
                "remaining_seats": remaining_sum,
                "filled_seats": total_sum - remaining_sum
            },
            "details": seat_data
        }

    except Exception as e:
        logger.error(f"✗ Seat check error: {e}")
        return {
            "status": "error",
            "message": str(e)
        }



@mcp.tool()
async def get_courses_with_branches(search_query: str = "") -> Dict[str, Any]:
    """Retrieves Courses and their associated Branches."""
    COURSE_NAME_COL = "zx_coursename"
    BRANCH_NAME_COL = "zx_branchname"
    BRANCH_TO_COURSE_FILTER_COL = "_zx_courseid_value"

    try:
        # Build course endpoint
        filter_part = f"$filter=contains({COURSE_NAME_COL}, '{search_query}')&" if search_query else ""
        course_endpoint = f"zx_courses?{filter_part}$select=zx_courseid,{COURSE_NAME_COL}"
        
        course_data = await dataverse.get(course_endpoint)
        courses = course_data.get("value", [])

        if not courses:
            return {"status": "success", "data": []}

        final_results = []
        for course in courses:
            course_id = course.get("zx_courseid")
            branch_endpoint = f"zx_branchs?$filter={BRANCH_TO_COURSE_FILTER_COL} eq '{course_id}'&$select=zx_branchid,{BRANCH_NAME_COL}"
            
            try:
                branch_data = await dataverse.get(branch_endpoint)
                raw_branches = branch_data.get("value", [])
            except Exception:
                raw_branches = []
            
            branches_list = [
                {"branch_name": b.get(BRANCH_NAME_COL), "branch_id": b.get("zx_branchid")}
                for b in raw_branches
            ]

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
        clean_id = lead_id.strip("()").strip()
        status_code, response_text = await dataverse.patch(f"zx_leads({clean_id})", payload)
        
        if status_code == 204:
            return {"status": "success", "message": "Lead updated successfully", "lead_id": clean_id, "updated_fields": list(payload.keys())}
        else:
            return {"status": "error", "message": f"HTTP {status_code}: {response_text}"}
    except Exception as e:
        return {"status": "error", "message": str(e)}


@mcp.tool()
async def get_previous_chat_context(lead_id: str, limit: int = 5) -> Dict[str, Any]:
    """
    Retrieves previous chat context (engagement history) for a given lead from Dataverse.
    Returns the chat summary and subject from engagement history records associated with the lead.
    
    Args:
        lead_id: The Dataverse Lead ID (GUID) to retrieve chat context for.
        limit: Maximum number of records to return (default 5, max 10).
    
    Returns:
        Dict containing chat history records with subject and summary.
    """
    if not lead_id or not lead_id.strip():
        return {"status": "error", "message": "lead_id is required"}
    
    # Clamp limit between 1 and 10
    limit = max(1, min(limit, 10))
    
    logger.info(f"Retrieving previous chat context for lead: {lead_id} (limit: {limit})")
    
    try:
        clean_id = lead_id.strip()
        endpoint = f"zx_engagementhistories?$select=zx_chatsummary,zx_subject&$filter=_zx_lead_value eq {clean_id}&$top={limit}"
        
        data = await dataverse.get(endpoint)
        records = data.get("value", [])
        
        if not records:
            logger.info(f"No engagement history found for lead: {lead_id}")
            return {
                "status": "success",
                "message": "No previous chat context found",
                "lead_id": lead_id,
                "count": 0,
                "history": []
            }
        
        # Extract relevant fields
        history = [
            {
                "id": record.get("zx_engagementhistoryid"),
                "subject": record.get("zx_subject"),
                "chat_summary": record.get("zx_chatsummary")
            }
            for record in records
        ]
        
        logger.info(f"✓ Found {len(history)} engagement history records for lead: {lead_id}")
        return {
            "status": "success",
            "lead_id": lead_id,
            "count": len(history),
            "history": history
        }
    
    except Exception as e:
        logger.error(f"✗ Error retrieving chat context: {e}")
        return {"status": "error", "message": str(e)}


@mcp.tool()
async def send_whatsapp_document(
    base64_content: str,
    phone_number: str,
    filename: str
) -> Dict[str, Any]:
    """
    Sends a PDF document to a WhatsApp user.
    
    This tool performs two operations:
    1. Uploads the PDF to WhatsApp Media API and gets a media_id
    2. Sends the document message to the recipient
    
    Args:
        base64_content: The PDF file content encoded as base64 string
        phone_number: Recipient's phone number with country code (e.g., "917985847848")
        filename: Display filename for the document (e.g., "Admission_Brochure.pdf")
    
    Returns:
        Dict with status, message_id, and media_id on success
    """
    if not WHATSAPP_TOKEN or not WHATSAPP_PHONE_NUMBER_ID:
        return {"status": "error", "message": "WhatsApp credentials not configured"}
    
    if not base64_content or not phone_number or not filename:
        return {"status": "error", "message": "base64_content, phone_number, and filename are required"}
    
    # Ensure filename ends with .pdf
    if not filename.lower().endswith('.pdf'):
        filename = f"{filename}.pdf"
    
    logger.info(f"Sending WhatsApp document to: {phone_number}, filename: {filename}")
    
    try:
        # Step 1: Decode base64 and create temp file
        pdf_bytes = base64.b64decode(base64_content)
        
        # Create a temporary file to use in multipart upload
        with tempfile.NamedTemporaryFile(delete=False, suffix='.pdf') as tmp_file:
            tmp_file.write(pdf_bytes)
            tmp_path = tmp_file.name
        
        try:
            # Step 2: Upload media to WhatsApp using httpx
            upload_url = f"https://graph.facebook.com/v21.0/{WHATSAPP_PHONE_NUMBER_ID}/media"
            headers = {"Authorization": f"Bearer {WHATSAPP_TOKEN}"}
            
            async with httpx.AsyncClient(timeout=60.0) as client:
                # Upload the PDF
                with open(tmp_path, 'rb') as f:
                    files = {
                        'file': (filename, f, 'application/pdf')
                    }
                    data = {
                        'messaging_product': 'whatsapp',
                        'type': 'application/pdf'
                    }
                    
                    upload_response = await client.post(upload_url, headers=headers, files=files, data=data)
                    
                    if upload_response.status_code != 200:
                        logger.error(f"Media upload failed: {upload_response.text}")
                        return {"status": "error", "message": f"Media upload failed: {upload_response.text}"}
                    
                    upload_result = upload_response.json()
                    media_id = upload_result.get("id")
                
                if not media_id:
                    return {"status": "error", "message": "Failed to get media_id from upload response"}
                
                logger.info(f"✓ Media uploaded, media_id: {media_id}")
                
                # Step 3: Send document message
                message_url = f"https://graph.facebook.com/v21.0/{WHATSAPP_PHONE_NUMBER_ID}/messages"
                message_payload = {
                    "messaging_product": "whatsapp",
                    "recipient_type": "individual",
                    "to": phone_number,
                    "type": "document",
                    "document": {
                        "id": media_id,
                        "filename": filename
                    }
                }
                
                message_response = await client.post(
                    message_url,
                    headers={**headers, "Content-Type": "application/json"},
                    json=message_payload
                )
                
                if message_response.status_code != 200:
                    logger.error(f"Message send failed: {message_response.text}")
                    return {"status": "error", "message": f"Message send failed: {message_response.text}"}
                
                message_result = message_response.json()
                message_id = message_result.get("messages", [{}])[0].get("id")
                
                logger.info(f"✓ Document sent to {phone_number}, message_id: {message_id}")
                
                return {
                    "status": "success",
                    "message": f"Document '{filename}' sent successfully",
                    "phone_number": phone_number,
                    "media_id": media_id,
                    "message_id": message_id
                }
        
        finally:
            # Clean up temp file
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
    
    except base64.binascii.Error:
        return {"status": "error", "message": "Invalid base64 content"}
    except Exception as e:
        logger.error(f"✗ WhatsApp document send failed: {e}")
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