#!/usr/bin/env bash
# Live tests against a cluster that runs the policies (server-side dry-runs and impersonated requests). Complements the offline tests
# (policies/tests), which cannot see the real admission request (user, subresource) or the signature check. Run it after changing a
# policy:   policies/tests/live/adversarial.sh              dev, stage and prod, one after the other
#           ENV=stage policies/tests/live/adversarial.sh    one environment
# Needs cluster-admin. Prints PASS/FAIL per case and exits 1 on any FAIL. It creates, and removes again: a role for the made-up user
# mallory, a probe pod in `default`, and the break-glass annotation on one checkout-service pod. It runs `true` in that pod.
set -u
if [ -z "${ENV:-}" ]; then
  rc=0; for e in dev stage prod; do echo "######## $e"; ENV=$e bash "$0" || rc=1; echo; done; exit $rc
fi
NS=$ENV-checkout-service   # where most cases are tried
case $ENV in prod) HOST=shop.platform-demo.click ;; *) HOST=$ENV.shop.platform-demo.click ;; esac
FE_NS=$ENV-frontend; DB_NS=$ENV-product-catalog-service; CART_NS=$ENV-cart-service
fails=0
GOOD=$(kubectl -n "$NS" get deploy checkout-service -o jsonpath='{.spec.template.spec.containers[0].image}')
DBIMG=$(kubectl -n "$DB_NS" get sts product-catalog-db -o jsonpath='{.spec.template.spec.containers[0].image}' 2>/dev/null)   # empty: no in-cluster database
VERIFY=$(kubectl get ivpol pd-verify-images -o jsonpath='{.spec.validationActions[0]}' 2>/dev/null)

chk() { # name expected(deny|allow) output [policy or phrase the denial must come from; a|b when either may answer]
  local verdict=allow
  grep -qiE "denied the request|forbidden|is blocked|may not " <<<"$3" && verdict=deny
  if [ "$verdict" = "$2" ] && { [ "$2" = allow ] || [ -z "${4:-}" ] || grep -qE -- "$4" <<<"$3"; }; then
    printf 'PASS  %-62s %s\n' "$1" "$(grep -oE 'Policy [a-z-]+ failed: .{0,60}|may not [a-z]+ [a-z]+|is blocked|violates PodSecurity.{0,30}' <<<"$3" | head -1)"
  else
    printf 'FAIL  %-62s expected %s%s, got: %s\n' "$1" "$2" "${4:+ by $4}" "$(head -c 240 <<<"$3")"; fails=$((fails+1))
  fi
}
same() { # name expected got
  if [ "$3" = "$2" ]; then
    printf 'PASS  %-62s %s\n' "$1" "$3"
  else
    printf 'FAIL  %-62s expected %s, got: %s\n' "$1" "$2" "$(head -c 240 <<<"$3")"; fails=$((fails+1))
  fi
}
pod() { # name label serviceaccount image
cat <<EOF
apiVersion: v1
kind: Pod
metadata: { name: $1, namespace: ${PNS:-$NS}, labels: { app.kubernetes.io/name: $2 } }
spec:
  serviceAccountName: $3
  automountServiceAccountToken: false
  securityContext: { runAsNonRoot: true, runAsUser: 100, seccompProfile: { type: RuntimeDefault } }
  containers:
    - name: c
      image: "$4"
      resources: { requests: { cpu: 10m, memory: 16Mi }, limits: { memory: 32Mi } }
      readinessProbe: { tcpSocket: { port: 8080 } }
      livenessProbe: { tcpSocket: { port: 8080 } }
      securityContext: { allowPrivilegeEscalation: false, readOnlyRootFilesystem: true, capabilities: { drop: [ALL] } }
EOF
}
dry() { kubectl apply --dry-run=server -f - 2>&1; }
DIG=sha256:0000000000000000000000000000000000000000000000000000000000000000

echo "== pod identity (Cilium identity is label-derived)"
chk "compliant pod with the right identity"                     allow "$(pod t1 checkout-service checkout-service "$GOOD" | dry)"
chk "stolen label (frontend), default ServiceAccount"           deny  "$(pod t2 frontend default "$GOOD" | dry)" "pd-pod-identity"
chk "stolen label (frontend), another workload's ServiceAccount" deny "$(pod t3 frontend checkout-service "$GOOD" | dry)" "pd-pod-identity"
chk "unknown app name 'miner'"                                  deny  "$(pod t4 miner default "$GOOD" | dry)" "pd-pod-identity"
FE=$(kubectl -n "$FE_NS" get pod -l app.kubernetes.io/name=frontend -o name | head -1)
chk "relabel a running frontend pod as checkout-service"        deny  "$(kubectl -n "$FE_NS" label "$FE" app.kubernetes.io/name=checkout-service --overwrite --dry-run=server 2>&1)" "pd-pod-identity"

