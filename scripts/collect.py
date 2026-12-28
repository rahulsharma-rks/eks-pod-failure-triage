#!/usr/bin/env python3
"""Collect read-only EKS incident evidence as JSON."""
import argparse, json, re, subprocess, sys, time

SECRET = re.compile(r"(?i)((?:password|passwd|secret|token|api[_-]?key|authorization)[\"']?\s*[=:]\s*[\"']?(?:bearer\s+)?)[^\s\"',;]+")
URLCRED = re.compile(r"(://[^/\s:@]+:)[^@\s]+@")
AKID = re.compile(r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b")
errors = []

def redact(s):
    return AKID.sub("[REDACTED]", URLCRED.sub(r"\1[REDACTED]@", SECRET.sub(r"\1[REDACTED]", s or "")))

def run(cmd):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        errors.append(f"{cmd[0]}: {e}"); return None
    if p.returncode:
        errors.append(redact(p.stderr.strip())[:300]); return None
    return p.stdout

def load(out, default):
    return json.loads(out) if out else default

ap = argparse.ArgumentParser()
for name in ("context", "region", "cluster", "namespace"):
    ap.add_argument("--" + name, required=True)
ap.add_argument("--minutes", type=int, default=5)
a = ap.parse_args()
for v in (a.region, a.cluster, a.namespace):
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", v):
        sys.exit(f"invalid value: {v!r}")

aws = ["aws", "--region", a.region, "--output", "json", "logs"]
kube = ["kubectl", "--context", a.context, "--namespace", a.namespace, "--request-timeout=20s"]
now = int(time.time())
query = (f'fields @timestamp, @message | filter kubernetes.namespace_name = "{a.namespace}" '
         '| filter @message like /ERROR|CRITICAL/ | sort @timestamp desc | limit 50')
started = load(run(aws + ["start-query", "--log-group-name", f"/aws/containerinsights/{a.cluster}/application",
    "--start-time", str(now - a.minutes * 60), "--end-time", str(now), "--query-string", query]), {})
result = {}
if started:
    for _ in range(20):
        result = load(run(aws + ["get-query-results", "--query-id", started["queryId"]]), {})
        if result.get("status") not in ("Scheduled", "Running"):
            break
        time.sleep(1)
    if result.get("status") != "Complete":
        errors.append(f"log query status: {result.get('status')}")

groups = {}
for row in result.get("results", []):
    raw = {f["field"]: f["value"] for f in row}.get("@message", "")
    try:
        msg = json.loads(raw)
        k, text = msg.get("kubernetes", {}), msg.get("log", raw)
    except (ValueError, AttributeError):
        k, text = {}, raw
    key = (k.get("pod_name"), k.get("container_name"))
    g = groups.setdefault(key, {"pod": key[0], "container": key[1], "severity": "ERROR", "messages": []})
    if "CRITICAL" in text:
        g["severity"] = "CRITICAL"
    text = redact(text.strip())[:1000]
    if text not in g["messages"]:
        g["messages"].append(text)

MAX_PODS = 20
listing = run(kube + ["get", "pods", "-o", "json"])
pods = {p["metadata"]["name"]: p for p in load(listing, {}).get("items", [])}

def statuses(obj):
    st = obj.get("status", {})
    return [(c, True) for c in st.get("initContainerStatuses", [])] + [(c, False) for c in st.get("containerStatuses", [])]

def unhealthy(c, init):
    if "OOMKilled" in [(c.get(k) or {}).get("terminated", {}).get("reason") for k in ("state", "lastState")]:
        return True
    if init:
        return (c.get("state") or {}).get("terminated", {}).get("exitCode") != 0
    return not c.get("ready")

# Add pods that are broken even though they logged no ERROR or CRITICAL line.
for name, obj in pods.items():
    phase = obj.get("status", {}).get("phase")
    if phase == "Succeeded":
        continue
    bad = [c["name"] for c, init in statuses(obj) if unhealthy(c, init)]
    if not bad and phase == "Running":
        continue
    for container in bad or [None]:
        if not any(k[0] == name and (container is None or k[1] == container) for k in groups):
            groups[(name, container)] = {"pod": name, "container": container, "severity": "UNHEALTHY", "messages": []}

selected = sorted({k[0] for k in groups if k[0]})
if len(selected) > MAX_PODS:
    errors.append(f"{len(selected)} affected pods, detail shown for the first {MAX_PODS}")

for g in groups.values():
    pod, container = g["pod"], g["container"]
    if pod not in selected[:MAX_PODS] or listing is None:
        continue
    obj = pods.get(pod)
    if obj is None:
        g["note"] = "pod no longer exists; only its log lines are available"
        continue
    st = obj.get("status", {})
    g["phase"] = st.get("phase")
    g["conditions"] = [
        {"type": c.get("type"), "reason": c.get("reason"), "message": redact(c.get("message"))}
        for c in st.get("conditions", []) if c.get("status") != "True"]
    spec = obj.get("spec", {})
    g["spec"] = [
        {"name": c.get("name"), "image": c.get("image"), "resources": c.get("resources"),
         "command": redact(" ".join(c.get("command") or [])), "args": redact(" ".join(c.get("args") or []))}
        for c in spec.get("initContainers", []) + spec.get("containers", [])]
    g["containers"] = [
        {"name": c.get("name"), "init": init, "ready": c.get("ready"), "restarts": c.get("restartCount"),
         "state": c.get("state"), "last_state": c.get("lastState")}
        for c, init in statuses(obj)]
    for c in g["containers"]:
        for s in (c["state"], c["last_state"]):
            for detail in (s or {}).values():
                if "message" in detail:
                    detail["message"] = redact(detail["message"])
    ev = load(run(kube + ["get", "events", "--field-selector",
        f"involvedObject.kind=Pod,involvedObject.name={pod}", "-o", "json"]), {})
    g["events"] = [{"reason": e.get("reason"), "type": e.get("type"), "count": e.get("count"),
                    "message": redact(e.get("message"))} for e in ev.get("items", [])][-20:]
    mine = next((c for c in g["containers"] if c["name"] == container), None)
    # A container that never started has no logs to fetch.
    if mine and (mine["restarts"] or "waiting" not in (mine["state"] or {})):
        g["recent_logs"] = redact(run(kube + ["logs", pod, "-c", container, "--tail=50"]))
        if mine["restarts"]:
            g["previous_logs"] = redact(run(kube + ["logs", pod, "-c", container, "--tail=50", "--previous"]))

print(json.dumps({"window_minutes": a.minutes, "pods_checked": len(pods), "incidents": list(groups.values()), "errors": errors}, indent=2))
