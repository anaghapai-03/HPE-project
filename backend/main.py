import os, io, uuid, json, asyncio, time, hashlib
from typing import Optional, List
import boto3, httpx
from botocore.client import Config
from fastapi import FastAPI, UploadFile, File, HTTPException
from pydantic import BaseModel
import psycopg2
import redis.asyncio as aioredis

REDIS_URL = os.environ.get("REDIS_URL", "")
CACHE_TTL = int(os.environ.get("CACHE_TTL", "3600"))
rds = aioredis.from_url(REDIS_URL, socket_connect_timeout=1, socket_timeout=2, decode_responses=True) if REDIS_URL else None

def hkey(*parts):
    return hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()

async def cache_get(key):
    if rds is None:
        return None
    try:
        return await rds.get(key)
    except Exception as e:
        print("cache read failed:", e)
        return None

async def cache_set(key, value, ttl=CACHE_TTL):
    if rds is None:
        return
    try:
        await rds.set(key, value, ex=ttl)
    except Exception as e:
        print("cache write failed:", e)

async def doc_version(doc_id):
    return (await cache_get("ver:" + doc_id)) or "0"

async def bump_version(doc_id):
    if rds is None:
        return
    try:
        await rds.incr("ver:" + doc_id)
    except Exception as e:
        print("cache version bump failed:", e)

async def cached_embed(client, text):
    key = "emb:" + hkey(EMBED_MODEL, text)
    hit = await cache_get(key)
    if hit:
        try:
            vec = json.loads(hit)
            print("embedding cache hit")
            return vec
        except Exception:
            pass
    vec = await embed(client, text)
    await cache_set(key, json.dumps(vec), 86400)
    return vec

S3_ENDPOINT = os.environ.get("S3_ENDPOINT", "http://minio-service:9000")
S3_ACCESS_KEY = os.environ.get("S3_ACCESS_KEY", "")
S3_SECRET_KEY = os.environ.get("S3_SECRET_KEY", "")
S3_BUCKET = os.environ.get("S3_BUCKET", "documents")
QDRANT_URL = os.environ.get("QDRANT_URL", "http://qdrant-service:6333")
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://ollama-service:11434")
EMBED_MODEL = os.environ.get("EMBED_MODEL", "nomic-embed-text")
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "")
GROQ_MODEL = os.environ.get("GROQ_MODEL", "llama-3.3-70b-versatile")
COLLECTION = os.environ.get("QDRANT_COLLECTION", "rag_chunks")
MAX_BYTES = 25 * 1024 * 1024
MAX_CHUNKS = 400

app = FastAPI()
PG_HOST = os.environ.get("PG_HOST", "postgres")
PG_DB = os.environ.get("POSTGRES_DB", "ragdb")
PG_USER = os.environ.get("POSTGRES_USER", "raguser")
PG_PASSWORD = os.environ.get("POSTGRES_PASSWORD", "")
HISTORY_TURNS = 4

def db():
    return psycopg2.connect(host=PG_HOST, dbname=PG_DB, user=PG_USER,
                            password=PG_PASSWORD, connect_timeout=5)

def init_db():
    conn = db()
    try:
        with conn, conn.cursor() as cur:
            cur.execute("""CREATE TABLE IF NOT EXISTS chat_history(
                id SERIAL PRIMARY KEY, document_id TEXT, question TEXT,
                answer TEXT, created_at TIMESTAMP DEFAULT NOW())""")
            cur.execute("""CREATE TABLE IF NOT EXISTS documents(
                document_id TEXT PRIMARY KEY, filename TEXT,
                chunks INT, uploaded_at TIMESTAMP DEFAULT NOW())""")
    finally:
        conn.close()

def get_history(doc_id, n=HISTORY_TURNS):
    conn = db()
    try:
        with conn, conn.cursor() as cur:
            cur.execute("""SELECT question, answer FROM chat_history
                           WHERE document_id = %s ORDER BY id DESC LIMIT %s""", (doc_id, n))
            return list(reversed(cur.fetchall()))
    finally:
        conn.close()

def save_turn(doc_id, q, a):
    conn = db()
    try:
        with conn, conn.cursor() as cur:
            cur.execute("INSERT INTO chat_history(document_id, question, answer) VALUES (%s, %s, %s)",
                        (doc_id, q, a))
    finally:
        conn.close()