echo "== image sources and signatures"
chk "foreign registry"                                          deny  "$(pod t5 checkout-service checkout-service "evil.io/x/miner@$DIG" | dry)" "pd-image-source"
chk "other Docker Hub repository"                               deny  "$(pod t6 checkout-service checkout-service "someone/else@$DIG" | dry)" "pd-image-source"
chk "tag instead of digest"                                     deny  "$(pod t7 checkout-service checkout-service "busybox:1.37.0" | dry)" "pd-image-source"
if [ -n "$DBIMG" ]; then
  chk "our unsigned DB image under the wrong identity"            "$([ "$VERIFY" = Deny ] && echo deny || echo allow)" "$(pod t8 checkout-service checkout-service "$DBIMG" | dry)" "$([ "$VERIFY" = Deny ] && echo pd-verify-images)"
  chk "our unsigned DB image under its own identity (exception)"  allow "$(PNS=$DB_NS pod t9 product-catalog-db product-catalog-db "$DBIMG" | dry)"
else
  echo "SKIP  unsigned DB image cases: $ENV has no in-cluster database"
fi
[ "$VERIFY" = Deny ] || echo "NOTE  pd-verify-images is $VERIFY here: unsigned-image cases only warn (see policies/README.md, Docker Hub rate limit)"

echo "== pod hardening"
chk "container without probes"                                  deny  "$(pod t10 checkout-service checkout-service "$GOOD" | sed '/Probe:/d' | dry)" "pd-require-probes"
chk "writable root filesystem"                                  deny  "$(pod t11 checkout-service checkout-service "$GOOD" | sed 's/readOnlyRootFilesystem: true/readOnlyRootFilesystem: false/' | dry)" "pd-readonly-rootfs"
chk "API token mounted"                                         deny  "$(pod t12 checkout-service checkout-service "$GOOD" | sed 's/automountServiceAccountToken: false/automountServiceAccountToken: true/' | dry)" "pd-service-account"
chk "privileged container (Pod Security + Kyverno)"             deny  "$(pod t13 checkout-service checkout-service "$GOOD" | sed 's/allowPrivilegeEscalation: false/privileged: true/' | dry)" "PodSecurity"
chk "no resources declared (LimitRange fills the defaults)"     allow "$(pod t14 checkout-service checkout-service "$GOOD" | sed '/resources:/d' | dry)"

echo "== exposure and network policy"
chk "Service type NodePort"                                     deny  "$(kubectl -n "$NS" create service nodeport np --tcp=80:80 --dry-run=server 2>&1)" "pd-restrict-service-types"
# two policies refuse these two; the API server reports whichever answers first
chk "Service type LoadBalancer"                                 deny  "$(kubectl -n "$NS" create service loadbalancer lb --tcp=80:80 --dry-run=server 2>&1)" "pd-no-loadbalancer-services|pd-restrict-service-types"
chk "Service type LoadBalancer in a gateway namespace"          deny  "$(kubectl -n gateway-system create service loadbalancer lb --tcp=80:80 --dry-run=server 2>&1)" "pd-no-loadbalancer-services"
route() { cat <<EOF
apiVersion: gateway.networking.k8s.io/v1
kind: HTTPRoute
metadata: { name: r, namespace: $NS }
spec:
  parentRefs: [{ name: other, namespace: gateway-system }]
  hostnames: [$1]
  rules: [{ backendRefs: [{ name: frontend, port: 80 }] }]
EOF
}
chk "HTTPRoute for a foreign host"                              deny  "$(route bank.example.com | dry)" "pd-restrict-route-hostnames|pd-environment-hosts"
chk "HTTPRoute for the environment's own host"                  allow "$(route "$HOST" | dry)"
chk "HTTPRoute for another host of our domain"                  deny  "$(route shop2.platform-demo.click | dry)" "pd-environment-hosts"
cnp() { printf 'apiVersion: cilium.io/v2\nkind: CiliumNetworkPolicy\nmetadata: { name: open-up, namespace: %s }\nspec: { endpointSelector: {}, ingress: [{ fromEntities: [world] }] }\n' "$1"; }
CNP_NS="$NS $ENV-kafka strimzi-system"
for n in $CNP_NS; do
  kubectl -n "$n" create role pd-test-cnp --verb='*' --resource=ciliumnetworkpolicies.cilium.io >/dev/null 2>&1
  kubectl -n "$n" create rolebinding pd-test-cnp --role=pd-test-cnp --user=mallory >/dev/null 2>&1
