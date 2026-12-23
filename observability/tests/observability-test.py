#!/usr/bin/env python3
"""Live test of the observability of stage and prod (INFRA-PLAN 5.8, P6-03, P6-06). Read-only: it reads the cluster of the current kubectl
context, asks the backends through `kubectl port-forward`, and starts nothing in the cluster.

  observability-test.py                 stage and prod
  observability-test.py --env stage     one of them
  observability-test.py --before 2h     also: is there data older than this? (after a Destroy and a Deploy, P6-07)

Before: every Argo CD Application Healthy, and in each environment one order placed and a few pages opened in a BROWSER within the last
30 minutes, and two minutes of patience after that (Tempo does not search its newest seconds). Exit code 1 if a check fails.
"""
import argparse
import json
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

SERVICES = ["frontend", "product-catalog-service", "checkout-service", "shipping-service", "order-service", "review-service", "user-service",
            "inventory-service", "payment-service", "currency-service", "email-service", "recommendation-service", "ad-service", "cart-service"]
NO_PROFILES = {"cart-service"}  # its chart sets no PYROSCOPE_ADDR
WINDOW = 1800
PORTS = {"mimir": 8080, "loki": 3100, "tempo": 3200, "pyroscope": 4040}

ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
ap.add_argument("--env", action="append", choices=["stage", "prod"])
ap.add_argument("--before", help="age such as 90m or 2h")
a = ap.parse_args()
failed = 0


def check(ok, what, detail=""):
    global failed
    failed += not ok
    print(f"{'ok  ' if ok else 'FAIL'} {what}{'' if ok or not detail else ': ' + str(detail)[:300]}", flush=True)


def kube(*args):
    return json.loads(subprocess.run(["kubectl", *args, "-o", "json"], check=True, capture_output=True, text=True, timeout=60).stdout)


