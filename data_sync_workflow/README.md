# Data Sync Workflow

Background worker service that archives inactive chat sessions from Redis to PostgreSQL.

## Overview

The Archive Worker monitors Redis for inactive user sessions and automatically persists conversation data to PostgreSQL for long-term storage. After archiving, session data is cleaned up from Redis while maintaining an archived marker for a configurable retention period.

## Architecture

```
┌─────────────┐     scan inactive      ┌──────────────────┐
│   Redis     │ ◄──────────────────────│  Archive Worker  │
│  (Runtime)  │                        │   (Background)   │
└─────────────┘                        └────────┬─────────┘
                                                │
                                                │ archive
                                                ▼
                                       ┌──────────────────┐
                                       │   PostgreSQL     │
                                       │ (Long-term)      │
                                       └──────────────────┘
```

## Components

| File | Description |
|------|-------------|
| `archive_worker.py` | Main worker that finds inactive sessions and archives them |
| `connection.py` | Singleton connection pools for Redis and PostgreSQL |

## Features

- **Session Discovery**: Scans Redis for sessions inactive beyond threshold
- **Distributed Locking**: Prevents duplicate archiving across multiple workers
- **Idempotent Writes**: Uses `ON CONFLICT` to safely handle retries
- **Automatic Retries**: Failed archives retry up to 3 times with backoff
- **Graceful Shutdown**: Handles SIGINT/SIGTERM for clean termination
- **Parallel Processing**: Archives up to 10 sessions concurrently

## Configuration

Set these environment variables in `.env`:

```env
# Session Settings
SESSION_INACTIVITY_MINUTES=30       # Minutes before session is considered inactive
ARCHIVE_BATCH_SIZE=100              # Batch size for DB inserts
REDIS_ARCHIVE_RETENTION_DAYS=7      # Days to keep archived marker in Redis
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
| `archived:{session_id}` | Marker indicating session was archived |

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
2024-01-15 10:31:02 | INFO    | ✅ Archived: abc123 (15 msgs)
```

## Requirements

```
python-dotenv
redis
asyncpg
```
