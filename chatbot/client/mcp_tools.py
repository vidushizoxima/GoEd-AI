import os
import asyncio
from langchain_mcp_adapters.client import MultiServerMCPClient
from dotenv import load_dotenv

# Load environment variables
load_dotenv()

# Global variable to hold the single instance
clientinitization = None


async def mcpserver(restart: bool = False):
    """
    Returns the active MCP client.

    Args:
        restart (bool): If True, forces the existing client to close and creates a new one.Use this when catching a 'Connection Closed' error.
    """
    global clientinitization

    # 1. Handle Restart Request (Cleanup old connection)
    if restart and clientinitization:
        try:
            print("Restarting MCP Client: Closing old connection...")
            await clientinitization.aclose()
        except Exception as e:
            # Ignore errors during closure (it might already be closed)
            print(f"Warning during close: {e}")
        finally:
            # Reset variable to ensure a new one is created
            clientinitization = None

    # 2. Initialize if missing (Singleton Pattern)
    if clientinitization is None:
        try:
            print("Initializing new MCP Client...")
            clientinitization = MultiServerMCPClient(
                {
                    "DB_MCP": {
                        "url": os.getenv("DB_MCP_URL"),
                        "transport": "streamable_http",
                    }
                }
            )
            print("MCP Client initialized successfully.")
        except Exception as e:
            # If initialization fails, ensure we don't leave a broken object
            clientinitization = None
            print(f"Failed to initialize MCP Client: {e}")
            raise e

    return clientinitization
