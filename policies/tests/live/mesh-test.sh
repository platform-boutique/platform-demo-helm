#!/usr/bin/env bash
# Multitenancy and mesh test of one environment, against the running cluster (INFRA-PLAN 5.12, DV-06 to DV-15):
#   ENV=dev policies/tests/live/mesh-test.sh          then ENV=stage, ENV=prod
# Needs cluster-admin (the current kubectl context) and python3. Takes about 3 minutes. Prints PASS/FAIL per case, exits 1 on any FAIL.
#
# It creates pods named mesh-test-* (our signed recommendation-service image: Python with grpcio), Services, a route and an access rule named
# mesh-test, one ExternalSecret mesh-test and, in dev, one network policy mesh-test. All are removed at the end, also after Ctrl-C.
#
# What a probe reports:
#   answer    the service answered (any gRPC status of its own)
#   denied    the waypoint refused it (PERMISSION_DENIED, "RBAC: access denied")
#   nothing   no connection: Cilium or ztunnel refused it. In the mesh a TCP connect always succeeds (ztunnel accepts it), so every probe
#             needs an application answer.
# Port 15008 is probed with a TLS handshake: it answers no plaintext gRPC, so a gRPC probe reports "nothing" with the wall wide open.
#
# Optional, for section 5: OWN_DB=host:5432, OTHER_DB=host:5432 and OTHER_CACHE=host:6379 (this and another environment's RDS and ElastiCache).
# The other environment must run on the other node pool (dev and stage: prod's; prod: dev's): a database admits its whole node pool.
set -u
ENV=${ENV:?set ENV=dev, stage or prod}
case $ENV in
  dev) OTHERS="stage prod"; POOL=nonprod ;;
  stage) OTHERS="dev prod"; POOL=nonprod ;;
  prod) OTHERS="dev stage"; POOL=prod ;;
  *) echo "ENV must be dev, stage or prod"; exit 2 ;;
esac
CHK=$ENV-checkout-service REC=$ENV-recommendation-service PAY=$ENV-payment-service WP=$ENV-waypoint
fails=0
ok()   { printf 'PASS  %s\n' "$1"; }
bad()  { printf 'FAIL  %s\n        %s\n' "$1" "$2"; fails=$((fails+1)); }
expect() { if [ "$2" = "$3" ]; then ok "$1"; else bad "$1" "expected '$2', got '$3'"; fi; }   # name wanted got
echo "context: $(kubectl config current-context), environment: $ENV"
IMG=$(kubectl -n "$REC" get deploy recommendation-service -o jsonpath='{.spec.template.spec.containers[0].image}') || exit 2

cleanup() {
  for ns in "$CHK" "$REC" "$PAY" default; do kubectl -n "$ns" delete pod -l mesh-test --wait=false --ignore-not-found; done
  kubectl -n "$REC" delete httproute,authorizationpolicy,service mesh-test --ignore-not-found
  kubectl -n "$PAY" delete service,ciliumnetworkpolicy mesh-test --ignore-not-found
  kubectl -n "$CHK" delete externalsecret mesh-test --ignore-not-found
} >/dev/null 2>&1
trap cleanup EXIT; trap 'exit 130' INT TERM
cleanup; sleep 3

read -r -d '' PROBE <<'PY'
import grpc, json, socket, ssl, sys, threading, time
from concurrent import futures
raw = lambda b: b
hits = {}
class Server(grpc.GenericRpcHandler):          # /test.T/Read and Write fail with UNAVAILABLE, Slow answers after 5 s, Hits = calls so far
    def service(self, d):
        name = d.method.rsplit("/", 1)[1]
        def call(req, ctx):
            if name == "Hits": return json.dumps(hits).encode()
            hits[name] = hits.get(name, 0) + 1
            if name == "Slow": time.sleep(5); return b""
            ctx.abort(grpc.StatusCode.UNAVAILABLE, "test")
        return grpc.unary_unary_rpc_method_handler(call, raw, raw)
srv = grpc.server(futures.ThreadPoolExecutor(20), handlers=[Server()]); srv.add_insecure_port("0.0.0.0:9000"); srv.start()
def rpc(addr, method="/grpc.health.v1.Health/Check"):
    with grpc.insecure_channel(addr) as ch:
        try: return "answer", ch.unary_unary(method, raw, raw)(b"", timeout=8).decode(errors="replace")
        except grpc.RpcError as e:
            c, d = e.code(), e.details() or ""
            if c == grpc.StatusCode.PERMISSION_DENIED and "RBAC" in d: return "denied", d
            if c in (grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED): return "nothing", "%s %s" % (c.name, d)
            return "answer", c.name
