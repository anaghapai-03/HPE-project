#!/usr/bin/env python3
"""Paperstack backup agent: an LLM decides what to do, but can only call the tools below."""
import os, sys, re, json, time, subprocess, urllib.request, urllib.error

HOME = os.path.expanduser("~")
DIR = os.path.join(HOME, "agent")
STATE, LOG = os.path.join(DIR, "state.json"), os.path.join(DIR, "report.log")
NS, TEST_NS, VNS = "rag-app", "rag-app-restore", "velero"
EXPECTED_VOLUMES = 4                 # postgres, minio, qdrant, ollama
INTERVAL = int(os.environ.get("AGENT_INTERVAL", "1800"))
MAX_BACKUPS_PER_CYCLE = 2
MODEL = os.environ.get("GROQ_MODEL", "llama-3.3-70b-versatile")
KEY = os.environ.get("GROQ_API_KEY", "")
URL = "https://api.groq.com/openai/v1/chat/completions"
DRY = "--dry" in sys.argv
PROTECTED = {"paperstack-v3"}        # never deleted by retention
CYCLE = {"backups": 0, "reported": False, "last_ok": False}

def now(): return time.strftime("%Y-%m-%d %H:%M:%S")

def log(msg):
    line = f"[{now()}] {msg}"
    print(line, flush=True)
    with open(LOG, "a") as f: f.write(line + "\n")

def sh(args, timeout=120):
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()[-3000:]
    except subprocess.TimeoutExpired:
        return 124, "timed out"
    except Exception as e:
        return 1, str(e)

def load():
    try:
        with open(STATE) as f: return json.load(f)
    except Exception:
        return {"snapshots": {}}

def save(st):
    with open(STATE, "w") as f: json.dump(st, f, indent=1)

def check(ns): return sh(["bash", os.path.join(HOME, "check.sh"), ns], 180)[1]
def norm(s): return "\n".join(l.strip() for l in s.strip().splitlines() if l.strip())

def parse(s):
    d = {}
    for l in s.splitlines():
        if "|" in l:
            k, v = l.split("|", 1); d[k.strip()] = v.strip()
        m = re.search(r'"points_count":\s*(\d+)', l)
        if m: d["qdrant_points"] = m.group(1)
        m = re.match(r"([\d.]+)([KMG])\s", l)
        if m: d["minio_mb"] = str(float(m.group(1)) * {"K": 1/1024, "M": 1, "G": 1024}[m.group(2)])
    return d

def compare(after, expected):
    a, e = parse(after), parse(expected)
    diffs = []
    for k in sorted(set(a) | set(e)):
        if k == "minio_mb":
            try:
                if abs(float(a.get(k, 0)) - float(e.get(k, 0))) > max(0.5, 0.1 * float(e.get(k, 0))):
                    diffs.append(f"{k}: restored={a.get(k)} expected={e.get(k)}")
            except Exception: diffs.append(k + ": unreadable")
        elif a.get(k) != e.get(k):
            diffs.append(f"{k}: restored={a.get(k)} expected={e.get(k)}")
    return diffs

def location_ok():
    _, out = sh(["kubectl", "-n", VNS, "get", "backupstoragelocation", "-o", "jsonpath={.items[*].status.phase}"])
    p = out.split()
    return bool(p) and all(x == "Available" for x in p)

def verify(name):
    _, phase = sh(["kubectl", "-n", VNS, "get", "backup", name, "-o", "jsonpath={.status.phase}"])
    _, vols = sh(["kubectl", "-n", VNS, "get", "podvolumebackups", "-l", f"velero.io/backup-name={name}",
                  "-o", "jsonpath={range .items[*]}{.status.phase}{\"\\n\"}{end}"])
    v = [x for x in vols.split() if x]
    ok = phase.strip() == "Completed" and len(v) >= EXPECTED_VOLUMES and all(x == "Completed" for x in v)
    # application-aware check: both pre-backup hooks (Postgres dump, Qdrant snapshot) must have run and not failed
    _, hs = sh(["kubectl", "-n", VNS, "get", "backup", name, "-o", "jsonpath={.status.hookStatus}"])
    try:
        h = json.loads(hs.strip()) if hs.strip() else {}
    except Exception:
        h = {}
    attempted, failed = h.get("hooksAttempted", 0), h.get("hooksFailed", 0)
    hooks_ok = attempted >= 2 and failed == 0
    ok = ok and hooks_ok
    return ok, f"backup phase={phase.strip()}, volume phases={v}, hooks attempted={attempted} failed={failed}" + ("" if hooks_ok else " (NOT application-aware: hooks missing or failed)")

