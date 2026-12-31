#!/usr/bin/env python3
"""loganalysis.py - Feature 3: AI log analysis for the backup agent.
Code collects logs/signals and sets hard severities. The model explains root cause."""
import argparse, base64, json, os, re, subprocess, sys, time
import urllib.request, urllib.error
from collections import OrderedDict
from datetime import datetime, timezone, timedelta

TARGETS = [
    ("backend", "rag-app", "deploy/backend"),
    ("frontend", "rag-app", "deploy/frontend"),
    ("minio", "rag-app", "deploy/minio"),
    ("postgres", "rag-app", "deploy/postgres"),
    ("qdrant", "rag-app", "deploy/qdrant"),
    ("ollama", "rag-app", "deploy/ollama"),
    ("redis", "rag-app", "deploy/redis"),
    ("velero-server", "velero", "deploy/velero"),
]
WATCH_NS = ("rag-app", "velero")
BAD_WAIT = {"CrashLoopBackOff", "ImagePullBackOff", "ErrImagePull",
            "CreateContainerConfigError", "RunContainerError"}
PATTERN = re.compile(r"error|fail|fatal|panic|exception|traceback|timeout|timed out|refused|"
                     r"denied|unauthorized|forbidden|oomkill|out of memory|killed|no space|"
                     r"corrupt|unreachable|bad gateway|back-?off|warn", re.I)
REDACT = [
    (re.compile(r"gsk_[A-Za-z0-9]+"), "gsk_***"),
    (re.compile(r"(?i)(password|passwd|secret|token|api[_-]?key|access[_-]?key)(\s*[=:]\s*)\S+"), r"\1\2***"),
    (re.compile(r"(?i)bearer\s+[A-Za-z0-9._\-]+"), "Bearer ***"),
]
MODEL = os.environ.get("GROQ_MODEL", "openai/gpt-oss-120b")

SYSTEM = (
    "You are an SRE assistant for a RAG app on k3s (frontend, backend, MinIO, Postgres, Qdrant, "
    "Ollama, Redis) backed up by Velero + Kopia. Code collected the evidence below.\n"
    "RULES: Use ONLY the evidence text. Quote the exact log line you rely on. If a source is "
    "UNAVAILABLE or evidence is insufficient, say UNKNOWN - never guess or invent components, "
    "states or causes. CODE-DETECTED FLAGS are authoritative; do not downgrade them.\n"
    "OUTPUT FORMAT (max 250 words):\n"
    "VERDICT: HEALTHY | DEGRADED | INCIDENT | UNKNOWN (one line why)\n"
    "FINDINGS: up to 5 lines: component - likely cause - evidence quote - confidence (high/med/low)\n"
    "RELATED: how findings connect (one root cause behind several errors?) or none\n"
    "FIRST ACTION: one concrete command or step"
)


def sh(cmd, timeout=45):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout, r.stderr
    except subprocess.TimeoutExpired:
        return 124, "", "timed out"
    except FileNotFoundError:
        return 127, "", cmd[0] + " not found"


def first_line(s):
    lines = [l for l in (s or "").strip().splitlines() if not l.startswith("Found ")]
    return lines[0][:200] if lines else "no error text"


def parse_ts(s):
    try:
        return datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except Exception:
        return None


def redact(line):
    for rx, rep in REDACT:
        line = rx.sub(rep, line)
    return line


def condense(text, max_lines=25, max_chars=1100):
    counts = OrderedDict()
    for line in text.splitlines():
        if not PATTERN.search(line) or "level=INFO" in line:
            continue
        line = redact(line.strip())[:300]
        key = re.sub(r"\d+", "#", line)[:100]
        if key in counts:
            counts[key][1] += 1
        else:
            counts[key] = [line, 1]
    items = list(counts.values())[-max_lines:]
    out = [l + ("  (x%d)" % n if n > 1 else "") for l, n in items]
    s = "\n".join(out)
    return s[-max_chars:] if len(s) > max_chars else s


