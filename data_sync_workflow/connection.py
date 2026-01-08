import os
import asyncio
from typing import Optional, Dict
from contextlib import asynccontextmanager
import time
import redis
import asyncpg
import httpx
from dotenv import load_dotenv

load_dotenv()


# ==================== REDIS CLIENT ====================
class RedisConnectionPool:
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
            )
        return cls._instance

    @classmethod
    def close(cls):
        if cls._instance:
            cls._instance.close()
            cls._instance = None


# ==================== POSTGRES CLIENT ====================
class PostgresClient:
    _instance: Optional["PostgresClient"] = None
    _pool: Optional[asyncpg.Pool] = None
    _lock = asyncio.Lock()

    async def _get_pool(self) -> asyncpg.Pool:
        if self._pool:
            return self._pool
        async with self._lock:
            if self._pool is None:
                self._pool = await asyncpg.create_pool(
                    user=os.getenv("POSTGRES_USER"),
                    password=os.getenv("POSTGRES_PASSWORD"),
                    host=os.getenv("POSTGRES_HOST"),
                    port=int(os.getenv("POSTGRES_PORT")),
                    database=os.getenv("POSTGRES_DATABASE"),
                )
            return self._pool

    @asynccontextmanager
    async def acquire(self):
        pool = await self._get_pool()
        async with pool.acquire() as conn:
            yield conn

    @classmethod
    def get_client(cls) -> "PostgresClient":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

# ==================== DATAVERSE CLIENT ====================
class DataverseClient:
    """Handles OData connections to Dataverse with auto-refreshing tokens and reusable HTTP client."""

    _instance: Optional["DataverseClient"] = None

    def __init__(self):
        self.base_url = os.getenv("DATAVERSE_BASE_URL")
        self.tenant_id = os.getenv("AZURE_TENANT_ID")
        self.client_id = os.getenv("AZURE_CLIENT_ID")
        self.client_secret = os.getenv("AZURE_CLIENT_SECRET")
        self.scope = os.getenv("AZURE_SCOPE")

        # Token Cache
        self._access_token: Optional[str] = None
        self._expiry_time: float = 0

        # Reusable HTTP client for better performance
        self._http_client: Optional[httpx.AsyncClient] = None

    @classmethod
    def get_client(cls) -> "DataverseClient":
        if cls._instance is None:
            cls._instance = cls()
        return cls._instance

    async def _get_http_client(self) -> httpx.AsyncClient:
        """Get or create a reusable HTTP client."""
        if self._http_client is None or self._http_client.is_closed:
            self._http_client = httpx.AsyncClient(timeout=60)
        return self._http_client

    async def close(self):
        """Close the HTTP client when done."""
        if self._http_client and not self._http_client.is_closed:
            await self._http_client.aclose()
            self._http_client = None

    async def get_token(self) -> str:
        """Fetch or refresh access token with a 5-minute safety buffer."""
        current_time = time.time()
        if self._access_token and current_time < (self._expiry_time - 300):
            return self._access_token

        url = f"https://login.microsoftonline.com/{self.tenant_id}/oauth2/v2.0/token"
        data = {
            "client_id": self.client_id,
            "client_secret": self.client_secret,
            "scope": self.scope,
            "grant_type": "client_credentials",
        }

        client = await self._get_http_client()
        resp = await client.post(url, data=data)
        resp.raise_for_status()
        res_json = resp.json()
        self._access_token = res_json["access_token"]
        self._expiry_time = current_time + res_json["expires_in"]
        return self._access_token

    async def get_headers(self) -> Dict[str, str]:
        """Get authenticated headers for Dataverse API calls."""
        token = await self.get_token()
        return {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "OData-MaxVersion": "4.0",
            "OData-Version": "4.0",
        }

    async def post_record(self, entity_set: str, payload: dict) -> httpx.Response:
        """Generic method to post to any Dataverse table."""
        client = await self._get_http_client()
        headers = await self.get_headers()
        url = f"{self.base_url}/{entity_set}"
        return await client.post(url, headers=headers, json=payload)


# ==================== LLM CLIENT ====================
from langchain_openai import AzureChatOpenAI

class LLMClient:
    """Singleton Azure OpenAI client for summarization."""
    _instance: Optional[AzureChatOpenAI] = None

    @classmethod
    def get_client(cls) -> AzureChatOpenAI:
        if cls._instance is None:
            cls._instance = AzureChatOpenAI(
                api_key=os.getenv("AZURE_OPENAI_API_KEY"),
                azure_endpoint=os.getenv("AZURE_OPENAI_API_INSTANCE_NAME"),
                model=os.getenv("AZURE_OPENAI_API_DEPLOYMENT_NAME"),
                api_version=os.getenv("AZURE_OPENAI_API_VERSION"),
                temperature=0.0
            )
        return cls._instance


# ==================== GLOBAL INSTANCES ====================
postgres = PostgresClient.get_client()
dataverse = DataverseClient.get_client()
llm = LLMClient.get_client()