class Backend:
    """One backend of a stack, through a port-forward. A call returns (HTTP status, parsed body)."""

    def __init__(self, namespace, name):
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            self.port = s.getsockname()[1]
        self.process = subprocess.Popen(["kubectl", "-n", namespace, "port-forward", f"svc/{name}", f"{self.port}:{PORTS[name]}"],
                                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        for _ in range(40):
            try:
                socket.create_connection(("127.0.0.1", self.port), 1).close()
                return
            except OSError:
                time.sleep(0.5)
        raise SystemExit(f"FAIL port-forward to {namespace}/{name}")

    def __call__(self, tenant, path, body=None, **query):
        url = f"http://127.0.0.1:{self.port}{path}" + ("?" + urllib.parse.urlencode(query) if query else "")
        headers = {"Content-Type": "application/json"} | ({"X-Scope-OrgID": tenant} if tenant else {})
        try:
            with urllib.request.urlopen(urllib.request.Request(url, json.dumps(body).encode() if body else None, headers), timeout=60) as r:
                return r.status, json.loads(r.read() or b"null")
        except urllib.error.HTTPError as e:
            return e.code, None


def services_with(stack, tenant, end, window=WINDOW):
    """Per signal the names of the services that have data in the window."""
    start = end - window
    out = {}
    _, r = stack["mimir"](tenant, "/prometheus/api/v1/query", query=f"count by (job) (last_over_time(target_info[{window}s]))", time=end)
    out["metrics"] = {x["metric"].get("job") for x in r["data"]["result"]}
    _, r = stack["loki"](tenant, "/loki/api/v1/query", query=f'sum by (service_name) (count_over_time({{service_name=~".+"}}[{window}s]))', time=end)
    out["logs"] = {x["metric"].get("service_name") for x in r["data"]["result"]}
    out["traces"] = {s for s in SERVICES
                     if (stack["tempo"](tenant, "/api/search", q=f'{{resource.service.name="{s}"}}', start=start, end=end, limit=1)[1] or {}).get("traces")}
    _, r = stack["pyroscope"](tenant, "/querier.v1.QuerierService/LabelValues", {"name": "service_name", "start": start * 1000, "end": end * 1000})
    out["profiles"] = set((r or {}).get("names", []))
    return out


def order_trace(stack, env, now):
    """One order is one trace, through Kafka, and Loki finds the lines of its services by the trace id."""
    want = {"frontend", "checkout-service", "order-service", "email-service"}
    q = '{resource.service.name="checkout-service" && name=~".*orders.placed publish.*"}'
    _, r = stack["tempo"](env, "/api/search", q=q, start=now - WINDOW, end=now, limit=20)
    best = (set(), None)
    for t in (r or {}).get("traces", []):
        _, full = stack["tempo"](env, f"/api/v2/traces/{t['traceID']}")
        names = {x["value"].get("stringValue") for b in full["trace"]["resourceSpans"] for x in b["resource"]["attributes"] if x["key"] == "service.name"}
        best = max(best, (names, t["traceID"]), key=lambda x: len(x[0] & want))
    names, trace = best
    check(want <= names, f"{env}: one order is one trace across frontend, checkout, order and email", f"best trace {trace}: {sorted(names)}")
    if trace:
        q = f'sum by (service_name) (count_over_time({{service_name=~".+"}} | trace_id="{trace.zfill(32)}" [{WINDOW}s]))'
        _, r = stack["loki"](env, "/loki/api/v1/query", query=q, time=now)
        got = {x["metric"].get("service_name") for x in r["data"]["result"]}
        check(want <= got, f"{env}: the trace id finds the log lines of those services", f"only {sorted(got)}")


# --- The collectors --------------------------------------------------------------------------------------------------------------------
envs = a.env or ["stage", "prod"]
nodes = {n["metadata"]["name"] for n in kube("get", "nodes")["items"]}
pods = kube("-n", "node-collector", "get", "pods", "-l", "app.kubernetes.io/name=node-collector")["items"]
ready = {p["spec"].get("nodeName") for p in pods if any(c["type"] == "Ready" and c["status"] == "True" for c in p["status"].get("conditions", []))}
check(nodes == ready, f"a node collector is Ready on each of the {len(nodes)} nodes", f"missing on {sorted(nodes - ready)}")

for env in envs:
    namespace, other = f"{env}-monitoring", "prod" if env == "stage" else "stage"
    stack = {name: Backend(namespace, name) for name in PORTS}
    now = int(time.time())
    try:
        # --- Every service, every signal -----------------------------------------------------------------------------------------------
        got = services_with(stack, env, now)
        for signal in ("metrics", "logs", "traces", "profiles"):
            missing = {s for s in SERVICES if s not in got[signal]} - (NO_PROFILES if signal == "profiles" else set())
            check(not missing, f"{env}: {signal} of all {len(SERVICES) - (signal == 'profiles')} services", f"missing {sorted(missing)}")
        order_trace(stack, env, now)

        # --- Labels, containers, browsers ----------------------------------------------------------------------------------------------
        _, r = stack["loki"](env, "/loki/api/v1/series", **{"match[]": '{service_name=~".+"}', "start": f"{now - WINDOW}000000000", "end": f"{now}000000000"})
        foreign = {s.get("namespace") for s in r["data"] if s.get("namespace") and not s["namespace"].startswith(env + "-")}
        check(not foreign, f"{env}: the tenant holds only logs of {env}-*", sorted(foreign))
        _, r = stack["loki"](env, "/loki/api/v1/query", query=f'sum(count_over_time({{service_name="everly-frontend", kind=~".+"}}[{WINDOW}s]))', time=now)
        check(bool(r["data"]["result"]), f"{env}: browser telemetry (Faro) arrived through /collect")
        _, r = stack["mimir"](env, "/prometheus/api/v1/query", query='count(count by (namespace) (container_memory_working_set_bytes))', time=now)
        value = int(r["data"]["result"][0]["value"][1]) if r["data"]["result"] else 0
        check(value >= len(SERVICES), f"{env}: container metrics of the service namespaces", f"{value} namespaces")

        # --- Tenants --------------------------------------------------------------------------------------------------------------------
        paths = {"mimir": ("/prometheus/api/v1/query", {"query": "count(target_info)"}), "loki": ("/loki/api/v1/labels", {}), "tempo": ("/api/search/tags", {})}
        for name, (path, query) in paths.items():
            check(stack[name](None, path, **query)[0] == 401, f"{env}: {name} refuses a request without a tenant")
        got = services_with(stack, other, now)
        check(not any(got[s] & set(SERVICES) for s in got), f"{env}: the stack holds nothing of tenant {other}", got)

        if env == "prod":
            _, r = stack["loki"]("platform", "/loki/api/v1/label/namespace/values", start=f"{now - WINDOW}000000000", end=f"{now}000000000")
            found = set(r.get("data") or [])
            expected = {"argocd", "kyverno", "istio-system", "gateway-system"}
            check(expected <= found, "platform: logs of the platform components", f"missing {sorted(expected - found)}")
            check(not any(n.startswith("dev-") for n in found), "platform: nothing of dev", sorted(found))
            _, r = stack["mimir"]("platform", "/prometheus/api/v1/query", query="count(count by (node) (node_memory_working_set_bytes))", time=now)
            value = int(r["data"]["result"][0]["value"][1]) if r["data"]["result"] else 0
            check(value == len(nodes), "platform: memory and CPU of every node", f"{value} of {len(nodes)}")

        # --- Data from before a rebuild ------------------------------------------------------------------------------------------------
        if a.before:
            age = int(a.before[:-1]) * {"m": 60, "h": 3600, "d": 86400}[a.before[-1]]
            got = services_with(stack, env, now - age, window=6 * 3600)
            for signal in ("metrics", "logs", "traces"):  # profiles do not survive a rebuild
                check(bool(got[signal] & set(SERVICES)), f"{env}: {signal} older than {a.before} are still there")
    finally:
        for backend in stack.values():
            backend.process.terminate()

print("all checks passed" if not failed else f"{failed} check(s) failed")
sys.exit(bool(failed))
