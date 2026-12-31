# Paperstack

Upload documents and ask questions about them. Paperstack is a Retrieval-Augmented Generation (RAG) app running on a multi-node K3s cluster, with change-aware backups and assisted recovery.

## Features
- Upload PDF, DOCX, PPTX and TXT files, including several at once
- Ask questions across documents, with sources
- Edit documents by instruction
- Chat history stored in Postgres and used for follow-up questions
- Redis caching of question embeddings and search results
- Backups and recovery page in the web app
- Backup agent that skips unchanged data
- AI-assisted restore that needs user approval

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
- Velero with Kopia backs up the `rag-app` namespace and its volumes
- Velero hook configs for Postgres and Qdrant
- The agent fingerprints the data and backs up only when it changes
- Test restores go into a separate `rag-app-restore` namespace

## Tech stack
K3s, Tailscale, FastAPI, Nginx, Ollama, Qdrant, MinIO, Postgres, Redis, Groq, Velero

## Repository layout
| Path | Contents |
|---|---|
| `backend/` | FastAPI service |
| `frontend/` | Web pages and Nginx config |
| `agent/` | Backup agent, web API, data checks, restore chat |
| `hooks/` | Velero backup hooks |

## Notes and limitations
- Replace the `*_TAILSCALE_IP` placeholders with your own addresses
- Secrets and full Kubernetes manifests are not included
- The restored app has not yet been tested end to end in a browser
- Worker VM freezes have affected some restore tests
