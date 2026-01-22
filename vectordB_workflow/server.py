import os, uuid, base64, asyncio, logging
from contextlib import asynccontextmanager
from typing import Optional, Literal, List
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

import uvicorn, asyncpg
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field
from dotenv import load_dotenv
from langchain_openai import AzureOpenAIEmbeddings
from langchain_text_splitters import RecursiveCharacterTextSplitter
from langchain_community.document_loaders import (
    PyPDFLoader, Docx2txtLoader, UnstructuredPowerPointLoader, 
    UnstructuredImageLoader, WebBaseLoader,
)
from langchain_core.documents import Document
from langchain_core.embeddings import Embeddings

load_dotenv()

# Logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
logger = logging.getLogger("UniversalDocAPI")
os.environ["USER_AGENT"] = "Universal Document API 2.0"


# ==============================================================================
# CONFIGURATION
# ==============================================================================
class Config:
    """Application configuration from environment variables."""
    AZURE_OPENAI_API_KEY = os.getenv("AZURE_OPENAI_API_KEY")
    AZURE_OPENAI_API_INSTANCE_NAME = os.getenv("AZURE_OPENAI_API_INSTANCE_NAME")
    AZURE_OPENAI_EMBEDDING_DEPLOYMENT = os.getenv("AZURE_OPENAI_EMBEDDING_DEPLOYMENT")
    AZURE_OPENAI_API_VERSION = os.getenv("AZURE_OPENAI_API_VERSION")
    AZURE_OPENAI_EMBEDDING_MODEL = os.getenv("AZURE_OPENAI_EMBEDDING_MODEL")
    POSTGRES_USER = os.getenv("POSTGRES_USER")
    POSTGRES_PASSWORD = os.getenv("POSTGRES_PASSWORD")
    POSTGRES_HOST = os.getenv("POSTGRES_HOST")
    POSTGRES_PORT = os.getenv("POSTGRES_PORT")
    POSTGRES_DATABASE = os.getenv("POSTGRES_DATABASE")
    CHUNK_SIZE = int(os.getenv("CHUNK_SIZE"))
    CHUNK_OVERLAP = int(os.getenv("CHUNK_OVERLAP"))
    MAX_FILE_SIZE_MB = int(os.getenv("MAX_FILE_SIZE_MB"))
    EMBEDDING_BATCH_SIZE = int(os.getenv("EMBEDDING_BATCH_SIZE"))
    TEMP_DIR = os.getenv("TEMP_DIR")

config = Config()
Path(config.TEMP_DIR).mkdir(parents=True, exist_ok=True)


# ==============================================================================
# PYDANTIC MODELS
# ==============================================================================
class InsertDocumentRequest(BaseModel):
    document_name: Optional[str] = Field(None, min_length=1, max_length=255)
    document_url: Optional[str] = Field(None, max_length=2000)
    source_type: Literal["base64", "website"]
    source: Literal["Product-AI", "Zox-edu-ai"] = Field("Product-AI", description="Source system for the document")
    document_content: Optional[str] = None
    document_type: Optional[Literal["pdf", "docx", "pptx"]] = None
    chunk_size: Optional[int] = Field(None, ge=100, le=5000)
    chunk_overlap: Optional[int] = Field(None, ge=0, le=1000)


class RetrievalRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=500)
    limit: int = Field(5, ge=1, le=100)
    source: Literal["Product-AI", "Zox-edu-ai"] = Field("Product-AI", description="Source system to filter documents")
    document_type: Optional[str] = None
    job_id: Optional[str] = None


# ==============================================================================
# DATABASE CLIENT
# ==============================================================================
class PostgresClient:
    """PostgreSQL connection pool with lazy initialization."""
    
    def __init__(self):
        self._pool: Optional[asyncpg.Pool] = None
        self._lock = asyncio.Lock()

    async def _get_pool(self) -> asyncpg.Pool:
        if self._pool:
            return self._pool
        async with self._lock:
            if self._pool is None:
                logger.info("Initializing PostgreSQL connection pool...")
                self._pool = await asyncpg.create_pool(
                    user=config.POSTGRES_USER, password=config.POSTGRES_PASSWORD,
                    host=config.POSTGRES_HOST, port=config.POSTGRES_PORT,
                    database=config.POSTGRES_DATABASE, min_size=1, max_size=10,
                    command_timeout=60, server_settings={
                        "application_name": "VectorDBWorkflow",
                        "tcp_keepalives_idle": "60", "tcp_keepalives_interval": "30",
                        "tcp_keepalives_count": "3",
                    }
                )
                logger.info("✓ PostgreSQL pool initialized")
            return self._pool

    async def _execute(self, method: str, query: str, *args):
        pool = await self._get_pool()
        async with pool.acquire() as conn:
            return await getattr(conn, method)(query, *args)

    async def executemany(self, query: str, args): return await self._execute("executemany", query, args)
    async def fetch(self, query: str, *args): return await self._execute("fetch", query, *args)
    async def fetchrow(self, query: str, *args): return await self._execute("fetchrow", query, *args)
    async def fetchval(self, query: str, *args): return await self._execute("fetchval", query, *args)

    async def close(self):
        if self._pool:
            await self._pool.close()
            self._pool = None
            logger.info("✓ PostgreSQL pool closed")