def fingerprint():
    rc, out = sh(["python3", os.path.join(HOME, "fingerprint.py"), NS], 900)
    if rc != 0: return None, out[-300:]
    try: return json.loads(out[out.index("{"):out.rindex("}") + 1]), ""
    except ValueError: return None, out[-300:]

def change_status(fp):
    lg = load().get("last_good")
    if not lg: return "CHANGED (no previous good backup)"
    if not verify(lg["name"])[0]: return "CHANGED (last good backup could not be verified)"
    old = lg.get("fingerprint")
    if not old: return "CHANGED (no saved fingerprint yet)"
    parts = [k for k in fp if fp[k] != old.get(k)]
    return "CHANGED in: " + ", ".join(parts) if parts else "UNCHANGED since last good backup"

def restore_problems(rname):
    def get(args):
        p = subprocess.run(args, capture_output=True, text=True, timeout=180)
        if p.returncode != 0: raise RuntimeError(p.stderr.strip()[:200])
        return p.stdout
    try:
        status = json.loads(get(["kubectl", "-n", VNS, "get", "restore", rname, "-o", "json"])).get("status", {})
        phase, errors = status.get("phase"), status.get("errors", 0)
        if phase not in ("Completed", "PartiallyFailed"): return [f"restore phase is {phase}"]
        problems = []
        vols = get(["kubectl", "-n", VNS, "get", "podvolumerestores", "-l", f"velero.io/restore-name={rname}",
                    "-o", "jsonpath={range .items[*]}{.status.phase} {end}"]).split()
        if len(vols) < EXPECTED_VOLUMES or any(v != "Completed" for v in vols):
            problems.append(f"volume restore phases: {vols}")
        if errors or phase == "PartiallyFailed":
            text = get(["velero", "restore", "describe", rname])
            part = text.split("\nErrors:", 1)[1].split("\nBackup:", 1)[0] if "\nErrors:" in text else ""
            harmless = [l for l in part.splitlines() if "error restoring services/" in l and "provided port is already allocated" in l
                        and ("/frontend-service:" in l or "/minio-backup-access:" in l)]
            if not errors or len(harmless) != errors:
                problems.append(f"restore has {errors} errors, only {len(harmless)} are the expected port clashes")
        return problems
    except Exception as e:
        return [f"could not check the restore: {e}"]

# ---------------- AI block: data profile, baseline, anomaly rules ----------------
def profile():
    rc, out = sh(["python3", os.path.join(HOME, "dataprofile.py"), NS], 300)
    if rc != 0: return None
    try: return json.loads(out[out.index("{"):out.rindex("}") + 1])
    except ValueError: return None

def anomalies(p, b):
    f = []
    def add(level, msg): f.append((level, msg))
    if not b: return [("INFO", "no baseline saved yet")]
    bt, pt = b["postgres"]["tables"], p["postgres"]["tables"]
    for t, info in bt.items():
        if t not in pt: add("HIGH", f"table {t} is missing"); continue
        o, n = info["rows"], pt[t]["rows"]
        if pt[t]["columns"] != info["columns"]: add("HIGH", f"table {t} columns changed")
        if o >= 10 and n < o * 0.7: add("HIGH", f"table {t} rows dropped {o} -> {n}")
        elif n < o: add("MEDIUM", f"table {t} rows decreased {o} -> {n}")
        elif n > o * 3 and n - o >= 20: add("MEDIUM", f"table {t} rows jumped {o} -> {n}")
        elif n != o: add("INFO", f"table {t} rows {o} -> {n}")
    for t in pt:
        if t not in bt: add("INFO", f"new table {t}")
    bm, pm = b["minio"], p["minio"]
    if pm.get("ransom_style_names", 0) > 0: add("HIGH", f"{pm['ransom_style_names']} MinIO files have ransomware-style names")
    if bm["files"] >= 10 and pm["files"] < bm["files"] * 0.7: add("HIGH", f"MinIO files dropped {bm['files']} -> {pm['files']}")
    elif pm["files"] < bm["files"]: add("MEDIUM", f"MinIO files decreased {bm['files']} -> {pm['files']}")
    elif pm["files"] != bm["files"]: add("INFO", f"MinIO files {bm['files']} -> {pm['files']}")
    if bm["bytes"] >= 100000 and pm["bytes"] < bm["bytes"] * 0.7: add("HIGH", f"MinIO size dropped {bm['bytes']} -> {pm['bytes']} bytes")
    bq, pq = b["qdrant"]["points"], p["qdrant"]["points"]
    if bq >= 10 and pq < bq * 0.7: add("HIGH", f"Qdrant points dropped {bq} -> {pq}")
    elif pq < bq: add("MEDIUM", f"Qdrant points decreased {bq} -> {pq}")
    elif pq != bq: add("INFO", f"Qdrant points {bq} -> {pq}")
    miss = sorted(set(b["ollama"]["models"]) - set(p["ollama"]["models"]))
    if miss: add("MEDIUM", f"Ollama models missing: {miss}")
    return f or [("INFO", "no change from the baseline")]