def save_document(doc_id, filename, chunks):
    conn = db()
    try:
        with conn, conn.cursor() as cur:
            cur.execute("""INSERT INTO documents(document_id, filename, chunks)
                           VALUES (%s, %s, %s)
                           ON CONFLICT (document_id) DO UPDATE SET chunks = EXCLUDED.chunks""",
                        (doc_id, filename, chunks))
    finally:
        conn.close()

def list_docs():
    conn = db()
    try:
        with conn, conn.cursor() as cur:
            cur.execute("""SELECT d.document_id, d.filename, d.chunks, d.uploaded_at,
                                  (SELECT COUNT(*) FROM chat_history c WHERE c.document_id = d.document_id)
                           FROM documents d ORDER BY d.uploaded_at DESC""")
            return [{"document_id": r[0], "filename": r[1], "chunks": r[2],
                     "uploaded_at": str(r[3]), "created": r[3].isoformat(), "questions": r[4]}
                    for r in cur.fetchall()]
    finally:
        conn.close()

def full_history(doc_id):
    conn = db()
    try:
        with conn, conn.cursor() as cur:
            cur.execute("SELECT question, answer FROM chat_history WHERE document_id = %s ORDER BY id ASC", (doc_id,))
            return [{"question": r[0], "answer": r[1]} for r in cur.fetchall()]
    finally:
        conn.close()

def backfill_documents():
    """Register documents uploaded before the documents table existed (reads meta.json from MinIO)."""
    ensure_bucket()
    paginator = s3.get_paginator("list_objects_v2")
    conn = db()
    try:
        with conn, conn.cursor() as cur:
            for page in paginator.paginate(Bucket=S3_BUCKET):
                for obj in page.get("Contents", []):
                    key = obj["Key"]
                    if not key.endswith("/meta.json"):
                        continue
                    doc_id = key.split("/")[0]
                    try:
                        meta = json.loads(get_object(key))
                    except Exception:
                        continue
                    cur.execute("""INSERT INTO documents(document_id, filename, chunks, uploaded_at)
                                   VALUES (%s, %s, %s, %s) ON CONFLICT (document_id) DO NOTHING""",
                                (doc_id, meta.get("filename"), None, obj["LastModified"]))
    finally:
        conn.close()

@app.on_event("startup")
def startup():
    for _ in range(10):
        try:
            init_db()
            print("chat_history and documents tables ready")
            break
        except Exception as e:
            print("Postgres not ready:", e)
            time.sleep(3)
    else:
        return
    try:
        backfill_documents()
        print("documents backfill done")
    except Exception as e:
        print("documents backfill skipped:", e)

s3 = boto3.client(
    "s3", endpoint_url=S3_ENDPOINT,
    aws_access_key_id=S3_ACCESS_KEY, aws_secret_access_key=S3_SECRET_KEY,
    config=Config(signature_version="s3v4"), region_name="us-east-1",
)

def ensure_bucket():
    try:
        s3.head_bucket(Bucket=S3_BUCKET)
    except Exception:
        s3.create_bucket(Bucket=S3_BUCKET)

def put_object(key, data):
    ensure_bucket()
    s3.put_object(Bucket=S3_BUCKET, Key=key, Body=data)

def get_object(key):
    return s3.get_object(Bucket=S3_BUCKET, Key=key)["Body"].read()

def extract_text(filename, data):
    ext = filename.rsplit(".", 1)[-1].lower()
    if ext == "pdf":
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(data))
        return "\n".join((p.extract_text() or "") for p in reader.pages)
    if ext == "docx":
        import docx
        d = docx.Document(io.BytesIO(data))
        return "\n".join(p.text for p in d.paragraphs)
    if ext == "pptx":
        from pptx import Presentation
        prs = Presentation(io.BytesIO(data))
        out = []
        for slide in prs.slides:
            for shape in slide.shapes:
                if getattr(shape, "has_text_frame", False):
                    out.append(shape.text_frame.text)
        return "\n".join(out)
    return data.decode("utf-8", errors="ignore")

def chunk_text(text, size=800, overlap=100):
    text = " ".join(text.split())
    chunks, i = [], 0
    while i < len(text):
        chunks.append(text[i:i + size])
        i += size - overlap
    return chunks

async def embed(client, text):
    r = await client.post(f"{OLLAMA_URL}/api/embeddings", json={"model": EMBED_MODEL, "prompt": text})
    r.raise_for_status()
    return r.json()["embedding"]

