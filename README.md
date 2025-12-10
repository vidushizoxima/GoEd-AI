# Education Custom Chatbot

An AI-powered chatbot with PostgreSQL database access, built using LangChain, FastAPI, and the Model Context Protocol (MCP).

## 🎯 Overview

This project provides an intelligent chatbot that can query a PostgreSQL database to answer education-related questions. It uses:

- **MCP Server** - A FastMCP-based server exposing database tools
- **Chatbot Client** - A LangChain agent with streaming responses via FastAPI
- **Azure OpenAI** - For LLM capabilities

## 📁 Project Structure

```
Education Custom Chatbot/
├── mcp_server/             # MCP Server for database access
│   ├── server.py           # FastMCP server with PostgreSQL tools
│   ├── requirements.txt    # Server dependencies
│   └── .env                # Database credentials (create this)
│
├── chatbot/                # Chatbot application
│   ├── main.py             # FastAPI app with streaming endpoint
│   ├── agent.py            # LangChain agent configuration
│   ├── requirements.txt    # Chatbot dependencies
│   ├── .env                # Azure OpenAI credentials (create this)
│   └── client/
│       ├── config.py       # LLM configuration
│       └── mcp_tools.py    # MCP client setup
│
└── README.md
```

## 🚀 Quick Start

### Prerequisites

- Python 3.10+
- PostgreSQL database
- Azure OpenAI API access

### 1. Clone & Setup Virtual Environment

```bash
# Create and activate virtual environment
python -m venv .venv

# Windows
.venv\Scripts\activate

# Linux/Mac
source .venv/bin/activate
```

### 2. Configure MCP Server

```bash
cd mcp_server

# Install dependencies
pip install -r requirements.txt
```

Create `.env` file in `mcp_server/`:

```env
POSTGRES_USER=your_username
POSTGRES_PASSWORD=your_password
POSTGRES_HOST=your_host
POSTGRES_DATABASE=your_database
POSTGRES_PORT=5432
```

### 3. Configure Chatbot

```bash
cd ../chatbot

# Install dependencies
pip install -r requirements.txt
```

Create `.env` file in `chatbot/`:

```env
AZURE_OPENAI_API_KEY=your_api_key
AZURE_OPENAI_API_INSTANCE_NAME=https://your-instance.openai.azure.com/
AZURE_OPENAI_API_DEPLOYMENT_NAME=your_deployment_name
AZURE_OPENAI_API_VERSION=2024-02-15-preview
DB_MCP_URL=http://localhost:8001/education
```

### 4. Run the Application

**Terminal 1 - Start MCP Server:**

```bash
cd mcp_server
python server.py
```

The MCP server will start at `http://0.0.0.0:8001/education`

**Terminal 2 - Start Chatbot API:**

```bash
cd chatbot
python main.py
```

The chatbot API will start at `http://0.0.0.0:8000`

## 📡 API Endpoints

### Chatbot Service (Port 8000)

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/chat` | POST | Send a query and receive streaming SSE response |
| `/health` | GET | Health check endpoint |

#### Example: Chat Request

```bash
curl -X POST http://localhost:8000/chat \
  -H "Content-Type: application/json" \
  -d '{"query": "What is in the database?"}'
```

**Response** (Server-Sent Events):
```
data: {"type": "token", "content": "The database contains...", "node": "agent"}
```

### MCP Server (Port 8001)

The MCP server exposes a `query_postgres` tool that allows the LangChain agent to execute SQL queries against the database.

## 🔧 Configuration Details

### LLM Settings (`chatbot/client/config.py`)

| Parameter | Value | Description |
|-----------|-------|-------------|
| `temperature` | 0.0 | Deterministic responses |
| `top_p` | 0.1 | Low randomness |
| `streaming` | True | Enable token streaming |

### Database Pool Settings (`mcp_server/server.py`)

| Parameter | Value | Description |
|-----------|-------|-------------|
| `min_size` | 1 | Minimum connections |
| `max_size` | 10 | Maximum connections |

## 🛠 Development

### Adding New Database Tools

Edit `mcp_server/server.py` and add new tools using the `@mcp.tool()` decorator:

```python
@mcp.tool()
async def my_new_tool(param: str) -> str:
    """Tool description for the LLM."""
    # Your implementation
    return result
```

### Modifying the Agent System Prompt

Edit `chatbot/agent.py`:

```python
agent = create_agent(
    model=llm,
    tools=tools,
    system_prompt="Your custom system prompt here."
)
```

## 📦 Dependencies

### MCP Server
- `fastmcp` - FastMCP framework
- `asyncpg` - Async PostgreSQL driver
- `python-dotenv` - Environment variable management

### Chatbot
- `fastapi` - Web framework
- `langchain` - LLM orchestration
- `langchain_openai` - Azure OpenAI integration
- `langchain_mcp_adapters` - MCP integration for LangChain
- `python-dotenv` - Environment variable management

## 🔒 Security Notes

- Never commit `.env` files to version control
- Use connection pooling for database efficiency
- Consider adding authentication for production use

## 📝 License

This project is for educational purposes.