def t_check_anomalies():
    p = profile()
    if not p: return "UNKNOWN: could not take a data profile (is every pod up?). Report this as a warning."
    st = load(); b = st.get("baseline")
    if not b: return "NO BASELINE saved yet. A person must run: python3 agent.py --set-baseline"
    f = anomalies(p, b)
    high = [m for l, m in f if l == "HIGH"]
    if high and not DRY:
        st["anomaly_freeze"] = {"time": now(), "findings": high}; save(st)
    lines = [f"{l}: {m}" for l, m in f]
    if st.get("anomaly_freeze"): lines.append("FREEZE ACTIVE: retention is blocked and new backups are marked SUSPECT until a person runs agent.py --clear-freeze")
    return "\n".join(lines)
# END AI BLOCK

# ---------------- drift block: configuration drift check ----------------
def t_check_drift():
    rc, out = sh(["python3", os.path.join(HOME, "drift.py")], 120)
    if "DRIFT CHECK FAILED" in out or "no expected.json" in out:
        return "UNKNOWN: could not run the drift check: " + out[-300:] + "\nReport this as a warning."
    if rc == 0:
        return "NO DRIFT: the live setup matches the expected setup"
    return "DRIFT FOUND (CRITICAL lines break backups or make them not application-aware):\n" + out
# END DRIFT BLOCK

def t_analyze_logs(**_ignored):
    try:
        p = subprocess.run(["python3", os.path.expanduser("~/loganalysis.py"), "--since", "24"],
                           capture_output=True, text=True, timeout=600)
    except Exception as e:
        return "UNKNOWN: log analysis could not run: " + str(e)[:200]
    if p.returncode not in (0, 2):
        return "UNKNOWN: log analysis failed: " + p.stderr.strip()[-300:]
    return p.stdout.strip()[:3000]

# ---------------- tools ----------------
def recent_backups():
    rc, out = sh(["kubectl", "-n", VNS, "get", "backups", "-o", "jsonpath={range .items[*]}{.metadata.name} {.status.phase}{\"\\n\"}{end}"])
    if rc != 0: return "could not list backups"
    return "\n".join(sorted(l for l in out.splitlines() if l.startswith("agent-"))[-8:])

def t_get_status():
    st = load(); lg = st.get("last_good")
    age = int((time.time() - lg["ts"]) / 60) if lg else None
    parts = [f"now: {now()}",
             f"backup location available: {location_ok()}",
             f"last good backup: {lg['name'] if lg else 'none'}, age in minutes: {age}",
             f"good backups since last restore test: {st.get('good_since_test', 0)}",
             "last restore test: " + (json.dumps({k: v for k, v in st["last_restore_test"].items() if k != "restored"}) if st.get("last_restore_test") else "never"),
             f"backups started this cycle: {CYCLE['backups']} (max {MAX_BACKUPS_PER_CYCLE})",
             "--- newest agent backups:", recent_backups(),
             "--- nodes:", sh(["kubectl", "get", "nodes", "--no-headers"])[1],
             "--- app pods:", sh(["kubectl", "-n", NS, "get", "pods", "--no-headers"])[1]]
    return "\n".join(parts)

def t_get_live_stats():
    fp, err = fingerprint()
    status = change_status(fp) if fp else "UNKNOWN, fingerprint failed: " + err
    return f"{status}\nlive stats:\n{check(NS)}"