db_pool = PostgresClient()


# ==============================================================================
# EMBEDDINGS & DOCUMENT LOADERS
# ==============================================================================
embeddings_model = AzureOpenAIEmbeddings(
    api_key=config.AZURE_OPENAI_API_KEY,
    azure_endpoint=config.AZURE_OPENAI_API_INSTANCE_NAME,
    azure_deployment=config.AZURE_OPENAI_EMBEDDING_DEPLOYMENT,
    api_version=config.AZURE_OPENAI_API_VERSION,
    model=config.AZURE_OPENAI_EMBEDDING_MODEL,
)

# Document type -> (LoaderClass, file_extension)
DOCUMENT_LOADERS = {
    "pdf": (PyPDFLoader, ".pdf"), "docx": (Docx2txtLoader, ".docx"),
    "pptx": (UnstructuredPowerPointLoader, ".pptx"), "png": (UnstructuredImageLoader, ".png"),
    "jpg": (UnstructuredImageLoader, ".jpg"), "jpeg": (UnstructuredImageLoader, ".jpeg"),
}


# ==============================================================================
# TEXT EXTRACTION
# ==============================================================================
def extract_text_with_loaders(base64_content: str, document_type: str) -> str:
    """Extract text from base64-encoded document."""
    try:
        content_bytes = base64.b64decode(base64_content, validate=True)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Invalid base64: {e}")

    max_bytes = config.MAX_FILE_SIZE_MB * 1024 * 1024
    if len(content_bytes) > max_bytes:
        raise HTTPException(status_code=413, detail=f"File exceeds {config.MAX_FILE_SIZE_MB}MB limit")

    doc_type = document_type.lower()
    if doc_type not in DOCUMENT_LOADERS:
        raise HTTPException(status_code=400, detail=f"Unsupported type: {document_type}")

    loader_class, ext = DOCUMENT_LOADERS[doc_type]

    try:
        with TemporaryDirectory(dir=config.TEMP_DIR) as temp_dir:
            temp_path = os.path.join(temp_dir, f"input{ext}")
            Path(temp_path).write_bytes(content_bytes)
            
            docs = loader_class(temp_path).load()
            if not docs:
                raise ValueError(f"No content extracted from {doc_type.upper()}")

            text = "\n".join(doc.page_content for doc in docs).strip()
            if not text:
                raise ValueError(f"Empty content from {doc_type.upper()}")

            logger.info(f"Extracted {len(docs)} pages/sections from {doc_type.upper()}")
            return text
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Extraction error ({document_type}): {e}")
        raise HTTPException(status_code=400, detail=f"Extraction failed: {e}")


async def extract_website_data(url: str) -> str:
    """Extract website content."""
    try:
        docs = await asyncio.to_thread(WebBaseLoader(url).load)
        if not docs:
            raise ValueError("No content loaded from website")

        text = "\n".join(doc.page_content for doc in docs).strip()
        if not text:
            raise ValueError("No text extracted from website")

        logger.info(f"Extracted {len(docs)} page(s) from {url}")
        return text
    except asyncio.TimeoutError:
        raise HTTPException(status_code=408, detail="Scraping timeout")
    except Exception as e:
        logger.error(f"Scraping error ({url}): {e}")
        raise HTTPException(status_code=400, detail=f"Scraping failed: {e}")


