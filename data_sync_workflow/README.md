# Data Sync Workflow

Background worker service that archives inactive chat sessions from Redis to PostgreSQL and Dataverse.

## Overview

The Archive Worker monitors Redis for inactive user sessions and automatically persists conversation data to PostgreSQL (primary) and Dataverse (CRM). After archiving, session data is cleaned up from Redis with an automatic 2-hour expiry marker.

## Architecture

```
┌─────────────┐     scan inactive      ┌──────────────────┐
│   Redis     │ ◄──────────────────────│  Archive Worker  │
│  (Runtime)  │                        │   (Background)   │
└─────────────┘                        └────────┬─────────┘
                                                │
                              ┌─────────────────┼─────────────────┐
                              │ archive         │                 │
                              ▼                 ▼                 ▼
                     ┌──────────────┐  ┌──────────────┐  ┌──────────────┐
                     │  PostgreSQL  │  │  Dataverse   │  │  Azure LLM   │
                     │ (Long-term)  │  │    (CRM)     │  │ (Summaries)  │
                     └──────────────┘  └──────────────┘  └──────────────┘
```

## Components

| File | Description |
|------|-------------|
| `archive_worker.py` | Main orchestrator - finds inactive sessions, coordinates archival |
| `connection.py` | Singleton connection pools for Redis, PostgreSQL, Dataverse, and LLM |
| `postgres_ops.py` | PostgreSQL insert operations and prompt retrieval |
| `dataverse_ops.py` | Dataverse OData operations for CRM sync |
| `llm_ops.py` | LLM-based batch summarization using Azure OpenAI |
| `utils.py` | Shared utilities (datetime helpers) |

## Features

- **Session Discovery**: Scans Redis for sessions inactive beyond threshold
- **LLM Summarization**: Batch summarizes sessions with 5 concurrent LLM calls
- **Dual Storage**: Archives to both PostgreSQL and Dataverse
- **Distributed Locking**: Prevents duplicate archiving across workers
- **Idempotent Writes**: Uses `ON CONFLICT` for safe retries
- **Automatic Retries**: Failed archives retry up to 3 times with backoff
- **Async Redis**: Non-blocking Redis operations via `asyncio.to_thread()`
- **Auto-Expiring Markers**: Archived markers use 2-hour TTL (no cleanup scheduler)
- **Graceful Shutdown**: Handles SIGINT/SIGTERM for clean termination
- **Parallel Processing**: Archives up to 10 sessions concurrently

## Configuration

Set these environment variables in `.env`:

```env
# Session Settings
SESSION_INACTIVITY_MINUTES=30       # Minutes before session is considered inactive
ARCHIVE_BATCH_SIZE=100              # Batch size for DB inserts
ARCHIVE_WORKER_INTERVAL_SECONDS=60  # Interval between archive cycles

# Redis
REDIS_HOST=your-redis-host
REDIS_PORT=6380
REDIS_PASSWORD=your-password

# PostgreSQL
POSTGRES_HOST=your-pg-host
POSTGRES_PORT=5432
POSTGRES_DATABASE=your-db
POSTGRES_USER=your-user
POSTGRES_PASSWORD=your-password

# Dataverse
DATAVERSE_BASE_URL=https://your-org.crm.dynamics.com/api/data/v9.2
AZURE_TENANT_ID=your-tenant-id
AZURE_CLIENT_ID=your-client-id
AZURE_CLIENT_SECRET=your-client-secret
AZURE_SCOPE=https://your-org.crm.dynamics.com/.default

# Azure OpenAI
AZURE_OPENAI_API_KEY=your-key
AZURE_OPENAI_API_INSTANCE_NAME=https://your-instance.openai.azure.com
AZURE_OPENAI_API_DEPLOYMENT_NAME=gpt-4o
AZURE_OPENAI_API_VERSION=2024-02-15-preview
```

## Redis Keys Used

| Key Pattern | Purpose |
|-------------|---------|
| `messages:list:{session_id}` | Conversation messages |
| `summary:{session_id}` | Session summary |
| `user_count:{session_id}` | User message count |
| `last_activity:{session_id}` | Last activity timestamp |
| `created_at:{session_id}` | Session creation timestamp |
| `archive_lock:{session_id}` | Distributed lock for archiving |
| `archived:{session_id}` | Marker with 2hr TTL indicating session was archived |
| `summary_in_progress:{session_id}` | Flag for ongoing summarization |

## Database Schema

### sessions
```sql
CREATE TABLE sessions (
    session_id TEXT PRIMARY KEY,
    session_started_at TIMESTAMPTZ,
    created_on TIMESTAMPTZ,
    last_activity_at TIMESTAMPTZ,
    updated_on TIMESTAMPTZ,
    summary TEXT,
    user_message_count INT,
    total_message_count INT,
    total_input_tokens INT,
    total_output_tokens INT
);
```

### session_messages
```sql
CREATE TABLE session_messages (
    session_id TEXT,
    message_order INT,
    role TEXT,
    content TEXT,
    input_tokens INT,
    output_tokens INT,
    message_timestamp TIMESTAMPTZ,
    created_on TIMESTAMPTZ,
    updated_on TIMESTAMPTZ,
    PRIMARY KEY (session_id, message_order)
);
```

## Usage

### Run Locally
```bash
cd data_sync_workflow
pip install -r requirements.txt
python archive_worker.py
```

### Run as Background Service
```bash
nohup python archive_worker.py > archive_worker.log 2>&1 &
```

## Logging

Logs include timestamps and severity levels:
```
2024-01-15 10:30:00 | INFO    | 🚀 Archive worker started
2024-01-15 10:31:00 | INFO    | 🔍 Found 3 inactive session(s)
2024-01-15 10:31:01 | INFO    | 🧠 Summarizing 3 sessions (max_concurrency=5)
2024-01-15 10:31:05 | INFO    | ✅ Postgres archived: abc123
2024-01-15 10:31:06 | INFO    | 🏁 Cycle Complete: abc123 | Postgres: OK | Dataverse: SUCCESS
```

## Requirements

```
python-dotenv
redis
asyncpg
httpx
langchain-openai
langchain-core
```