def t_run_backup(reason=""):
    if CYCLE["last_ok"]: return "REFUSED: a backup already completed in this cycle. Do not call run_backup again."
    if CYCLE["backups"] >= MAX_BACKUPS_PER_CYCLE: return "REFUSED: backup limit for this cycle reached"
    if not location_ok(): return "REFUSED: backup location is not Available"
    fp, err = fingerprint()
    if not fp: return "REFUSED: fingerprint failed, cannot tell whether data changed: " + err
    status = change_status(fp)
    if status.startswith("UNCHANGED"): return "SKIPPED: no data change since the last good backup. Do not retry."
    if DRY:
        CYCLE["last_ok"] = True
        return "DRY RUN: a backup WOULD be started now and counts as done for this cycle. Do not call run_backup again. Continue with the policy and finish with write_report."
    CYCLE["backups"] += 1
    name = "agent-" + time.strftime("%Y%m%d-%H%M%S")
    snap = check(NS)
    prof = profile()
    st0 = load()
    if prof and st0.get("baseline"):
        hi = [m for l, m in anomalies(prof, st0["baseline"]) if l == "HIGH"]
        if hi:
            st0["anomaly_freeze"] = {"time": now(), "findings": hi}; save(st0)
    log(f"starting backup {name} ({reason})")
    rc, out = sh(["velero", "backup", "create", name, "--include-namespaces", NS,
                  "--default-volumes-to-fs-backup", "--wait"], 2400)
    ok, detail = verify(name)
    st = load(); st.setdefault("snapshots", {})[name] = snap
    suspect = bool(st.get("anomaly_freeze"))
    if ok and suspect:
        st.setdefault("suspect", []).append(name)
        log(f"WARNING: backup {name} marked SUSPECT because a HIGH data anomaly is active; it will not become the last good backup")
    elif ok:
        st["last_good"] = {"name": name, "ts": time.time(), "stats": snap, "fingerprint": fp}
        st["good_since_test"] = st.get("good_since_test", 0) + 1
        if prof: st["baseline"] = prof
    save(st)
    CYCLE["last_ok"] = ok
    return f"{name}: {'ALL VOLUMES COMPLETED' if ok else 'NOT FULLY COMPLETED'} ({detail})\nvelero output tail: {out[-500:]}"

def t_verify_backup(name):
    if not re.fullmatch(r"[A-Za-z0-9._-]+", name or ""): return "REFUSED: bad backup name"
    ok, detail = verify(name)
    return ("OK " if ok else "FAIL ") + detail

def t_cleanup_test(**_ignored):
    if DRY: return "DRY RUN: would delete namespace " + TEST_NS
    _, out = sh(["kubectl", "delete", "namespace", TEST_NS, "--ignore-not-found", "--timeout=300s"], 330)
    return "cleanup: " + out[-300:]

def t_restore_test(backup):
    if not re.fullmatch(r"[A-Za-z0-9._-]+", backup or ""): return "REFUSED: bad backup name"
    if not location_ok(): return "REFUSED: backup location is not Available"
    ok, detail = verify(backup)
    if not ok: return "REFUSED: backup is not fully Completed: " + detail
    if CYCLE.get("restored"): return "REFUSED: only one restore test per run. Do not call restore_test again."
    CYCLE["restored"] = True
    if DRY: return f"DRY RUN: would restore {backup} into {TEST_NS} and compare data"
    t_cleanup_test()
    rname = "agent-rt-" + time.strftime("%Y%m%d-%H%M%S")
    log(f"restore test: {backup} -> {TEST_NS}")
    rc, rout = sh(["velero", "restore", "create", rname, "--from-backup", backup,
                   "--namespace-mappings", f"{NS}:{TEST_NS}", "--wait"], 3000)
    sh(["kubectl", "-n", TEST_NS, "scale", "deploy/ollama", "--replicas=0"])
    _, w = sh(["kubectl", "-n", TEST_NS, "wait", "--for=condition=available",
               "deploy/postgres", "deploy/minio", "deploy/qdrant", "--timeout=900s"], 960)
    after = ""
    for _ in range(20):
        after = check(TEST_NS)
        p = parse(after)
        if "qdrant_points" in p and "documents" in p and "chat_history" in p: break
        time.sleep(30)
    st = load(); expected = st.get("snapshots", {}).get(backup)
    diffs = compare(after, expected) if expected else []
    need = {"chat_history", "documents", "minio_mb", "qdrant_points"}
    problems = restore_problems(rname)
    if not need <= set(parse(after)): problems.append("restored stats are incomplete")
    if expected and not need <= set(parse(expected)): problems.append("saved stats are incomplete")
    diffs = problems + diffs
    result = "FAILED" if problems else ("NO_SNAPSHOT_TO_COMPARE" if not expected else ("MATCH" if not diffs else "MISMATCH"))
    st["last_restore_test"] = {"time": now(), "backup": backup, "result": result, "differences": diffs, "restored": after}
    if result in ("MISMATCH", "FAILED"): log(f"WARNING: RESTORE TEST {result} " + "; ".join(diffs) + " | raw restored: " + after.replace("\n", " | ")[:400])
    else: log(f"RESTORE TEST {result} for {backup}")
    st["good_since_test"] = 0
    save(st)
    return (f"restore test result: {result} differences: {diffs}\nrestored data:\n{after}\nexpected (stats taken just before the backup):\n{expected}\n"
            f"note: NodePort conflicts on frontend-service / minio-backup-access are expected and harmless.\n"
            f"restore output tail: {rout[-400:]}")

