#!/usr/bin/env python3
"""Read-only fingerprint of the Paperstack data. Exits with an error if any part cannot be read."""
import socket, sys, json, time, hashlib, subprocess, urllib.request

NS = sys.argv[1] if len(sys.argv) > 1 else "rag-app"
PORT = 16334

def kexec(deploy, *cmd):
    return subprocess.run(["kubectl", "-n", NS, "exec", f"deploy/{deploy}", "--", *cmd],
                          capture_output=True, text=True, check=True, timeout=300).stdout

def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()

def psql(query):
    return kexec("postgres", "psql", "-U", "raguser", "-d", "ragdb", "-v", "ON_ERROR_STOP=1", "-At", "-c", query).strip()

def postgres():
    tables = psql("select tablename from pg_tables where schemaname='public' order by 1").split()
    if not tables: raise RuntimeError("no Postgres tables found")
    rows = []
    for t in tables:
        q = (f"select count(*) || ':' || md5(coalesce(string_agg(row_to_json(x)::text, '|' "
             f"order by row_to_json(x)::text), '')) from public.\"{t}\" x")
        rows.append(f"{t}={psql(q)}")
    return sha("\n".join(rows))

def minio():
    # names, sizes and modification times; hidden internal folders are skipped
    out = kexec("minio", "ls", "-lR", "--time-style=full-iso", "/data")
    if not out.strip(): raise RuntimeError("empty MinIO listing")
    return sha(out)

def qdrant():
    pf = subprocess.Popen(["kubectl", "-n", NS, "port-forward", "svc/qdrant-service", f"{PORT}:6333"],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(60):
            if pf.poll() is not None: raise RuntimeError("Qdrant port-forward stopped")
            try:
                socket.create_connection(("127.0.0.1", PORT), timeout=1).close()
                break
            except OSError: time.sleep(1)
        else: raise RuntimeError("Qdrant port-forward not ready after 60 seconds")
        points, offset = [], None
        while True:
            body = {"limit": 256, "with_payload": True, "with_vector": True}
            if offset is not None: body["offset"] = offset
            req = urllib.request.Request(f"http://127.0.0.1:{PORT}/collections/rag_chunks/points/scroll",
                    data=json.dumps(body).encode(), headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=60) as r:
                res = json.load(r)["result"]
            points += [json.dumps(p, sort_keys=True) for p in res["points"]]
            offset = res.get("next_page_offset")
            if offset is None: break
        return sha("\n".join(sorted(points)))
    finally:
        pf.terminate(); pf.wait()

def ollama():
    # model name and ID only, because the "modified" column changes with time
    models = sorted(" ".join(l.split()[:2]) for l in kexec("ollama", "ollama", "list").splitlines()[1:] if l.strip())
    if not models: raise RuntimeError("no Ollama models found")
    return sha("\n".join(models))

if __name__ == "__main__":
    result = {}
    for name, fn in [("postgres", postgres), ("minio", minio), ("qdrant", qdrant), ("ollama", ollama)]:
        try: result[name] = fn()
        except Exception as e:
            detail = getattr(e, "stderr", "") or str(e)
            sys.exit(f"FINGERPRINT FAILED at {name}: {detail.strip()[:300]}")
    print(json.dumps(result, indent=1))
