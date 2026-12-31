# Paperstack

Upload documents and ask questions about them. Paperstack is a Retrieval-Augmented Generation (RAG) app running on a multi-node K3s cluster, with change-aware backups and assisted recovery.


## Features
- Upload PDF, DOCX, PPTX and TXT files, including several at once
- Ask questions across documents, with sources
- Edit documents by instruction
- Chat history stored in Postgres and used for follow-up questions
- Redis caching of question embeddings and search results
- **Agentic backup:** an AI agent detects data changes, runs Velero backups, test-restores them and reports the results
- **AI recovery assistant:** describe the problem, get a suggested restore, and approve it before anything runs
- Backups and recovery page in the web app

## Architecture

```mermaid
flowchart TB
  U([Browser])

  subgraph W1[worker1]
    N[Nginx frontend]
    B[FastAPI backend]
    R[(Redis)]
  end

  subgraph W2[worker2]
    O[Ollama]
    Q[(Qdrant)]
  end

  subgraph W3[worker3]
    M[(MinIO)]
    P[(Postgres)]
  end

  subgraph MS[master]
    API[Backup API and recovery assistant]
    AG[Backup agent]
    V[Velero]
  end

  G[Groq API]
  S[(Backup storage VM)]

  U --> N
  N -->|/api| B
  N -->|/backup-api| API
  B --> R
  B --> O
  B --> Q
  B --> M
  B --> P
  B -->|answers| G
  API --> AG
  API -->|assistant| G
  AG -->|decisions| G
  AG --> V
  V -->|backups| S
```

| Node | Runs |
|---|---|
| master | K3s control plane, Velero, backup agent, backup API |
| worker1 | Frontend, backend, Redis |
| worker2 | Ollama, Qdrant |
| worker3 | MinIO, Postgres |
| Backup VM (outside cluster) | MinIO storage for Velero |

Nodes are VMs on different laptops, connected over Tailscale.
## Architecture

```mermaid
flowchart LR
  U[Browser] --> N[Nginx frontend]
  N --> B[FastAPI backend]
  B --> O[Ollama embeddings]
  B --> Q[(Qdrant)]
  B --> M[(MinIO)]
  B --> P[(Postgres)]
  B --> R[(Redis)]
  B --> G[Groq LLM]
  N --> W[Backup API on master]
  W --> V[Velero]
  V --> S[(Backup storage outside cluster)]
```

| Node | Runs |
|---|---|
| master | K3s control plane, backup agent, backup API |
| worker1 | Frontend, backend, Redis |
| worker2 | Ollama, Qdrant |
| worker3 | MinIO, Postgres |
| Backup VM (outside cluster) | MinIO storage for Velero |

Nodes are VMs on different laptops, connected over Tailscale.

## How it works
**Upload:** the file is saved to MinIO, its text is split into chunks, embedded with `nomic-embed-text` and stored in Qdrant.

**Ask:** the question is embedded, the closest chunks are retrieved, Groq writes the answer using them and recent history, and it is saved to Postgres.

## Backup and recovery
## Agentic backup

Velero does the backup. An AI agent (Groq) decides which tool to use and reports what happened. Safety rules are enforced in code, so the model can't override them.

```mermaid
flowchart TD
  A[Agent cycle] --> B[Fingerprint the data]
  B --> C{Changed and readable?}
  C -- No --> D[Skip and report]
  C -- Yes --> E{Backup storage available?}
  E -- No --> D
  E -- Yes --> F[Velero backup with Kopia]
  F --> G[Test restore in rag-app-restore]
  G --> H[Compare data and report]
```

### What the agent does
- **Change detection:** hashes Postgres rows, MinIO file details, Qdrant vectors and Ollama models, and skips the backup if nothing changed
- **Backup:** runs a Velero backup of the `rag-app` namespace, including volumes
- **Restore testing:** restores into a separate namespace, compares counts and sizes, and can clean it up
- **Reporting:** writes a plain-language summary of each run

### Guardrails
- No backup if the data fingerprint can't be read
- Restore tests never overwrite the live app
- A lock stops the web page and agent from running backup or restore jobs together

### From the web app
## Recovery assistant

An AI chat on the Backups page. You describe the problem in plain words, and it helps you choose a backup to restore.

```mermaid
flowchart TD
  A[Describe the problem] --> B[Assistant checks the backups]
  B --> C[Proposes a restore]
  C --> D{You approve?}
  D -- No --> E[Nothing happens]
  D -- Yes --> F[Restore into rag-app-restore]
  F --> G[Compare with the live data]
```

### How it stays safe
- It uses Groq with a small, fixed set of tools
- It can only propose a restore; you start it with **Approve** and confirm
- Restores go into `rag-app-restore`, so the live app isn't overwritten
- It can't run while another backup or restore is in progress

### From the web app
- Trigger a backup from the Backups page
- Ask the assistant for help with a restore

Moving restored data back into the live app isn't automated.

### Limitations
- The restore check compares counts and sizes, so it can miss edited content
- Each question changes the chat history, so it counts as new data
- Velero hook configs are included but not fully verified
- The backup API uses a password over plain HTTP, so keep it on the private network

## Tech stack
K3s, Tailscale, FastAPI, Nginx, Ollama, Qdrant, MinIO, Postgres, Redis, Groq, Velero

## Repository layout
| Path | Contents |
|---|---|
| `backend/` | FastAPI service |
| `frontend/` | Web pages and Nginx config |
| `agent/` | Backup agent, web API, data checks, restore chat |
| `hooks/` | Velero backup hooks |


