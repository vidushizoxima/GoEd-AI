import os
import asyncio
from typing import Optional
from contextlib import asynccontextmanager
import time
import json
import redis
import asyncpg
import httpx
from dotenv import load_dotenv

load_dotenv()


# ==================== REDIS CLIENT ====================
class RedisConnectionPool:
    """Singleton Redis connection pool."""
    _instance: Optional[redis.Redis] = None

    @classmethod
    def get_client(cls) -> redis.Redis:
        if cls._instance is None:
            cls._instance = redis.Redis(
                host=os.getenv("REDIS_HOST"),
                port=int(os.getenv("REDIS_PORT")),
                password=os.getenv("REDIS_PASSWORD"),
                ssl=True,
                decode_responses=True,
                socket_timeout=5,
                health_check_interval=30
            )
        return cls._instance

    @classmethod
    def close(cls):
        if cls._instance:
            cls._instance.close()
            cls._instance = None


# ==================== POSTGRES CLIENT ====================
class PostgresClient:
    """
    PostgreSQL connection pool manager for chatbot archiving.
    Singleton pattern with lazy initialization.
    """
    _instance: Optional['PostgresClient'] = None
    _pool: Optional[asyncpg.Pool] = None
    _lock = asyncio.Lock()

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    async def _get_pool(self) -> asyncpg.Pool:
        """Internal safe getter that handles lazy loading."""
        if self._pool:
            return self._pool

        async with self._lock:
            if self._pool is None:
                print("🔧 Initializing PostgreSQL connection pool...")
                self._pool = await asyncpg.create_pool(
                    user=os.getenv("POSTGRES_USER"),
                    password=os.getenv("POSTGRES_PASSWORD"),
                    host=os.getenv("POSTGRES_HOST"),
                    port=int(os.getenv("POSTGRES_PORT")),
                    database=os.getenv("POSTGRES_DATABASE"),
                    min_size=1,
                    max_size=10,
                    command_timeout=180,
                    server_settings={
                        "application_name": "ArchiveWorker",
                        "tcp_keepalives_idle": "60",
                        "tcp_keepalives_interval": "30",
                        "tcp_keepalives_count": "3"
                    }
                )
                print("✅ PostgreSQL pool initialized")
            return self._pool

    @asynccontextmanager
    async def acquire(self):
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
            print("✓ PostgreSQL pool closed")

    @classmethod
    def get_client(cls) -> 'PostgresClient':
        """Get singleton instance."""
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance
    
# ==================== DATAVERSE CLIENT ====================
class DataverseClient:
    """Handles OData connections to Dataverse."""
    _instance: Optional['DataverseClient'] = None

    def __init__(self):
        self.base_url = os.getenv("DATAVERSE_BASE_URL")
        self.tenant_id = os.getenv("AZURE_TENANT_ID")
        self.client_id = os.getenv("AZURE_CLIENT_ID")
        self.client_secret = os.getenv("AZURE_CLIENT_SECRET")
        self.scope = os.getenv("AZURE_SCOPE")

    @classmethod
    def get_client(cls) -> 'DataverseClient':
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    async def get_token(self) -> str:
        # Simplification: Fetching fresh token for the worker cycle
        url = f"https://login.microsoftonline.com/{self.tenant_id}/oauth2/v2.0/token"
        data = {
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "scope": self.scope,
            "grant_type": "client_credentials",
        }
        async with httpx.AsyncClient() as client:
            resp = await client.post(url, data=data)
            resp.raise_for_status()
            return resp.json()["access_token"]

    async def post_to_engagement_history(self, payload: dict):
        """Hardcoded to target the Engagement History table."""
        token = await self.get_token()
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "OData-MaxVersion": "4.0",
            "OData-Version": "4.0"
        }
        async with httpx.AsyncClient(timeout=60) as client:
            # THE TABLE NAME IS DEFINED HERE:
            url = f"{self.base_url}/zx_engagementhistories" 
            
            # Send the request
            response = await client.post(url, headers=headers, json=payload)
            return response  


# Global instances
postgres = PostgresClient.get_client()
dataverse = DataverseClient.get_client()

