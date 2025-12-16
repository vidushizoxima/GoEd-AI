import os
import uuid
import base64

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import Optional, Literal
from datetime import datetime
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field
from dotenv import load_dotenv

from langchain_openai import AzureOpenAIEmbeddings
from langchain_text_splitters import RecursiveCharacterTextSplitter
from langchain_community.document_loaders import (
    PyPDFLoader,
    Docx2txtLoader,
    UnstructuredPowerPointLoader,
    UnstructuredImageLoader,
    WebBaseLoader,
)
from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings

# Database imports
import asyncpg

# Load environment variables
load_dotenv()

# Import TemporaryDirectory from tempfile
from tempfile import TemporaryDirectory

# ==================== LOGGING SETUP ====================
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logger = logging.getLogger("UniversalDocAPI")

# Set USER_AGENT for web scraping
os.environ["USER_AGENT"] = "Universal Document API 2.0"


# ==================== CONFIGURATION ====================
class Config:
    # Azure OpenAI
    AZURE_OPENAI_API_KEY = os.getenv("AZURE_OPENAI_API_KEY")
    AZURE_OPENAI_API_INSTANCE_NAME = os.getenv("AZURE_OPENAI_API_INSTANCE_NAME")
    AZURE_OPENAI_EMBEDDING_DEPLOYMENT = os.getenv("AZURE_OPENAI_EMBEDDING_DEPLOYMENT")
    AZURE_OPENAI_API_VERSION = os.getenv("AZURE_OPENAI_API_VERSION", "2024-12-01")
    AZURE_OPENAI_EMBEDDING_MODEL = os.getenv("AZURE_OPENAI_EMBEDDING_MODEL")

    # PostgreSQL
    POSTGRES_USER = os.getenv("POSTGRES_USER")
    POSTGRES_PASSWORD = os.getenv("POSTGRES_PASSWORD")
    POSTGRES_HOST = os.getenv("POSTGRES_HOST")
    POSTGRES_PORT = os.getenv("POSTGRES_PORT")
    POSTGRES_DATABASE = os.getenv("POSTGRES_DATABASE")

    # Chunking
    CHUNK_SIZE = int(os.getenv("CHUNK_SIZE", "1000"))
    CHUNK_OVERLAP = int(os.getenv("CHUNK_OVERLAP", "200"))

    # API
    MAX_FILE_SIZE_MB = int(os.getenv("MAX_FILE_SIZE_MB", "50"))
    TEMP_DIR = os.getenv("TEMP_DIR", "./temp")
    EMBEDDING_BATCH_SIZE = int(os.getenv("EMBEDDING_BATCH_SIZE", "20"))

    @property
    def DATABASE_URL(self):
        return f"postgresql://{self.POSTGRES_USER}:{self.POSTGRES_PASSWORD}@{self.POSTGRES_HOST}:{self.POSTGRES_PORT}/{self.POSTGRES_DATABASE}"


config = Config()

# Ensure temp directory exists
Path(config.TEMP_DIR).mkdir(parents=True, exist_ok=True)


# ==================== PYDANTIC MODELS ====================
class InsertDocumentRequest(BaseModel):
    document_name: Optional[str] = Field(None, min_length=1, max_length=255)
    document_url: Optional[str] = Field(None, max_length=2000)
    source_type: Literal["base64", "website"]
    document_content: Optional[str] = None
    document_type: Optional[Literal["pdf", "docx", "pptx", "png", "jpg", "jpeg"]] = None
    chunk_size: Optional[int] = Field(None, ge=100, le=5000)
    chunk_overlap: Optional[int] = Field(None, ge=0, le=1000)


class RetrievalRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=500)
    limit: int = Field(5, ge=1, le=100)
    document_type: Optional[str] = None
    job_id: Optional[str] = None


# ==================== DATABASE POOL ====================
class DatabasePool:
    def __init__(self):
        self.pool: Optional[asyncpg.Pool] = None

    async def connect(self):
        try:
            # We assume the table 'education_vector_documents' already exists
            self.pool = await asyncpg.create_pool(
                user=config.POSTGRES_USER,
                password=config.POSTGRES_PASSWORD,
                host=config.POSTGRES_HOST,
                port=config.POSTGRES_PORT,
                database=config.POSTGRES_DATABASE,
                min_size=5,
                max_size=20,
                command_timeout=60,
                ssl="require",
            )
            logger.info("Database connection established.")
        except Exception as e:
            logger.error(f"Database connection failed: {str(e)}")
            raise

    async def disconnect(self):
        if self.pool:
            await self.pool.close()
            logger.info("Database connection closed.")

    async def executemany(self, query: str, args):
        async with self.pool.acquire() as conn:
            return await conn.executemany(query, args)

    async def fetch(self, query: str, *args):
        async with self.pool.acquire() as conn:
            return await conn.fetch(query, *args)

    async def fetchrow(self, query: str, *args):
        async with self.pool.acquire() as conn:
            return await conn.fetchrow(query, *args)

    async def fetchval(self, query: str, *args):
        async with self.pool.acquire() as conn:
            return await conn.fetchval(query, *args)