def collect_signals(since_h):
    flags, events, failed_pods = [], [], []
    cutoff = datetime.now(timezone.utc) - timedelta(hours=since_h)

    rc, out, err = sh(["kubectl", "get", "pods", "-A", "-o", "json"])
    pods = []
    if rc != 0:
        flags.append(("WARNING", "cannot list pods: " + first_line(err)))
    else:
        pods = json.loads(out)["items"]
    for p in pods:
        ns, name = p["metadata"]["namespace"], p["metadata"]["name"]
        if ns not in WATCH_NS:
            continue
        st = p.get("status", {})
        phase = st.get("phase")
        started = parse_ts(st.get("startTime", ""))
        if phase == "Failed" and started and started >= cutoff:
            flags.append(("WARNING", "pod %s/%s is in Failed state" % (ns, name)))
            failed_pods.append((ns, name))
        if phase == "Pending":
            flags.append(("WARNING", "pod %s/%s is Pending" % (ns, name)))
        for cs in st.get("containerStatuses", []) or []:
            w = ((cs.get("state") or {}).get("waiting") or {}).get("reason")
            if w in BAD_WAIT:
                flags.append(("CRITICAL", "container %s in %s/%s is %s" % (cs["name"], ns, name, w)))
            term = (cs.get("lastState") or {}).get("terminated")
            if term:
                t = parse_ts(term.get("finishedAt", ""))
                if t and t >= cutoff:
                    reason = term.get("reason", "?")
                    sev = "CRITICAL" if reason == "OOMKilled" else "WARNING"
                    flags.append((sev, "container %s in %s/%s last terminated: %s (exit %s) at %s, restarts=%s" % (
                        cs["name"], ns, name, reason, term.get("exitCode"),
                        term.get("finishedAt"), cs.get("restartCount"))))

    for kind in ("backups", "restores"):
        rc, out, err = sh(["kubectl", "get", kind + ".velero.io", "-n", "velero", "-o", "json"])
        if rc != 0:
            flags.append(("WARNING", "cannot list velero %s: %s" % (kind, first_line(err))))
            continue
        for b in json.loads(out)["items"]:
            ts = parse_ts(b["metadata"].get("creationTimestamp", ""))
            if not ts or ts < cutoff:
                continue
            s = b.get("status", {})
            phase, nm = s.get("phase"), b["metadata"]["name"]
            if phase in ("Failed", "FailedValidation"):
                flags.append(("CRITICAL", "velero %s %s phase=%s errors=%s" % (kind[:-1], nm, phase, s.get("errors") or s.get("validationErrors"))))
            elif phase == "PartiallyFailed":
                flags.append(("WARNING", "velero %s %s PartiallyFailed errors=%s warnings=%s" % (
                    kind[:-1], nm, s.get("errors"), s.get("warnings"))))
            hs = s.get("hookStatus") or {}
            if hs.get("hooksFailed"):
                flags.append(("CRITICAL", "velero %s %s: %s backup hook(s) FAILED" % (kind[:-1], nm, hs["hooksFailed"])))

    rc, out, err = sh(["kubectl", "get", "events", "-A", "-o", "json"])
    if rc == 0:
        agg = OrderedDict()
        for e in json.loads(out)["items"]:
            if e.get("type") != "Warning" or e["metadata"]["namespace"] not in WATCH_NS + ("kube-system",):
                continue
            t = parse_ts(e.get("lastTimestamp") or "")
            if t and t < cutoff:
                continue
            obj = (e.get("involvedObject") or {}).get("name", "?")
            key = (e["metadata"]["namespace"], obj, e.get("reason"))
            msg = redact((e.get("message") or "")[:160])
            if key in agg:
                agg[key][1] += 1
            else:
                agg[key] = [msg, 1]
        for (ns, obj, reason), (msg, n) in list(agg.items())[-12:]:
            events.append("%s/%s %s: %s%s" % (ns, obj, reason, msg, " (x%d)" % n if n > 1 else ""))
    return flags, events, failed_pods


def pick_pod(ns, target):
    if not target.startswith("deploy/"):
        return target, None
    app = target.split("/", 1)[1]
    rc, out, err = sh(["kubectl", "get", "pods", "-n", ns, "-l", "app=" + app, "-o", "json"])
    if rc != 0:
        return target, None
    items = json.loads(out).get("items", [])
    if not items:
        return target, None
    ready = []
    for pod in items:
        conds = {c["type"]: c["status"] for c in (pod.get("status", {}).get("conditions") or [])}
        if (pod["status"].get("phase") == "Running" and conds.get("Ready") == "True"
                and not pod["metadata"].get("deletionTimestamp")):
            ready.append(pod)
    if ready:
        ready.sort(key=lambda x: x["metadata"]["creationTimestamp"])
        return "pod/" + ready[-1]["metadata"]["name"], None
    return None, ", ".join("%s=%s" % (x["metadata"]["name"], x["status"].get("phase")) for x in items)