def t_apply_retention(keep=5):
    keep = max(3, int(keep))
    if load().get("anomaly_freeze"): return "REFUSED: retention is frozen because a HIGH data anomaly was found. A person must investigate and run agent.py --clear-freeze."
    _, out = sh(["kubectl", "-n", VNS, "get", "backups", "-o", "jsonpath={range .items[*]}{.metadata.name}{\"\\n\"}{end}"])
    lg = (load().get("last_good") or {}).get("name")
    mine = sorted(n for n in out.split() if n.startswith("agent-") and n not in PROTECTED)
    good = [n for n in mine if verify(n)[0]]
    doomed = [n for n in good[:-keep] if n != lg]
    if DRY: return f"DRY RUN: would delete {doomed}"
    for n in doomed: sh(["velero", "backup", "delete", n, "--confirm"], 300)
    return f"kept the newest {keep} good agent backups; deleted {doomed}; protected: {sorted(PROTECTED)}"

def t_write_report(summary):
    CYCLE["reported"] = True
    log("REPORT: " + summary)
    return "report saved"

TOOLS_FN = {"get_status": t_get_status, "get_live_stats": t_get_live_stats, "run_backup": t_run_backup,
            "verify_backup": t_verify_backup, "restore_test": t_restore_test, "cleanup_test": t_cleanup_test,
            "apply_retention": t_apply_retention, "write_report": t_write_report, "check_anomalies": t_check_anomalies, "analyze_logs": t_analyze_logs, "check_drift": t_check_drift}

def spec(name, desc, props=None, req=None):
    return {"type": "function", "function": {"name": name, "description": desc,
            "parameters": {"type": "object", "properties": props or {}, "required": req or []}}}
S = {"type": "string"}
TOOLS = [
    spec("get_status", "Backup list, location health, last good backup age, node and pod health."),
    spec("get_live_stats", "Current Postgres/MinIO/Qdrant numbers, compared with the last good backup."),
    spec("analyze_logs", "Analyze the last 24h of logs, events and Velero results. Call when a backup, verification or restore test fails, or the backup location is unavailable."),
    spec("check_drift", "Compare the live setup (backup hooks, rag-daily schedule, backup location, images) with the expected setup. Lines are labelled CRITICAL or WARNING."),
    spec("check_anomalies", "Compare the data now with the trusted baseline. Labels changes HIGH, MEDIUM or INFO. A HIGH finding freezes retention."),
    spec("run_backup", "Create a Velero backup of the whole app. Refused if the backup location is unhealthy.", {"reason": S}),
    spec("verify_backup", "Check that a backup and all its volumes are Completed.", {"name": S}, ["name"]),
    spec("restore_test", "Restore a backup into the test namespace and compare the data. Never touches the live app.", {"backup": S}, ["backup"]),
    spec("cleanup_test", "Delete the test namespace after a restore test."),
    spec("apply_retention", "Delete old agent backups, keeping the newest N (minimum 3).", {"keep": {"type": "integer"}}),
    spec("write_report", "Record what you saw, decided and did. Call this last, exactly once.", {"summary": S}, ["summary"]),
]