db_pool = DatabasePool()

# ==================== EMBEDDINGS MODEL ====================
embeddings_model = AzureOpenAIEmbeddings(
    api_key=config.AZURE_OPENAI_API_KEY,
    azure_endpoint=config.AZURE_OPENAI_API_INSTANCE_NAME,
    azure_deployment=config.AZURE_OPENAI_EMBEDDING_DEPLOYMENT,
    api_version=config.AZURE_OPENAI_API_VERSION,
    model=config.AZURE_OPENAI_EMBEDDING_MODEL,
)


# ==================== DOCUMENT LOADER FACTORY ====================
class DocumentLoaderFactory:
    """Factory for creating appropriate document loaders based on file type."""

    @staticmethod
    def get_loader(file_path: str, document_type: str):
        """Get appropriate loader for document type."""
        doc_type = document_type.lower()

        if doc_type == "pdf":
            return PyPDFLoader(file_path)
        elif doc_type == "docx":
            return Docx2txtLoader(file_path)
        elif doc_type == "pptx":
            return UnstructuredPowerPointLoader(file_path)
        elif doc_type in ["png", "jpg", "jpeg"]:
            return UnstructuredImageLoader(file_path)
        else:
            raise ValueError(f"Unsupported document type: {document_type}")


# ==================== EXTRACTION FUNCTIONS ====================
def decode_base64(encoded_string: str) -> bytes:
    """Decode base64 string with validation."""
    try:
        return base64.b64decode(encoded_string, validate=True)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid base64: {str(e)}")


def validate_file_size(content_bytes: bytes) -> None:
    """Validate file size against configured limit."""
    max_bytes = config.MAX_FILE_SIZE_MB * 1024 * 1024
    if len(content_bytes) > max_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"File size {len(content_bytes) / (1024 * 1024):.1f}MB exceeds {config.MAX_FILE_SIZE_MB}MB limit",
        )



def extract_text_with_loaders(base64_content: str, document_type: str) -> str:
    """Extract text using format-specific loaders (modern approach)."""
    try:
        content_bytes = decode_base64(base64_content)
        validate_file_size(content_bytes)

        extension_map = {
            "pdf": ".pdf",
            "docx": ".docx",
            "pptx": ".pptx",
            "png": ".png",
            "jpg": ".jpg",
            "jpeg": ".jpeg",
        }

        file_ext = extension_map.get(document_type.lower())
        if not file_ext:
            raise ValueError(f"Unsupported type: {document_type}")

        # ✅ Isolated temp directory per request
        with TemporaryDirectory(dir=config.TEMP_DIR) as temp_dir:
            temp_file_path = os.path.join(temp_dir, f"input{file_ext}")

            with open(temp_file_path, "wb") as f:
                f.write(content_bytes)

            # Use format-specific loader
            loader = DocumentLoaderFactory.get_loader(
                temp_file_path, document_type
            )
            docs = loader.load()

            if not docs:
                raise ValueError(f"No content extracted from {document_type.upper()}")

            text = "\n".join(doc.page_content for doc in docs)

            if not text.strip():
                raise ValueError(f"Empty content from {document_type.upper()}")

            logger.info(
                f"Extracted {len(docs)} pages/sections from {document_type.upper()}"
            )

            return text.strip()

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Extraction error ({document_type}): {str(e)}")
        raise HTTPException(status_code=400, detail=f"Extraction failed: {str(e)}")


async def extract_website_data(url: str) -> str:
    """Extract website content using modern WebBaseLoader."""
    try:
        # Use WebBaseLoader which handles HTML parsing internally
        loader = WebBaseLoader(url)

        # Run in thread pool to avoid blocking async event loop
        docs = await asyncio.to_thread(loader.load)

        if not docs:
            raise ValueError("No content loaded from website")

        text = "\n".join([doc.page_content for doc in docs])

        if not text.strip():
            raise ValueError("No text extracted from website")

        logger.info(f"Extracted {len(docs)} page(s) from {url}")
        return text.strip()

    except asyncio.TimeoutError:
        raise HTTPException(status_code=408, detail="Scraping timeout (30s)")
    except Exception as e:
        logger.error(f"Scraping error ({url}): {str(e)}")
        raise HTTPException(status_code=400, detail=f"Scraping failed: {str(e)}")


