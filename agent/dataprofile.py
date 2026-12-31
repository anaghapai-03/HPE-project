#!/usr/bin/env python3
"""Read-only profile of the Paperstack data: table row counts and columns, MinIO file count and size,
Qdrant point count, Ollama models. Prints JSON, or exits with 'PROFILE FAILED at X'."""
import sys, re, json, time, socket, subprocess, urllib.request

NS = sys.argv[1] if len(sys.argv) > 1 else "rag-app"
PORT = 16335
RANSOM = re.compile(r"\.(encrypted|locked|crypt|crypted|enc|lockbit|ransom|wncry)$", re.I)

def kexec(deploy, *cmd):
    return subprocess.run(["kubectl", "-n", NS, "exec", f"deploy/{deploy}", "--", *cmd],
                          capture_output=True, text=True, check=True, timeout=300).stdout

def psql(q):
    return kexec("postgres", "psql", "-U", "raguser", "-d", "ragdb", "-v", "ON_ERROR_STOP=1", "-At", "-F", "|", "-c", q).strip()

def postgres():
    tables = psql("select tablename from pg_tables where schemaname='public' order by 1").split()
    if not tables: raise RuntimeError("no Postgres tables found")
    cols = {}
    for line in psql("select table_name, column_name || ':' || data_type from information_schema.columns "
                     "where table_schema='public' order by table_name, ordinal_position").splitlines():
        t, c = line.split("|", 1); cols.setdefault(t, []).append(c)
    return {"tables": {t: {"rows": int(psql(f'select count(*) from public."{t}"')), "columns": cols.get(t, [])} for t in tables}}

def parse_minio(text):
    files = size = bad = 0
    for l in text.splitlines():
        if not l.startswith("-"): continue            # regular files only
        f = l.split(None, 8)
        if len(f) < 9: continue
        files += 1; size += int(f[4])
        if RANSOM.search(f[8]): bad += 1
    return {"files": files, "bytes": size, "ransom_style_names": bad}

def minio():
    out = kexec("minio", "ls", "-lR", "--time-style=full-iso", "/data")
    if not out.strip(): raise RuntimeError("empty MinIO listing")
    return parse_minio(out)

def qdrant():
    pf = subprocess.Popen(["kubectl", "-n", NS, "port-forward", "svc/qdrant-service", f"{PORT}:6333"],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        for _ in range(60):
            if pf.poll() is not None: raise RuntimeError("Qdrant port-forward failed")
            try: socket.create_connection(("127.0.0.1", PORT), 1).close(); break
            except OSError: time.sleep(1)
        else: raise RuntimeError("Qdrant port-forward did not open")
        with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/collections/rag_chunks", timeout=60) as r:
            res = json.load(r)["result"]
        return {"points": int(res["points_count"])}
    finally:
        pf.terminate(); pf.wait()

def ollama():
    models = sorted(l.split()[0] for l in kexec("ollama", "ollama", "list").splitlines()[1:] if l.strip())
    if not models: raise RuntimeError("no Ollama models found")
    return {"models": models}

if __name__ == "__main__":
    result = {"time": time.strftime("%Y-%m-%d %H:%M:%S")}
    for name, fn in [("postgres", postgres), ("minio", minio), ("qdrant", qdrant), ("ollama", ollama)]:
        try: result[name] = fn()
        except Exception as e:
            detail = getattr(e, "stderr", "") or str(e)
            sys.exit(f"PROFILE FAILED at {name}: {detail.strip()[:300]}")
    print(json.dumps(result, indent=1))
