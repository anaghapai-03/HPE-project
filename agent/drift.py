#!/usr/bin/env python3
"""Drift check for Paperstack backups. Code compares; severity is fixed here, not decided by the AI.
  python3 drift.py --save   record today's healthy setup into expected.json
  python3 drift.py          list differences (exit 0 = no drift, 1 = drift)
"""
import json, os, subprocess, sys, hashlib

NS = "rag-app"
EXPECTED = os.path.join(os.path.expanduser("~"), "expected.json")
HOOK_PREFIX = "pre.hook.backup.velero.io/"

def run(args):
    r = subprocess.run(args, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError(f"{' '.join(args)[:80]}: {r.stderr.strip()[:200]}")
    return r.stdout

def kjson(*args):
    return json.loads(run(["kubectl", "-n", NS, *args, "-o", "json"]))

def sha(t): return hashlib.sha256(t.encode()).hexdigest()[:16]

def snapshot():
    s = {"deployments": {}, "configmaps": {}, "schedule": {}, "location": {}}
    for d in kjson("get", "deploy")["items"]:
        name = d["metadata"]["name"]
        tpl = d["spec"]["template"]
        ann = tpl["metadata"].get("annotations", {})
        s["deployments"][name] = {
            "image": tpl["spec"]["containers"][0]["image"],
            "replicas": d["spec"]["replicas"],
            "hooks": {k: v for k, v in ann.items() if k.startswith(HOOK_PREFIX)},
            "volumes": sorted(v["name"] for v in tpl["spec"].get("volumes", [])),
        }
    for c in kjson("get", "cm")["items"]:
        n = c["metadata"]["name"]
        if n == "kube-root-ca.crt": continue
        s["configmaps"][n] = sha(json.dumps(c.get("data", {}), sort_keys=True))
    sc = json.loads(run(["kubectl", "-n", "velero", "get", "schedule", "rag-daily", "-o", "json"]))
    s["schedule"] = {"cron": sc["spec"]["schedule"], "paused": bool(sc["spec"].get("paused", False)),
                     "ttl": sc["spec"].get("template", {}).get("ttl")}
    bl = json.loads(run(["kubectl", "-n", "velero", "get", "backupstoragelocation", "default", "-o", "json"]))
    s["location"] = {"phase": bl.get("status", {}).get("phase")}
    return s

CRIT, WARN = "CRITICAL", "WARNING"
HOOK_DEPLOYS = ("postgres", "qdrant")
HOOK_CMS = ("pg-hooks", "qdrant-hooks")

def compare(exp, live):
    out = []
    def add(sev, msg): out.append((sev, msg))
    for name, e in exp["deployments"].items():
        l = live["deployments"].get(name)
        if not l:
            add(CRIT if name in HOOK_DEPLOYS else WARN, f"{name}: deployment is missing"); continue
        if e["hooks"] != l["hooks"]:
            add(CRIT, f"{name}: backup hook annotations changed or missing (expected {json.dumps(e['hooks'])}, now {json.dumps(l['hooks'])})")
        if name in HOOK_DEPLOYS and "hooks" not in l["volumes"]:
            add(CRIT, f"{name}: the hooks volume is no longer mounted, so the hook script cannot run")
        if e["image"] != l["image"]:
            add(WARN, f"{name}: image changed from {e['image']} to {l['image']}")
        if e["replicas"] != l["replicas"]:
            add(WARN, f"{name}: replicas changed from {e['replicas']} to {l['replicas']}")
    for name in live["deployments"]:
        if name not in exp["deployments"]:
            add(WARN, f"{name}: new deployment not in the expected setup")
    for name, h in exp["configmaps"].items():
        if name not in live["configmaps"]:
            add(CRIT if name in HOOK_CMS else WARN, f"configmap {name} is missing")
        elif live["configmaps"][name] != h:
            add(CRIT if name in HOOK_CMS else WARN, f"configmap {name} content changed")
    es, ls = exp["schedule"], live["schedule"]
    if ls["paused"]: add(CRIT, "schedule rag-daily is PAUSED, so no daily backups run")
    if es["cron"] != ls["cron"]: add(CRIT, f"schedule rag-daily time changed from {es['cron']} to {ls['cron']}")
    if es["ttl"] != ls["ttl"]: add(WARN, f"schedule rag-daily retention changed from {es['ttl']} to {ls['ttl']}")
    if live["location"]["phase"] != "Available":
        add(CRIT, f"backup location is {live['location']['phase']}, not Available")
    return out

if __name__ == "__main__":
    try:
        live = snapshot()
    except Exception as e:
        sys.exit(f"DRIFT CHECK FAILED: could not read the cluster: {e}")
    if "--save" in sys.argv:
        json.dump(live, open(EXPECTED, "w"), indent=1, sort_keys=True)
        print(f"saved expected setup to {EXPECTED}"); sys.exit(0)
    if not os.path.exists(EXPECTED):
        sys.exit("no expected.json yet: run  python3 drift.py --save  while the app is healthy")
    diffs = compare(json.load(open(EXPECTED)), live)
    if not diffs:
        print("NO DRIFT: the live setup matches the expected setup"); sys.exit(0)
    for sev, msg in sorted(diffs, key=lambda d: d[0] != CRIT):
        print(f"{sev}: {msg}")
    sys.exit(1)