def tcp(kind, addr):
    host, port = addr.rsplit(":", 1)
    try:
        s = socket.create_connection((host, int(port)), timeout=6); s.settimeout(6)
        if kind == "tls":
            c = ssl.create_default_context(); c.check_hostname = False; c.verify_mode = ssl.CERT_NONE
            c.wrap_socket(s, server_hostname=host); return "answer", ""
        s.sendall({"pg": b"\x00\x00\x00\x08\x04\xd2\x16\x2f", "http": b"GET / HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n"}[kind])
        return ("answer" if s.recv(1) else "nothing"), ""
    except ssl.SSLError as e: return ("nothing" if "EOF" in str(e) else "answer"), str(e)
    except Exception as e: return "nothing", type(e).__name__
def behave(addr):
    for m in ("Read", "Write"): rpc(addr, "/test.T/" + m)
    t = time.time(); rpc(addr, "/test.T/Slow"); slow = time.time() - t
    got, hits_seen = rpc(addr, "/test.T/Hits")
    return got, json.dumps({"hits": json.loads(hits_seen), "slow": round(slow, 1)}) if got == "answer" else hits_seen
time.sleep(float(sys.argv[2]))
for name, kind, addr, want in json.loads(sys.argv[1]):
    got, detail = behave(addr) if kind == "behave" else rpc(addr) if kind == "rpc" else tcp(kind, addr)
    print("\t".join(("RESULT", name, want, got, detail.replace("\n", " ").replace("\t", " ")[:200])), flush=True)
print("DONE", flush=True)
time.sleep(1200)
PY

