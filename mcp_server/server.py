import os
import logging
from contextlib import asynccontextmanager
from typing import Any, List, Dict
import asyncpg
from dotenv import load_dotenv
from fastmcp import FastMCP

# Configure logger
logging.basicConfig(level=logging.INFO,
                    format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

load_dotenv()

# Global variable to hold the database pool
POOL: asyncpg.Pool | None = None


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
        # Create the connection pool
        # If you encounter SSL errors, uncomment the ssl parameter below.
        POOL = await asyncpg.create_pool(
            user=pg_user,
            password=pg_password,
            host=pg_host,
            port=pg_port,
            database=pg_db,
            min_size=1,  # Minimum connections in the pool
            max_size=10,  # Maximum connections (adjust based on load)
            # ssl='require'
        )
        logger.info("Database connection pool created successfully.")
        yield
    except Exception as e:
        logger.error(f"Failed to initialize database pool: {e}")
        raise
    finally:
        # Cleanup on server shutdown
        if POOL:
            logger.info("Closing database connection pool...")
            await POOL.close()
            logger.info("Database pool closed.")

# Initialize FastMCP without authentication, passing the lifespan manager
mcp = FastMCP(
    "DB_MCP",
    lifespan=lifespan
)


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
            # fetch returns a list of Record objects
            results = await connection.fetch(query)
            # Convert Record objects to a list of standard dictionaries
            return [dict(record) for record in results]

    except asyncpg.PostgresError as e:
        logger.error(f"Database error: {e}")
        return f"Error executing query: {str(e)}"
    except Exception as e:
        logger.error(f"Unexpected error: {e}")
        return f"Unexpected error: {str(e)}"

if __name__ == "__main__":
    # Run the MCP server with HTTP transport
    mcp.run(transport="streamable-http", port=8001,
            host="0.0.0.0", path="/education")