# ==================== EMBEDDING FUNCTIONS ====================
async def embed_documents_batch(
    embeddings: Embeddings, texts: list[str], batch_size: int = None
) -> list[list[float]]:
    """
    Embed documents with batching to avoid API timeouts.
    """
    batch_size = batch_size or config.EMBEDDING_BATCH_SIZE
    embeddings_list = []
    total_chunks = len(texts)

    logger.info(
        f"Generating embeddings for {total_chunks} chunks (batch size: {batch_size})..."
    )

    for i in range(0, total_chunks, batch_size):
        # FIX: Calculate batch variables BEFORE the try block
        batch_num = (i // batch_size) + 1
        batch = texts[i : i + batch_size]
        
        try:
            # Run embedding in thread pool to keep API responsive
            batch_embeddings = await asyncio.to_thread(
                embeddings.embed_documents, batch
            )
            embeddings_list.extend(batch_embeddings)

            total_batches = (total_chunks + batch_size - 1) // batch_size
            logger.info(
                f"  ✓ Embedded batch {batch_num}/{total_batches} ({len(batch)} chunks)"
            )

        except Exception as e:
            logger.error(f"  ✗ Error embedding batch starting at index {i}: {str(e)}")
            # Now batch_num is available here even if the API call fails
            raise HTTPException(
                status_code=502,
                detail=f"Azure OpenAI embedding error on batch {batch_num}: {str(e)}",
            )

    return embeddings_list

async def embed_query_async(embeddings: Embeddings, query: str) -> list[float]:
    """Embed a query string asynchronously."""
    return await asyncio.to_thread(embeddings.embed_query, query)


# ==================== DOCUMENT CREATION ====================
def create_documents_with_metadata(
    chunks: list[str],
    document_name: str,
    document_type: str,
    document_url: Optional[str] = None,
) -> list[Document]:
    """
    Create LangChain Document objects with metadata.

    Args:
        chunks: List of text chunks
        document_name: Name of the document
        document_type: Type of document (pdf, docx, etc.)
        document_url: Optional URL if it's a website

    Returns:
        List of Document objects with metadata
    """
    documents = []
    for idx, chunk in enumerate(chunks):
        metadata = {
            "source": document_name,
            "document_type": document_type,
            "chunk_id": idx,
            "created_at": datetime.utcnow().isoformat(),
        }

        if document_url:
            metadata["document_url"] = document_url

        doc = Document(page_content=chunk, metadata=metadata)
        documents.append(doc)

    return documents


# ==================== FASTAPI APP ====================
@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Universal Document API starting...")
    await db_pool.connect()
    yield
    await db_pool.disconnect()
    logger.info("Shutdown complete.")


app = FastAPI(
    title="Universal Document API",
    version="2.0.0",
    description="Modern LangChain implementation with format-specific loaders",
    lifespan=lifespan,
)


# ==================== ROUTES ====================
@app.get("/health", tags=["Health"])
async def health_check():
    """Health check endpoint with database connectivity."""
    try:
        result = await db_pool.fetchrow("SELECT NOW() as now, version() as version")
        return {
            "status": "healthy",
            "database": "connected",
            "timestamp": str(result["now"]),
            "api_version": "2.0.0",
        }
    except Exception as e:
        logger.error(f"Health check failed: {str(e)}")
        raise HTTPException(status_code=503, detail=f"Database error: {str(e)}")


@app.post("/insert", tags=["Documents"])
async def insert_document(request: InsertDocumentRequest):
    """
    Insert document into vector database.

    Supports base64-encoded files (PDF, DOCX, PPTX, images) and website URLs.
    Automatically chunks, embeds, and stores with metadata.
    """
    job_id = None
    try:
        job_id = uuid.uuid4()
        # Initial logging name (will be "Unknown" if not provided)
        doc_name = request.document_name or "Unknown" 
        logger.info(
            f"Processing insert job {job_id}: {doc_name} ({request.source_type})"
        )

        # 1. TEXT EXTRACTION - Modern loader approach
        if request.source_type == "base64":
            if not request.document_name or not request.document_type:
                raise HTTPException(
                    status_code=400, detail="Missing name or type for base64"
                )
            doc_type = request.document_type.lower()
            text_content = extract_text_with_loaders(request.document_content, doc_type)

        elif request.source_type == "website":
            url = request.document_content
            if not url.startswith(("http://", "https://")):
                raise HTTPException(status_code=400, detail="Invalid URL")

            text_content = await extract_website_data(url)
            doc_type = "website"
            
            # Set the URL field
            request.document_url = url
            
            # --- CHANGE MADE HERE ---
            # Previous auto-generation logic removed. 
            # request.document_name remains None if not provided by user.
        else:
            raise HTTPException(status_code=400, detail="Invalid source_type")

        # 2. TEXT CHUNKING - Modern RecursiveCharacterTextSplitter
        chunk_size = request.chunk_size or config.CHUNK_SIZE
        chunk_overlap = request.chunk_overlap or config.CHUNK_OVERLAP

        text_splitter = RecursiveCharacterTextSplitter(
            chunk_size=chunk_size,
            chunk_overlap=chunk_overlap,
            add_start_index=True,  # ✅ Preserves chunk position metadata
        )
        chunks = text_splitter.split_text(text_content)

        if not chunks:
            raise HTTPException(
                status_code=400, detail="No valid chunks created from document"
            )

        logger.info(
            f"Created {len(chunks)} chunks (size={chunk_size}, overlap={chunk_overlap})"
        )

        # 3. EMBEDDING - Async batch processing
        embeddings_list = await embed_documents_batch(embeddings_model, chunks)

        # 4. CREATE DOCUMENTS WITH METADATA
        documents = create_documents_with_metadata(
            chunks=chunks,
            document_name=request.document_name, # This will now be None for websites without a name
            document_type=doc_type,
            document_url=getattr(request, "document_url", None),
        )

        # 5. DATABASE INSERT - Modern approach with metadata
        insert_data = []
        for doc, embedding in zip(documents, embeddings_list):
            chunk_id = uuid.uuid4()
            embedding_str = "[" + ",".join(map(str, embedding)) + "]"

            insert_data.append(
                (
                    chunk_id,
                    doc.metadata.get("source"), # Will be None if document_name was None
                    getattr(request, "document_url", None),
                    embedding_str,
                    doc.page_content,
                    str(job_id),
                    doc_type,
                    int(doc.metadata.get("chunk_id", 0)),  # chunk index
                )
            )

        # Bulk insert with proper typing
        await db_pool.executemany(
            """
            INSERT INTO education_vector_documents 
            (id, document_name, document_url, embedding, content, job_id, document_type, chunk_index)
            VALUES ($1, $2, $3, $4::vector, $5, $6, $7::document_type_enum, $8)
            """,
            insert_data,
        )

        logger.info(
            f"✅ Job {job_id} completed: Inserted {len(chunks)} chunks for '{doc_name}' ({doc_type})"
        )

        return {
            "success": True,
            "job_id": str(job_id),
            "total_chunks": len(chunks),
            "document_type": doc_type,
            "message": f"Successfully processed {len(chunks)} chunks from {doc_name}",
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"❌ Insert failed for job {job_id}: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Insert failed: {str(e)}")
        
@app.post("/retrieve", tags=["Documents"])
async def retrieve_documents(request: RetrievalRequest):
    """Retrieve relevant document chunks using vector similarity search."""
    try:
        # Generate query embedding asynchronously
        query_embedding = await embed_query_async(embeddings_model, request.query)
        query_embedding_str = "[" + ",".join(map(str, query_embedding)) + "]"

        # Dynamic query construction with filters
        where_clauses = []
        params = [query_embedding_str, request.limit]
        param_idx = 3

        if request.document_type:
            where_clauses.append(f"document_type = ${param_idx}::document_type_enum")
            params.append(request.document_type)
            param_idx += 1

        if request.job_id:
            where_clauses.append(f"job_id = ${param_idx}::uuid")
            params.append(request.job_id)
            param_idx += 1

        where_sql = "WHERE " + " AND ".join(where_clauses) if where_clauses else ""

        sql = f"""
            SELECT 
                id, 
                document_name, 
                document_url, 
                document_type::text, 
                content, 
                job_id,
                chunk_index,
                1 - (embedding <=> $1::vector)::float as similarity_score
            FROM education_vector_documents
            {where_sql}
            ORDER BY embedding <=> $1::vector
            LIMIT $2
        """

        results = await db_pool.fetch(sql, *params)

        documents = []
        for row in results:
            doc = dict(row)
            doc["id"] = str(doc["id"])
            doc["job_id"] = str(doc["job_id"])
            documents.append(doc)

        logger.info(
            f"Retrieve: '{request.query[:50]}...' -> Found {len(documents)} matches"
        )

        return {
            "success": True,
            "count": len(documents),
            "query": request.query,
            "documents": documents,
        }

    except Exception as e:
        logger.error(f"Retrieval error: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Retrieval failed: {str(e)}")


if __name__ == "__main__":
    uvicorn.run("server:app", host="0.0.0.0", port=8002, reload=True, log_level="info")