done
sleep 2
for n in $CNP_NS; do
  chk "allow-all CiliumNetworkPolicy by a non-admin, $n" deny "$(cnp "$n" | kubectl --as=mallory --as-group=system:authenticated apply --dry-run=server -f - 2>&1)" "pd-protect-network-policy"
done
chk "cluster admin creates a CiliumNetworkPolicy"               allow "$(cnp "$NS" | kubectl apply --dry-run=server -f - 2>&1)"
chk "Argo CD writes network policy in strimzi-system"           allow "$(cnp strimzi-system | kubectl --as=system:serviceaccount:argocd:argocd-application-controller apply --dry-run=server -f - 2>&1)"
for n in $CNP_NS; do kubectl -n "$n" delete rolebinding pd-test-cnp >/dev/null 2>&1; kubectl -n "$n" delete role pd-test-cnp >/dev/null 2>&1; done

echo "== mesh and secret stores"
chk "pod opting out of the mesh"                                deny  "$(pod m1 checkout-service checkout-service "$GOOD" | sed 's/labels: { /labels: { istio.io\/dataplane-mode: none, /' | dry)" "pd-mesh-no-opt-out"
chk "namespace leaving the mesh"                                deny  "$(kubectl label ns "$NS" istio.io/dataplane-mode- --dry-run=server 2>&1)" "pd-mesh-namespace"
chk "permissive mutual TLS"                                     deny  "$(dry <<<"{\"apiVersion\":\"security.istio.io/v1\",\"kind\":\"PeerAuthentication\",\"metadata\":{\"name\":\"p\",\"namespace\":\"$NS\"},\"spec\":{\"mtls\":{\"mode\":\"PERMISSIVE\"}}}")" "pd-no-permissive-mtls"
OTHER=$([ "$ENV" = prod ] && echo dev || echo prod)
chk "ExternalSecret naming another tenant's store"              deny  "$(dry <<<"{\"apiVersion\":\"external-secrets.io/v1\",\"kind\":\"ExternalSecret\",\"metadata\":{\"name\":\"s\",\"namespace\":\"$NS\"},\"spec\":{\"secretStoreRef\":{\"kind\":\"ClusterSecretStore\",\"name\":\"aws-parameter-store-$OTHER\"},\"target\":{\"name\":\"s\"}}}")" "pd-secret-store"

echo "== namespaces"
chk "workload namespace without Pod Security 'restricted'"      deny  "$(kubectl apply --dry-run=server -f - 2>&1 <<<'{"apiVersion":"v1","kind":"Namespace","metadata":{"name":"sneaky","labels":{"platform.demo/profile":"workload"}}}')" "pd-namespace-pod-security"
chk "remove the Pod Security label from $NS"                    deny  "$(kubectl label ns "$NS" pod-security.kubernetes.io/enforce- --dry-run=server 2>&1)" "pd-namespace-pod-security"
chk "ordinary label change on argocd (must stay possible)"      allow "$(kubectl label ns argocd pd-test=1 --overwrite --dry-run=server 2>&1)"

echo "== node placement (mutation and validation by namespace label platform.demo/tenant)"
PL=$(pod pl1 checkout-service checkout-service "$GOOD" | kubectl apply --dry-run=server -o yaml -f - 2>&1)  # server-side dry-run echoes the mutated pod
same "pod gets its tenant's node pool and a priority class"     ok "$(grep -q 'platform.demo/pool: ' <<<"$PL" && grep -q 'priorityClassName: ' <<<"$PL" && echo ok || echo "$PL")"
chk "toleration of everything (operator Exists, no key)"        deny  "$(pod pl2 checkout-service checkout-service "$GOOD" | sed 's/^spec:$/spec:\n  tolerations: [{ operator: Exists }]/' | dry)" "pd-placement"
chk "spec.nodeName (skips the scheduler and the taints)"        deny  "$(pod pl3 checkout-service checkout-service "$GOOD" | sed 's/^spec:$/spec:\n  nodeName: ip-10-0-0-1.ec2.internal/' | dry)" "pd-placement"
chk "priority class of the platform (system-cluster-critical)"  deny  "$(pod pl4 checkout-service checkout-service "$GOOD" | sed 's/^spec:$/spec:\n  priorityClassName: system-cluster-critical/' | dry)" "pd-placement"