async def ensure_collection(client, dim):
    r = await client.get(f"{QDRANT_URL}/collections/{COLLECTION}")
    if r.status_code == 200:
        return
    r = await client.put(f"{QDRANT_URL}/collections/{COLLECTION}",
                         json={"vectors": {"size": dim, "distance": "Cosine"}})
    r.raise_for_status()

async def index_document(document_id, filename, text):
    chunks = chunk_text(text)[:MAX_CHUNKS]
    if not chunks:
        raise HTTPException(400, "No readable text found in this document")
    sem = asyncio.Semaphore(4)
    async with httpx.AsyncClient(timeout=120) as client:
        async def one(c):
            async with sem:
                return await embed(client, c)
        try:
            vectors = await asyncio.gather(*[one(c) for c in chunks])
        except httpx.HTTPError:
            raise HTTPException(502, "Could not create embeddings (is Ollama running?)")
        await ensure_collection(client, len(vectors[0]))
        await client.post(f"{QDRANT_URL}/collections/{COLLECTION}/points/delete?wait=true",
                          json={"filter": {"must": [{"key": "document_id", "match": {"value": document_id}}]}})
        points = [{"id": str(uuid.uuid4()), "vector": v,
                   "payload": {"document_id": document_id, "filename": filename, "chunk": i, "text": c}}
                  for i, (c, v) in enumerate(zip(chunks, vectors))]
        for i in range(0, len(points), 64):
            r = await client.put(f"{QDRANT_URL}/collections/{COLLECTION}/points?wait=true",
                                 json={"points": points[i:i + 64]})
            r.raise_for_status()
    return len(chunks)

async def groq_chat(messages):
    if not GROQ_API_KEY:
        raise HTTPException(500, "GROQ_API_KEY is not set on the server")
    async with httpx.AsyncClient(timeout=90) as client:
        for attempt in range(3):
            r = await client.post(
                "https://api.groq.com/openai/v1/chat/completions",
                headers={"Authorization": f"Bearer {GROQ_API_KEY}"},
                json={"model": GROQ_MODEL, "messages": messages, "temperature": 0.2},
            )
            if r.status_code == 429:
                await asyncio.sleep(2 * (attempt + 1))
                continue
            if r.status_code >= 400:
                raise HTTPException(502, f"Groq returned an error ({r.status_code})")
            return r.json()["choices"][0]["message"]["content"]
    raise HTTPException(429, "Groq rate limit reached, please try again in a minute")

@app.get("/health")
async def health():
    return {"status": "ok"}

@app.post("/upload")
async def upload(file: UploadFile = File(...)):
    data = await file.read()
    if len(data) > MAX_BYTES:
        raise HTTPException(413, "File is larger than 25 MB")
    filename = file.filename or "document.txt"
    if filename.rsplit(".", 1)[-1].lower() not in {"pdf", "docx", "pptx", "txt"}:
        raise HTTPException(400, "Only PDF, DOCX, PPTX and TXT files are supported")
    try:
        text = extract_text(filename, data)
    except Exception:
        raise HTTPException(400, "Could not read this file")
    if not text.strip():
        raise HTTPException(400, "No readable text found in this document")
    document_id = uuid.uuid4().hex
    try:
        await asyncio.to_thread(put_object, f"{document_id}/original/{filename}", data)
        await asyncio.to_thread(put_object, f"{document_id}/text.txt", text.encode("utf-8"))
        await asyncio.to_thread(put_object, f"{document_id}/meta.json", json.dumps({"filename": filename}).encode())
    except Exception:
        raise HTTPException(502, "Could not save the file to storage (is MinIO running?)")
    n = await index_document(document_id, filename, text)
    try:
        await asyncio.to_thread(save_document, document_id, filename, n)
    except Exception as e:
        print("document save failed:", e)
    return {"document_id": document_id, "filename": filename, "chunks_indexed": n}

@app.get("/documents")
async def documents():
    try:
        return await asyncio.to_thread(list_docs)
    except Exception:
        raise HTTPException(502, "Could not read the documents list (is Postgres running?)")

@app.get("/documents/{document_id}")
async def get_document(document_id: str):
    try:
        text = (await asyncio.to_thread(get_object, f"{document_id}/text.txt")).decode("utf-8")
        meta = json.loads(await asyncio.to_thread(get_object, f"{document_id}/meta.json"))
    except Exception:
        raise HTTPException(404, "Document not found")
    return {"document_id": document_id, "filename": meta["filename"], "text": text}

