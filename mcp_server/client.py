import os
import asyncio
import logging
from typing import List
from langchain_openai import AzureOpenAIEmbeddings
from dotenv import load_dotenv

load_dotenv()
logger = logging.getLogger(__name__)

# Embedding Client Initialization Starts Here
class EmbeddingsClient:
    """Azure OpenAI embeddings client - lazy initialization"""
    
    def __init__(self):
        self.client = None

    def _get_client(self):
        """Lazy initialize client on first use"""
        if self.client is None:
            self.client = AzureOpenAIEmbeddings(
                api_key=os.getenv("AZURE_OPENAI_API_KEY"),
                azure_endpoint=os.getenv("AZURE_OPENAI_API_INSTANCE_NAME"),
                azure_deployment=os.getenv("AZURE_OPENAI_EMBEDDING_DEPLOYMENT"),
                api_version=os.getenv("AZURE_OPENAI_API_VERSION"),
                model=os.getenv("AZURE_OPENAI_EMBEDDING_MODEL"),
            )
            logger.info("✓ Embeddings client initialized")
        return self.client

    async def embed_query(self, query: str) -> List[float]:
        """Embed query - client handles retries automatically"""
        client = self._get_client()
        return await asyncio.to_thread(client.embed_query, query)


# Global instance
embeddings = EmbeddingsClient()

# Embedding Client Initialization Ends Here