def gather_logs(since_h, failed_pods):
    results = []
    targets = list(TARGETS) + [("failed-pod:" + n, ns, "pod/" + n) for ns, n in failed_pods[:3]]
    for label, ns, target in targets:
        pod, states = pick_pod(ns, target)
        if pod is None:
            results.append((label, "UNAVAILABLE: no Ready pod (" + states + ")"))
            continue
        rc, out, err = sh(["kubectl", "logs", "-n", ns, pod, "--since=%dh" % since_h, "--tail=500"], timeout=60)
        if rc != 0:
            results.append((label, "UNAVAILABLE: " + first_line(err)))
        else:
            c = condense(out)
            results.append((label, c if c else "no error-like lines in the window"))
    return results


def get_key():
    k = os.environ.get("GROQ_API_KEY")
    if k:
        return k.strip()
    try:
        with open(os.path.expanduser("~/agent/.env")) as fh:
            for line in fh:
                line = line.strip()
                if line.startswith("export "):
                    line = line[7:]
                if line.startswith("GROQ_API_KEY="):
                    return line.split("=", 1)[1].strip().strip('"').strip("'")
    except Exception:
        pass
    rc, out, err = sh(["kubectl", "get", "secret", "groq-secret", "-n", "rag-app", "-o", "json"])
    if rc != 0:
        return None
    data = json.loads(out).get("data", {})
    if not data:
        return None
    names = sorted(data, key=lambda n: 0 if "GROQ" in n.upper() else 1)
    return base64.b64decode(data[names[0]]).decode().strip()


def call_groq(messages, key):
    body = json.dumps({"model": MODEL, "messages": messages, "temperature": 0, "max_tokens": 2500}).encode()
    last = None
    for attempt in range(4):
        req = urllib.request.Request(
            "https://api.groq.com/openai/v1/chat/completions", data=body,
            headers={"Authorization": "Bearer " + key, "Content-Type": "application/json",
                     "User-Agent": "loganalysis/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.loads(r.read())["choices"][0]["message"]["content"], None
        except urllib.error.HTTPError as e:
            last = "HTTP %s: %s" % (e.code, e.read().decode(errors="replace")[:200])
            if e.code in (400, 429, 500, 502, 503):
                time.sleep(3 * (attempt + 1))
                continue
            break
        except Exception as e:
            last = str(e)
            time.sleep(3)
    return None, last


def analyze(since_h=24, focus="", files=None, use_ai=True):
    flags, events, sources = [], [], []
    if files:
        for f in files:
            try:
                with open(f, errors="replace") as fh:
                    c = condense(fh.read(), max_lines=40, max_chars=3000)
                sources.append(("file:" + os.path.basename(f), c or "no error-like lines"))
            except Exception as e:
                sources.append(("file:" + f, "UNAVAILABLE: " + str(e)))
    else:
        flags, events, failed = collect_signals(since_h)
        sources = gather_logs(since_h, failed)

    crit = [m for s, m in flags if s == "CRITICAL"]
    lines = []
    if crit:
        lines.append("WARNING: critical log signals detected")
    lines.append("CODE-DETECTED FLAGS:")
    lines += ["  %s: %s" % (s, m) for s, m in flags] or ["  none"]
    ev = "CODE-DETECTED FLAGS:\n" + ("\n".join("%s: %s" % (s, m) for s, m in flags) or "none")
    ev += "\n\nWARNING EVENTS:\n" + ("\n".join(events) or "none")
    for label, text in sources:
        ev += "\n\n=== %s ===\n%s" % (label, text)
    ev = ev[:12000]

    if not use_ai:
        return "\n".join(lines) + "\n\n----- EVIDENCE SENT TO MODEL -----\n" + ev, bool(crit)

    key = get_key()
    if not key:
        return "\n".join(lines) + "\n\nAI ANALYSIS UNAVAILABLE: no Groq key (set GROQ_API_KEY).", bool(crit)
    user = "Time window: last %dh. Focus: %s\n\n%s" % (since_h, focus or "general health and backup risk", ev)
    text, err = call_groq([{"role": "system", "content": SYSTEM}, {"role": "user", "content": user}], key)
    if text is None:
        text = "AI ANALYSIS UNAVAILABLE: " + str(err)
    return "\n".join(lines) + "\n\nAI ANALYSIS:\n" + text, bool(crit)


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", type=int, default=24, help="hours of logs to inspect")
    ap.add_argument("--focus", default="", help="what to look into, e.g. 'why did the backup fail'")
    ap.add_argument("--file", action="append", help="analyse a log file instead of the cluster")
    ap.add_argument("--no-ai", action="store_true", help="show collected evidence only")
    a = ap.parse_args()
    report, critical = analyze(a.since, a.focus, a.file, not a.no_ai)
    print(report)
    sys.exit(2 if critical else 0)