@app.get("/history/{document_id}")
async def history(document_id: str):
    try:
        return await asyncio.to_thread(full_history, document_id)
    except Exception:
        return []

class AskBody(BaseModel):
    question: str
    document_id: Optional[str] = None
    document_ids: Optional[List[str]] = None

@app.post("/ask")
async def ask(body: AskBody):
    async with httpx.AsyncClient(timeout=60) as client:
        try:
            qv = await cached_embed(client, body.question)
        except httpx.HTTPError:
            raise HTTPException(502, "Could not embed the question (is Ollama running?)")
        ids = list(dict.fromkeys(body.document_ids or ([body.document_id] if body.document_id else [])))
        body.document_id = ids[0] if ids else None
        limit = 4 if len(ids) <= 1 else min(3 * len(ids), 20)
        req = {"vector": qv, "limit": limit, "with_payload": True}
        if len(ids) == 1:
            req["filter"] = {"must": [{"key": "document_id", "match": {"value": ids[0]}}]}
        elif len(ids) > 1:
            req["filter"] = {"must": [{"key": "document_id", "match": {"any": ids}}]}
        vers = [await doc_version(i) for i in sorted(ids)]
        rkey = ("ret:" + hkey(",".join(sorted(ids)), ",".join(vers), body.question)) if ids else None
        hits = None
        if rkey:
            raw = await cache_get(rkey)
            if raw:
                try:
                    hits = json.loads(raw)
                    print("retrieval cache hit")
                except Exception:
                    hits = None
        if hits is None:
            r = await client.post(f"{QDRANT_URL}/collections/{COLLECTION}/points/search", json=req)
            if r.status_code == 404:
                raise HTTPException(404, "No documents have been uploaded yet")
            r.raise_for_status()
            hits = r.json().get("result", [])
            if rkey and hits:
                await cache_set(rkey, json.dumps(hits))
    if not hits:
        return {"answer": "I could not find anything relevant in the document.", "sources": []}
    context = "\n\n".join("(" + h["payload"].get("filename", "document") + ") " + h["payload"]["text"] for h in hits)

    history = []
    if body.document_id:
        try:
            history = await asyncio.to_thread(get_history, body.document_id)
        except Exception as e:
            print("history read failed:", e)

    messages = [{"role": "system", "content": "Answer the question using only the provided context. Earlier questions and answers in this conversation are given for reference, so use them to understand follow-up questions. If the answer is not in the context, say you could not find it."}]
    for q, a in history:
        messages.append({"role": "user", "content": q})
        messages.append({"role": "assistant", "content": a})
    messages.append({"role": "user", "content": f"Context:\n{context}\n\nQuestion: {body.question}"})

    answer = await groq_chat(messages)

    if body.document_id:
        try:
            await asyncio.to_thread(save_turn, body.document_id, body.question, answer)
        except Exception as e:
            print("history write failed:", e)

    sources = ["[" + h["payload"].get("filename", "document") + "] " + h["payload"]["text"][:200] for h in hits]
    return {"answer": answer, "sources": sources}

class EditBody(BaseModel):
    document_id: str
    instruction: str

@app.post("/edit")
async def edit(body: EditBody):
    try:
        text = (await asyncio.to_thread(get_object, f"{body.document_id}/text.txt")).decode("utf-8")
        meta = json.loads(await asyncio.to_thread(get_object, f"{body.document_id}/meta.json"))
    except Exception:
        raise HTTPException(404, "Document not found")
    if len(text) > 20000:
        raise HTTPException(400, "This document is too long to edit")
    messages = [
        {"role": "system", "content": "You edit documents. Apply the instruction to the document and return only the full updated document text, with no commentary."},
        {"role": "user", "content": f"Instruction: {body.instruction}\n\nDocument:\n{text}"},
    ]
    new_text = await groq_chat(messages)
    await asyncio.to_thread(put_object, f"{body.document_id}/text.txt", new_text.encode("utf-8"))
    await asyncio.to_thread(put_object, f"{body.document_id}/edited.txt", new_text.encode("utf-8"))
    n = await index_document(body.document_id, meta["filename"], new_text)
    await bump_version(body.document_id)
    try:
        await asyncio.to_thread(save_document, body.document_id, meta["filename"], n)
    except Exception as e:
        print("document update failed:", e)
    return {"document_id": body.document_id, "filename": meta["filename"], "chunks_indexed": n}