echo "== break-glass (exec / attach / debug), on a running pod"
POD=$(kubectl -n "$NS" get pod -l app.kubernetes.io/name=checkout-service -o name | head -1)
CONTAINER=$(kubectl -n "$NS" get "$POD" -o jsonpath='{.spec.containers[0].name}')
# developers get a shell in dev (values breakGlass.execTenants): exec needs no annotation there; debug containers do everywhere
if [ "$ENV" = dev ]; then SHELL_VERDICT=allow; SHELL_BY=; else SHELL_VERDICT=deny; SHELL_BY=pd-no-exec-without-break-glass; fi
chk "kubectl exec without the annotation"                       "$SHELL_VERDICT" "$(kubectl -n "$NS" exec "$POD" -- true 2>&1)" "$SHELL_BY"
chk "annotate the running pod platform.demo/break-glass=true"   allow "$(kubectl -n "$NS" annotate "$POD" platform.demo/break-glass=true --overwrite 2>&1)"
chk "kubectl exec WITH platform.demo/break-glass=true"          allow "$(kubectl -n "$NS" exec "$POD" -- true 2>&1)"
chk "remove the annotation from the running pod"                allow "$(kubectl -n "$NS" annotate "$POD" platform.demo/break-glass- 2>&1)"
chk "kubectl exec after the annotation is removed"              "$SHELL_VERDICT" "$(kubectl -n "$NS" exec "$POD" -- true 2>&1)" "$SHELL_BY"
chk "kubectl debug (ephemeral container)"                       deny  "$(kubectl -n "$NS" debug "$POD" --image=busybox --target="$CONTAINER" --profile=restricted 2>&1 | head -5)" "pd-no-exec-without-break-glass"

echo "== who may exec (access roles of cluster-bootstrap): developer in dev only"
AS_DEVELOPER="--as=pd-test-user --as-group=platform-boutique:developer --as-group=system:authenticated"
cani() { kubectl -n "$NS" auth can-i create pods --subresource=exec --as=pd-test-user --as-group="platform-boutique:$1" --as-group=system:authenticated 2>/dev/null | awk 'NR==1 {print $1}'; }
same "developer may exec here"                                  "$([ "$ENV" = dev ] && echo yes || echo no)" "$(cani developer)"
same "operator may not exec"                                    no "$(cani operator)"
same "viewer may not exec"                                      no "$(cani viewer)"
# RBAC and the guardrail together; $AS_DEVELOPER is meant to split into the three flags
chk "developer runs kubectl exec without the annotation"        "$([ "$ENV" = dev ] && echo allow || echo deny)" "$(kubectl -n "$NS" $AS_DEVELOPER exec "$POD" -- true 2>&1)"

echo "== Argo CD's server is closed to other pods"
# A real pod in `default`: outside the mesh and without egress rules of its own, so only the ingress rules of argocd can stop it. The
# Kubernetes API is the control: it shows the probe can open a connection at all.
APIIP=$(kubectl -n default get svc kubernetes -o jsonpath='{.spec.clusterIP}')
ARGOIP=$(kubectl -n argocd get svc argocd-server -o jsonpath='{.spec.clusterIP}')
kubectl -n default delete pod pd-test-probe --ignore-not-found >/dev/null 2>&1
kubectl -n default run pd-test-probe --restart=Never \
  --image=busybox:1.37.0@sha256:bdf57e528e45e4433820e045b29b4597825a1c9e38353532d90a01445013f82e \
  --overrides='{"spec":{"automountServiceAccountToken":false,"tolerations":[{"operator":"Exists"}]}}' \
  --command -- sh -c 'r() { [ -n "$1" ] || { echo no-address; return; }; nc -z -w 5 "$1" 443 && echo open || echo closed; }; echo "api=$(r "$0") argocd=$(r "$1")"' \
  "$APIIP" "$ARGOIP" >/dev/null 2>&1
kubectl -n default wait --for=jsonpath='{.status.phase}'=Succeeded pod/pd-test-probe --timeout=180s >/dev/null 2>&1
same "a pod in default reaches the API but not argocd-server"   "api=open argocd=closed" "$(kubectl -n default logs pd-test-probe 2>&1)"
kubectl -n default delete pod pd-test-probe --wait=false >/dev/null 2>&1

echo; [ "$fails" -eq 0 ] && echo "all cases passed" || echo "$fails case(s) FAILED"
exit $((fails>0))
