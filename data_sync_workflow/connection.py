"""
Shared Redis and PostgreSQL clients for standalone worker deployment.
These are copies of the clients from chatbot/client/ to enable independent deployment.
"""
import os
import asyncio
from typing import Optional
from contextlib import asynccontextmanager
import redis
import asyncpg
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
                socket_timeout=5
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
                    max_size=3,
                    command_timeout=60,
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


# Global instances
postgres = PostgresClient.get_client()