# start <pod> <namespace> <service: its label and ServiceAccount; "" outside the environments> <cases as JSON> [seconds to wait first]
start() {
  python3 -c '
import json, sys
name, ns, svc, cases, delay, img, probe, pool = sys.argv[1:]
port = {"tcpSocket": {"port": 9000}}
spec = {"automountServiceAccountToken": False, "restartPolicy": "Never", "terminationGracePeriodSeconds": 1,
        "securityContext": {"runAsNonRoot": True, "runAsUser": 10001, "seccompProfile": {"type": "RuntimeDefault"}},
        "containers": [{"name": "c", "image": img, "command": ["python", "-c", probe, cases, delay],
                        "resources": {"requests": {"cpu": "20m", "memory": "64Mi"}, "limits": {"memory": "160Mi"}},
                        "readinessProbe": port, "livenessProbe": dict(port, initialDelaySeconds=10),
                        "securityContext": {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True, "capabilities": {"drop": ["ALL"]}}}]}
labels = {"mesh-test": name}
if svc:   # the identity of the service; another instance label, so that its Service sends no traffic here
    spec["serviceAccountName"] = svc
    labels.update({"app.kubernetes.io/name": svc, "app.kubernetes.io/instance": "mesh-test"})
else:     # Kyverno places only pods of tenant namespaces
    spec["nodeSelector"] = {"platform.demo/pool": pool}
    spec["tolerations"] = [{"key": "platform.demo/pool", "operator": "Equal", "value": pool, "effect": "NoSchedule"}]
print(json.dumps({"apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "namespace": ns, "labels": labels}, "spec": spec}))
' "$1" "$2" "$3" "$4" "${5:-8}" "$IMG" "$PROBE" "$POOL" | kubectl apply -f - >/dev/null || bad "start $1 in $2" "see the error above"
}
results() { # <pod> <namespace>: wait until the probe is done, then compare
  local log="" name want got detail
  for _ in $(seq 100); do log=$(kubectl -n "$2" logs "$1" 2>&1); grep -q '^DONE' <<<"$log" && break; sleep 3; done
  grep -q '^DONE' <<<"$log" || bad "$1 finished" "$(tail -3 <<<"$log")"
  while IFS=$'\t' read -r _ name want got detail; do
    if [ "$name" = behave ]; then BEHAVE=$detail
    elif [ "$got" = "$want" ]; then ok "$name ($got)"
    else bad "$name" "expected $want, got $got: $detail"; fi
  done < <(grep '^RESULT' <<<"$log")
}
cases() { python3 -c 'import json,sys; print(json.dumps([l.rstrip("\n").split("|") for l in sys.stdin if l.strip()]))'; }  # name|kind|address|wanted
svc() { echo "$2.$1-$2.svc.cluster.local:$3"; }   # environment service port

echo "== 1. setup"
for a in "$ENV-rules" mesh-policies "$ENV-kafka"; do
  expect "Argo CD: $a" "Synced Healthy" "$(kubectl -n argocd get application "$a" -o jsonpath='{.status.sync.status} {.status.health.status}')"
done
expect "waypoint ready" True "$(kubectl -n "$WP" get gateway waypoint -o jsonpath='{.status.conditions[?(@.type=="Programmed")].status}')"
expect "strict mutual TLS for the whole mesh" STRICT "$(kubectl -n istio-system get peerauthentication default -o jsonpath='{.spec.mtls.mode}')"
expect "routes that are not accepted" "" "$(kubectl get httproute -A -o json | python3 -c '
import json, sys
for r in json.load(sys.stdin)["items"]:
    if not r["metadata"]["namespace"].startswith(sys.argv[1] + "-"): continue
    c = [x for p in r.get("status", {}).get("parents", []) for x in p["conditions"] if x["type"] in ("Accepted", "ResolvedRefs")]
    if not c or any(x["status"] != "True" for x in c): print(r["metadata"]["namespace"] + "/" + r["metadata"]["name"])' "$ENV")"
expect "pods that are not in the mesh" "" "$(kubectl get pods -A --field-selector=status.phase=Running -o json | python3 -c '
import json, sys
env = sys.argv[1] + "-"
for p in json.load(sys.stdin)["items"]:
    m = p["metadata"]; ns = m["namespace"]
    if ns.startswith(env) and ns not in (env + "waypoint", env + "gateway", env + "monitoring") \
       and m.get("annotations", {}).get("ambient.istio.io/redirection") != "enabled": print(ns + "/" + m["name"])' "$ENV")"

echo "== 2. who may call whom"
PAYIP=$(kubectl -n "$PAY" get pod -l app.kubernetes.io/name=payment-service --field-selector=status.phase=Running -o jsonpath='{.items[0].status.podIP}')
WPIP=$(kubectl -n "$WP" get pod -l gateway.networking.k8s.io/gateway-name=waypoint -o jsonpath='{.items[0].status.podIP}')
KAFKA=shop-kafka-brokers.$ENV-kafka.svc.cluster.local
# A second Service in front of payment's pods, without an access rule: must be closed for everyone. And a test server with its own rule and route.
kubectl apply -f - >/dev/null <<YAML
apiVersion: v1
kind: Service
metadata: { name: mesh-test, namespace: $PAY }
spec: { selector: { app.kubernetes.io/name: payment-service }, ports: [{ name: grpc, port: 50051, appProtocol: grpc }] }
---
apiVersion: v1
kind: Service
metadata: { name: mesh-test, namespace: $REC }
spec: { selector: { mesh-test: mesh-test-server }, ports: [{ name: grpc, port: 9000, appProtocol: grpc }] }
---
apiVersion: security.istio.io/v1
kind: AuthorizationPolicy
metadata: { name: mesh-test, namespace: $REC }
spec:
  targetRefs: [{ group: "", kind: Service, name: mesh-test }]
  rules: [{ from: [{ source: { principals: [cluster.local/ns/$CHK/sa/checkout-service] } }] }]
---
apiVersion: gateway.networking.k8s.io/v1
kind: HTTPRoute
metadata: { name: mesh-test, namespace: $REC }
spec:
  parentRefs: [{ group: "", kind: Service, name: mesh-test, port: 9000 }]
  rules:
    - matches: [{ path: { type: Exact, value: /test.T/Read } }]
      timeouts: { request: 3s }
      retry: { attempts: 1, backoff: 25ms }
      backendRefs: [{ name: mesh-test, port: 9000 }]
    - matches: [{ path: { type: Exact, value: /test.T/Slow } }]
      timeouts: { request: 1s }
      backendRefs: [{ name: mesh-test, port: 9000 }]
    - backendRefs: [{ name: mesh-test, port: 9000 }]
YAML
start mesh-test-server "$REC" recommendation-service '[]' 0
kubectl -n "$REC" wait pod/mesh-test-server --for=condition=Ready --timeout=120s >/dev/null || bad "test server ready" "kubectl -n $REC describe pod mesh-test-server"

LIST="checkout calls payment|rpc|$(svc "$ENV" payment-service 50051)|answer
checkout calls cart|rpc|$(svc "$ENV" cart-service 7070)|answer
checkout may not call user-service|rpc|$(svc "$ENV" user-service 8086)|denied
the waypoint cannot be skipped: checkout to payment by pod address|rpc|$PAYIP:50051|nothing
a second Service in front of payment is closed|rpc|mesh-test.$PAY.svc.cluster.local:50051|denied
checkout reaches the client port of Kafka|tls|$KAFKA:9093|answer
checkout does not reach the controller port of Kafka|tls|$KAFKA:9090|nothing
checkout does not reach the replication port of Kafka|tls|$KAFKA:9091|nothing
checkout does not reach the agent port of Kafka|tls|$KAFKA:8443|nothing
behave|behave|mesh-test.$REC.svc.cluster.local:9000|answer
"
# "nothing" proves something only if there is a pod to refuse it
running() { [ -n "$(kubectl -n "$1" get pod -l "$2" --field-selector=status.phase=Running -o name 2>/dev/null)" ]; }
for o in $OTHERS; do
  ip=$(kubectl -n "$o-payment-service" get pod -l app.kubernetes.io/name=payment-service --field-selector=status.phase=Running -o jsonpath='{.items[0].status.podIP}' 2>/dev/null)
  # without a running target "nothing" would prove nothing
  [ -n "$ip" ] || { echo "SKIP  $ENV -> $o: the shop of $o is not running"; continue; }
  gw=$([ "$o" = prod ] && echo prod-istio.prod-gateway || echo other-istio.gateway-system)
  LIST+="$ENV cannot call payment of $o|rpc|$(svc "$o" payment-service 50051)|nothing
$ENV cannot call a pod of $o|rpc|$ip:50051|nothing
$ENV cannot use the waypoint of $o|tls|waypoint.$o-waypoint.svc.cluster.local:15008|nothing
"
  if running "$o-kafka" strimzi.io/name=shop-kafka; then LIST+="$ENV cannot reach Kafka of $o|tls|shop-kafka-brokers.$o-kafka.svc.cluster.local:9093|nothing
"; else echo "SKIP  $ENV -> $o: Kafka of $o is not running"; fi
  if running "${gw#*.}" "gateway.networking.k8s.io/gateway-name=${gw%-istio.*}"; then LIST+="$ENV cannot reach the gateway of $o from inside|http|$gw.svc.cluster.local:80|nothing
"; else echo "SKIP  $ENV -> $o: the gateway of $o is not running"; fi
done
start mesh-test-checkout "$CHK" checkout-service "$(cases <<<"$LIST")" 15
start mesh-test-rec "$REC" recommendation-service "$(cases <<<"recommendation calls the catalog|rpc|$(svc "$ENV" product-catalog-service 3550)|answer
recommendation may not call payment|rpc|$(svc "$ENV" payment-service 50051)|denied
recommendation may not call checkout|rpc|$(svc "$ENV" checkout-service 5050)|denied
recommendation may not call cart|rpc|$(svc "$ENV" cart-service 7070)|denied
recommendation does not reach Kafka at all|tls|$KAFKA:9093|nothing")" 15
start mesh-test-outside default "" "$(cases <<<"a pod outside the environments cannot call payment|rpc|$(svc "$ENV" payment-service 50051)|nothing
a pod outside the environments cannot call the waypoint|tls|$WPIP:15008|nothing")" 15
BEHAVE=""
results mesh-test-checkout "$CHK"; results mesh-test-rec "$REC"; results mesh-test-outside default

echo "== 3. timeouts and retries (DV-09)"
measured() { python3 -c '
import json, sys
d = json.loads(sys.argv[1])
print(d["hits"].get(sys.argv[2], 0) if sys.argv[2] != "slow" else "cut" if 0.8 < d["slow"] < 2.5 else d["slow"])' "$BEHAVE" "$1" 2>/dev/null || echo "no result: $BEHAVE"; }
expect "a failing read reaches the server twice (one retry)" 2   "$(measured Read)"
expect "a failing write reaches the server once (no retry)"  1   "$(measured Write)"
expect "a slow call is cut after its timeout of 1 s"         cut "$(measured slow)"

if [ "$ENV" = dev ]; then
  echo "== 4. unencrypted traffic is refused even when the network wall is open (dev only)"
  kubectl apply -f - >/dev/null <<YAML
apiVersion: cilium.io/v2
kind: CiliumNetworkPolicy
metadata: { name: mesh-test, namespace: $PAY }
spec:
  endpointSelector: { matchLabels: { app.kubernetes.io/name: payment-service } }
  ingress: [{ fromEndpoints: [{ matchLabels: { "k8s:io.kubernetes.pod.namespace": default } }] }]
YAML
  since=$SECONDS   # the log check below must not be satisfied by the refusal of an earlier run
  start mesh-test-plain default "" "$(cases <<<"plain gRPC straight to a payment pod|rpc|$PAYIP:50051|nothing")" 15
  results mesh-test-plain default
  expect "it arrived and ztunnel refused it (log of ztunnel)" yes \
    "$(kubectl -n istio-system logs -l app=ztunnel --tail=-1 --since=$((SECONDS-since))s 2>/dev/null | grep -F "dst.addr=$PAYIP:50051 " | grep -qiE 'error|denied|rejected' && echo yes || echo no)"
fi

echo "== 5. data of other environments"
if [ -n "${OTHER_DB:-}${OTHER_CACHE:-}" ]; then
  LIST=""
  [ -n "${OTHER_DB:-}" ]    && LIST+="database of another environment|pg|$OTHER_DB|nothing
"
  [ -n "${OTHER_CACHE:-}" ] && LIST+="cache of another environment|tls|$OTHER_CACHE|nothing
"
  # Twice: from a service (network walls), and from a pod without walls on this environment's nodes (only the AWS security group is left).
  start mesh-test-walls "$PAY" payment-service "$(cases <<<"$LIST" | sed 's/\["/["walls: /g')"
  [ -n "${OWN_DB:-}" ] && LIST+="control, the own database answers|pg|$OWN_DB|answer
"
  start mesh-test-sg default "" "$(cases <<<"$LIST" | sed 's/\["/["security group: /g')"
  results mesh-test-walls "$PAY"; results mesh-test-sg default
else echo "SKIP  databases and caches: set OWN_DB, OTHER_DB and OTHER_CACHE"; fi
O=$([ "$ENV" = prod ] && echo dev || echo prod)
kubectl apply -f - >/dev/null <<YAML
apiVersion: external-secrets.io/v1
kind: ExternalSecret
metadata: { name: mesh-test, namespace: $CHK }
spec:
  refreshInterval: 1h
  secretStoreRef: { kind: ClusterSecretStore, name: aws-parameter-store-$ENV }
  target: { name: mesh-test }
  data: [{ secretKey: x, remoteRef: { key: /platform-demo/$O/isolation-test/does-not-exist } }]
YAML
sleep 10
WHY=$(kubectl -n "$CHK" get events --field-selector involvedObject.name=mesh-test -o jsonpath='{.items[*].message}'; kubectl -n "$CHK" get externalsecret mesh-test -o jsonpath='{.status.conditions[*].message}')
expect "IAM refuses $ENV a parameter of $O" yes "$(grep -q AccessDenied <<<"$WHY" && echo yes || echo "no: $WHY")"

echo "== 6. access roles"
can() { kubectl auth can-i "$2" "$3" ${4:+--subresource=$4} -n "$PAY" --as=mesh-test --as-group="platform-boutique:$1" --as-group=system:authenticated 2>/dev/null; }
expect "developer: shell"         "$([ "$ENV" = dev ] && echo yes || echo no)" "$(can developer create pods exec)"
expect "developer: read Secrets"  no "$(can developer get secrets)"
[ "$ENV" = prod ] && expect "developer: change a deployment" no "$(can developer patch deployments.apps)"
for r in developer operator viewer; do
  for k in authorizationpolicies.security.istio.io ciliumnetworkpolicies.cilium.io httproutes.gateway.networking.k8s.io; do
    expect "$r: create ${k%%.*}" no "$(can $r create $k)"
  done
done

if [ "$ENV" = prod ]; then
  echo "== 7. prod: one replica per zone"
  zones() { # namespace labels
    kubectl -n "$1" get pod -l "$2" --field-selector=status.phase=Running -o jsonpath='{range .items[*]}{.spec.nodeName}{"\n"}{end}' | sort -u |
      while read -r n; do kubectl get node "$n" -o jsonpath='{.metadata.labels.topology\.kubernetes\.io/zone}{"\n"}'; done | sort -u | grep -c .
  }
  expect "waypoint: zones" 3 "$(zones prod-waypoint gateway.networking.k8s.io/gateway-name=waypoint)"
  expect "gateway: zones"  3 "$(zones prod-gateway gateway.networking.k8s.io/gateway-name=prod)"
  for s in frontend checkout-service payment-service; do
    expect "$s: zones" 3 "$(zones "prod-$s" "app.kubernetes.io/name=$s,app.kubernetes.io/instance=$s")"
  done
  expect "waypoint: disruption budget" 1 "$(kubectl -n prod-waypoint get pdb -o jsonpath='{.items[0].spec.maxUnavailable}')"
  expect "gateway: disruption budget"  1 "$(kubectl -n prod-gateway get pdb -o jsonpath='{.items[0].spec.maxUnavailable}')"
  expect "waypoint: priority class" prod-high "$(kubectl -n prod-waypoint get pod -o jsonpath='{.items[0].spec.priorityClassName}')"
fi

echo
[ "$fails" -eq 0 ] && echo "$ENV: all cases passed" || echo "$ENV: $fails case(s) FAILED"
exit $((fails>0))