SYSTEM = f"""You are the backup agent for the Paperstack app (Kubernetes namespace {NS}, Velero backups).
You decide what to do using ONLY the tools given. Policy:
1. Start with get_status and get_live_stats.
2. If the backup location is not available, do not try to back up. Report the problem and stop.
3. Run a backup if: there is no good backup; or get_live_stats says CHANGED and the last good backup is older than 60 minutes (if it says CHANGED because there is no usable backup or no saved fingerprint, do not wait). If it says UNCHANGED or UNKNOWN, do not back up, however old the last backup is; report UNKNOWN as a warning.
4. After a backup that is not fully Completed, retry once. If it fails again, report it clearly.
5. If there have been 3 or more good backups since the last restore test, or no restore test in the last 7 days, and a verified good backup exists, run restore_test on the last good backup, then cleanup_test. A MISMATCH or FAILED result must be reported as a warning. Only one restore test per run.
6. After new good backups, call apply_retention with keep=5.
7. If the last restore test result is MISMATCH or FAILED, your report MUST start with "WARNING: restore test" followed by the result and list the differences.
8. After get_live_stats, call check_anomalies. If any finding is HIGH, your report MUST start with "WARNING: possible data damage" and list it. You may add whether it looks like normal use or damage, but you must never call a HIGH finding harmless. If it says NO BASELINE or UNKNOWN, report that as a warning.
9. After check_anomalies, call check_drift. If any line is CRITICAL, your report MUST start with "WARNING: configuration drift" and list every CRITICAL line, with the first thing to fix. You may explain the impact, but never call a CRITICAL line harmless. If it says UNKNOWN, report that as a warning.
10. Always finish with exactly one write_report: a short plain-language summary of what you saw, what you did and why. Do not invent results."""

def groq(messages):
    body = json.dumps({"model": MODEL, "messages": messages, "tools": TOOLS,
                       "tool_choice": "auto", "temperature": 0.1}).encode()
    for attempt in range(4):
        req = urllib.request.Request(URL, data=body, headers={"Authorization": "Bearer " + KEY,
              "Content-Type": "application/json", "User-Agent": "paperstack-backup-agent/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=90) as r:
                return json.load(r)["choices"][0]["message"]
        except urllib.error.HTTPError as e:
            detail = e.read()[:400]
            if e.code == 429: time.sleep(5 * (attempt + 1)); continue
            if e.code == 400 and b"Parsing failed" in detail and attempt < 3: time.sleep(2); continue
            raise RuntimeError(f"Groq HTTP {e.code}: {detail[:200]}")
    raise RuntimeError("Groq rate limit")

def cycle():
    import fcntl
    with open(os.path.join(DIR, "lock"), "w") as lk:
        fcntl.flock(lk, fcntl.LOCK_EX)
        _cycle()

def _cycle():
    CYCLE.update(backups=0, reported=False, last_ok=False, restored=False)
    log("=== cycle start" + (" (DRY RUN)" if DRY else ""))
    messages = [{"role": "system", "content": SYSTEM},
                {"role": "user", "content": f"Time is {now()}. Run your backup check cycle now."}]
    for _ in range(14):
        msg = groq(messages)
        messages.append({k: v for k, v in msg.items() if k in ("role", "content", "tool_calls") and v is not None})
        calls = msg.get("tool_calls") or []
        if not calls:
            if msg.get("content"):
                log("agent: " + msg["content"][:500])
                if not CYCLE["reported"]: t_write_report(msg["content"][:1500])
            break
        for tc in calls:
            name = tc["function"]["name"]
            try: args = json.loads(tc["function"].get("arguments") or "{}")
            except Exception: args = {}
            log(f"tool {name} {json.dumps(args)[:200]}")
            fn = TOOLS_FN.get(name)
            try: res = fn(**args) if fn else "unknown tool"
            except Exception as e: res = f"tool error: {e}"
            log(f"  -> {str(res)[:300].splitlines()[0] if str(res) else ''}")
            messages.append({"role": "tool", "tool_call_id": tc["id"], "name": name, "content": str(res)[:3500]})
    if not CYCLE["reported"]:
        t_write_report("Cycle ended without a report from the agent. See the tool lines above.")
    log("=== cycle end")

if __name__ == "__main__":
    if "--set-baseline" in sys.argv:
        p = profile()
        if not p: sys.exit("profile failed, baseline not saved")
        st = load(); st["baseline"] = p; save(st); print("baseline saved"); sys.exit(0)
    if "--clear-freeze" in sys.argv:
        st = load(); st.pop("anomaly_freeze", None); save(st); print("freeze cleared"); sys.exit(0)
    if not KEY: sys.exit("GROQ_API_KEY is not set")
    if "--once" in sys.argv:
        cycle()
    else:
        while True:
            try: cycle()
            except Exception as e: log("cycle failed: " + str(e))
            time.sleep(INTERVAL)
