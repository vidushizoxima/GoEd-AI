import os
import asyncio
import logging
from typing import List, Optional, AsyncGenerator, Any
import asyncpg
from contextlib import asynccontextmanager

# Note: load_dotenv() is called in server.py, no need to duplicate here
# Note: langchain_openai is imported lazily in EmbeddingsClient.client for faster startup

logger = logging.getLogger(__name__)

# ============================================================
# EMBEDDINGS CLIENT (Standard Implementation)
# ============================================================
class EmbeddingsClient:
    def __init__(self):
        self._client: Optional[Any] = None

    @property
    def client(self):
        """Lazy load the client on first access (defers heavy langchain import)."""
        if self._client is None:
            # Lazy import: langchain_openai is heavy (~3-5s), defer until first use
            from langchain_openai import AzureOpenAIEmbeddings
            
            self._client = AzureOpenAIEmbeddings(
                api_key=os.getenv("AZURE_OPENAI_API_KEY"),
                azure_endpoint=os.getenv("AZURE_OPENAI_API_INSTANCE_NAME"),
                azure_deployment=os.getenv("AZURE_OPENAI_EMBEDDING_DEPLOYMENT"),
                api_version=os.getenv("AZURE_OPENAI_API_VERSION"),
                model=os.getenv("AZURE_OPENAI_EMBEDDING_MODEL"),
                max_retries=2,
                request_timeout=30,
            )
            logger.info("✓ Embeddings client initialized (langchain loaded)")
        return self._client

    async def embed_query(self, query: str) -> List[float]:
        return await self.client.aembed_query(query)


# ============================================================
# POSTGRES CLIENT (Context Manager Pattern)
# ============================================================
class PostgresClient:
    def __init__(self):
        self._pool: Optional[asyncpg.Pool] = None
        self._lock = asyncio.Lock()

    async def _get_pool(self) -> asyncpg.Pool:
        """Internal safe getter that handles lazy loading."""
        if self._pool:
            return self._pool
        
        async with self._lock:
            if self._pool is None:
                logger.info("Initializing PostgreSQL connection pool...")
                self._pool = await asyncpg.create_pool(
                    user=os.getenv("POSTGRES_USER"),
                    password=os.getenv("POSTGRES_PASSWORD"),
                    host=os.getenv("POSTGRES_HOST"),
                    port=os.getenv("POSTGRES_PORT"),
                    database=os.getenv("POSTGRES_DATABASE"),
                    min_size=1,
                    max_size=10,
                    command_timeout=60,
                    server_settings={
                        "application_name": "MyFastMCPApp",
                        "tcp_keepalives_idle": "60",     # Ping every 60s if idle
                        "tcp_keepalives_interval": "30", # Retry every 30s if failed
                        "tcp_keepalives_count": "3"      # Give up after 3 tries
                    }
                )
            return self._pool

    @asynccontextmanager
    async def acquire(self) -> AsyncGenerator[asyncpg.Connection, None]:
        """
        Yields a connection from the pool.
        USAGE:
            async with postgres.acquire() as conn:
                await conn.fetch(...)
        """
        pool = await self._get_pool()
        async with pool.acquire() as conn:
            yield conn

    async def close(self):
        """Cleanup method."""
        if self._pool:
            await self._pool.close()
            self._pool = None
            logger.info("✓ PostgreSQL pool closed")

# ============================================================
# REDIS CLIENT (Singleton Pattern)
# ============================================================
class RedisClient:
    """Redis client for cache operations with singleton pattern."""
    
    def __init__(self):
        self._client = None
    
    @property
    def client(self):
        """Lazy load Redis client on first access."""
        if self._client is None:
            import redis
            self._client = redis.Redis(
                host=os.getenv("REDIS_HOST"),
                port=int(os.getenv("REDIS_PORT")),
                password=os.getenv("REDIS_PASSWORD"),
                ssl=True,
                decode_responses=True,
                socket_timeout=5,
                health_check_interval=30
            )
            logger.info("✓ Redis client initialized")
        return self._client
    
    def close(self):
        """Close Redis connection."""
        if self._client:
            self._client.close()
            self._client = None
            logger.info("✓ Redis connection closed")


# Global instances
embeddings = EmbeddingsClient()
postgres = PostgresClient()
redis_client = RedisClient()