# ==============================================================================
# EMBEDDING & DOCUMENT HELPERS
# ==============================================================================
async def embed_documents_batch(embeddings: Embeddings, texts: List[str]) -> List[List[float]]:
    """Embed documents in batches."""
    batch_size = config.EMBEDDING_BATCH_SIZE
    result, total = [], len(texts)
    logger.info(f"Generating embeddings for {total} chunks...")

    for i in range(0, total, batch_size):
        batch_num = (i // batch_size) + 1
        batch = texts[i:i + batch_size]
        try:
            result.extend(await asyncio.to_thread(embeddings.embed_documents, batch))
            logger.info(f"  ✓ Batch {batch_num}/{(total + batch_size - 1) // batch_size}")
        except Exception as e:
            logger.error(f"  ✗ Batch {batch_num} failed: {e}")
            raise HTTPException(status_code=502, detail=f"Embedding error: {e}")
    return result


def create_documents_with_metadata(
    chunks: List[str], doc_name: Optional[str], doc_type: str, doc_url: Optional[str] = None
) -> List[Document]:
    """Create Document objects with metadata."""
    return [
        Document(page_content=chunk, metadata={
            "source": doc_name, "document_type": doc_type, "chunk_id": idx,
            "created_at": datetime.utcnow().isoformat(),
            **({"document_url": doc_url} if doc_url else {})
        })
        for idx, chunk in enumerate(chunks)
    ]


# ==============================================================================
# FASTAPI APPLICATION
# ==============================================================================
@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Universal Document API starting...")
    yield
    await db_pool.close()
    logger.info("Shutdown complete.")

app = FastAPI(
    title="Universal Document API", version="2.0.0",
    description="Modern LangChain implementation with format-specific loaders",
    lifespan=lifespan,
)


# ==============================================================================
# API ROUTES
# ==============================================================================
@app.get("/health", tags=["Health"])
async def health_check():
    """Health check with database connectivity."""
    try:
        result = await db_pool.fetchrow("SELECT NOW() as now")
        return {"status": "healthy", "database": "connected", "timestamp": str(result["now"])}
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Database error: {e}")


@app.post("/insert", tags=["Documents"])
async def insert_document(request: InsertDocumentRequest):
    """Insert document into vector database."""
    job_id = uuid.uuid4()
    doc_name = request.document_name or "Unknown"

    try:
        logger.info(f"Processing job {job_id}: {doc_name} ({request.source_type})")

        # Text Extraction
        if request.source_type == "base64":
            if not request.document_name or not request.document_type:
                raise HTTPException(status_code=400, detail="Missing name or type for base64")
            doc_type = request.document_type.lower()
            text = extract_text_with_loaders(request.document_content, doc_type)
        elif request.source_type == "website":
            if not request.document_content or not request.document_content.startswith(("http://", "https://")):
                raise HTTPException(status_code=400, detail="Invalid URL")
            text = await extract_website_data(request.document_content)
            doc_type, request.document_url = "website", request.document_content
        else:
            raise HTTPException(status_code=400, detail="Invalid source_type")

        # Chunking
        splitter = RecursiveCharacterTextSplitter(
            chunk_size=request.chunk_size or config.CHUNK_SIZE,
            chunk_overlap=request.chunk_overlap or config.CHUNK_OVERLAP,
            add_start_index=True,
        )
        chunks = splitter.split_text(text)
        if not chunks:
            raise HTTPException(status_code=400, detail="No valid chunks created")

        logger.info(f"Created {len(chunks)} chunks")

        # Embedding & Insert
        embeddings_list = await embed_documents_batch(embeddings_model, chunks)
        docs = create_documents_with_metadata(chunks, request.document_name, doc_type, request.document_url)

        await db_pool.executemany(
            """INSERT INTO education_vector_documents 
               (id, document_name, document_url, embedding, content, job_id, document_type, chunk_index, source)
               VALUES ($1, $2, $3, $4::vector, $5, $6, $7::document_type_enum, $8, $9::source_enum)""",
            [(uuid.uuid4(), d.metadata["source"], request.document_url, str(e), d.page_content,
              str(job_id), doc_type, d.metadata["chunk_id"], request.source) for d, e in zip(docs, embeddings_list)]
        )

        logger.info(f"✅ Job {job_id}: Inserted {len(chunks)} chunks for '{doc_name}'")
        return {"success": True, "job_id": str(job_id), "total_chunks": len(chunks), "document_type": doc_type}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"❌ Job {job_id} failed: {e}")
        raise HTTPException(status_code=500, detail=f"Insert failed: {e}")


@app.post("/retrieve", tags=["Documents"])
async def retrieve_documents(request: RetrievalRequest):
    """Retrieve document chunks using vector similarity search."""
    try:
        query_emb = await asyncio.to_thread(embeddings_model.embed_query, request.query)
        query_str = "[" + ",".join(map(str, query_emb)) + "]"

        # Build query with source filter (always applied) and optional filters
        filters, params, idx = ["source = $3::source_enum"], [query_str, request.limit, request.source], 4
        if request.document_type:
            filters.append(f"document_type = ${idx}::document_type_enum")
            params.append(request.document_type)
            idx += 1
        if request.job_id:
            filters.append(f"job_id = ${idx}::uuid")
            params.append(request.job_id)

        where = f"WHERE {' AND '.join(filters)}"
        sql = f"""SELECT id, document_name, document_url, document_type::text, content, job_id, chunk_index, source,
                  1 - (embedding <=> $1::vector)::float as similarity_score
                  FROM education_vector_documents {where} ORDER BY embedding <=> $1::vector LIMIT $2"""

        results = await db_pool.fetch(sql, *params)
        docs = [{**dict(r), "id": str(r["id"]), "job_id": str(r["job_id"])} for r in results]

        logger.info(f"Retrieve: '{request.query[:30]}...' (source: {request.source}) -> {len(docs)} matches")
        return {"success": True, "count": len(docs), "query": request.query, "source": request.source, "documents": docs}

    except Exception as e:
        logger.error(f"Retrieval error: {e}")
        raise HTTPException(status_code=500, detail=f"Retrieval failed: {e}")


if __name__ == "__main__":
    uvicorn.run("server:app", host="0.0.0.0", port=8002, reload=True, log_level="info")
