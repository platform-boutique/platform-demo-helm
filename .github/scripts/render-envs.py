#!/usr/bin/env python3
"""Render everything Argo CD deploys exactly like Argo CD does, and check that the wiring between the lists is complete.

usage: render-envs.py <output-dir>     (run from the repository root, after `helm dependency build`)

Two kinds of things are rendered (see gitops/layers/*/applicationset-*.yaml):

  the shop       envs/<env>/workloads.yaml  ->  value files envs/common.yaml + envs/<env>/common.yaml + envs/<env>/values/<app>.yaml
                 output: <output-dir>/env-<env>-<app>.yaml          (Argo CD Application <env>-<app>)
  the platform   clusters/<cluster>/addons.yaml  ->  value file clusters/<cluster>/values/<app>.yaml
                 plus the single-chart Applications of the layers that are not list entries (cluster-bootstrap,
                 platform-network-policies, istiod, karpenter-nodes)
                 output: <output-dir>/cluster-<cluster>-<app>.yaml  (Argo CD Application <app>)

It also fails (with ::error:: lines) when
  - a gateway of platform-gateway lacks the NodePort options, a fixed node port or its TargetGroupBinding, or a route names an unknown gateway;
  - an environment has no envs/<env>/common.yaml (its sizing), or a listed chart directory does not exist, or an environment's app name differs from its chart directory name
    (the promotion workflows rely on  <app> == chart directory == envs/<env>/values/<app>.yaml);
  - a service image is not set as image.tag + image.digest (sha256:<64 hex>) in envs/<env>/values/<app>.yaml;
  - two environments share a namespace, or two Argo CD Applications would get the same name;
  - a shop namespace is missing from cluster-bootstrap, policies (scopes.workload), external-secrets-config (allowedNamespaces,
    shop.environments), the AppProjects (workloads, platform, secrets) or the gateway routes, or carries different labels than
    the other shop namespaces. A namespace missing from one of those lists would silently get no policy / no secret / no route;
  - Kafka (add-ons of the chart strimzi-kafka and the Strimzi operator Application) is not wired completely: a namespace it writes to
    is missing from allowedNamespaces of external-secrets-config or from the AppProject `platform`, the operator does not watch exactly
    the Kafka namespaces, or the brokers are placed on another node pool or priority class than the tenant of their namespace gets.
"""
import glob
import os
import re
import subprocess
import sys

import yaml

OWN_IMAGE_PREFIX = "mladenovskistefan/"
UNSIGNED_OWN_IMAGES = {"product-catalog-db"}  # hand-built, no promotion of its own (see .github/workflows/ci.yaml)

out = sys.argv[1]
os.makedirs(out, exist_ok=True)
failures = 0
rendered = 0


def error(msg):
    global failures
    print(f"::error::{msg}")
    failures += 1


def load(path):
    with open(path) as f:
        return yaml.safe_load(f)


def deep_merge(base, over):
    """Helm's rule: maps merge, everything else (lists included) is replaced."""
    if isinstance(base, dict) and isinstance(over, dict):
        merged = dict(base)
        for k, v in over.items():
            merged[k] = deep_merge(base[k], v) if k in base else v
        return merged
    return over


def chart_values(chart, cluster="main"):
    """Chart defaults overlaid with the cluster's value file for an add-on / cluster chart."""
    values = load(f"{chart}/values.yaml") or {}
    vf = f"clusters/{cluster}/values/{chart}.yaml"
    if os.path.exists(vf):
        values = deep_merge(values, load(vf) or {})
    return values


def helm_template(app, chart, namespace, value_files, target, label):
    global rendered
    cmd = ["helm", "template", app, chart, "-n", namespace]
    for vf in value_files:
        if os.path.exists(vf):
            cmd += ["-f", vf]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        error(f"helm template failed for {label}:\n{result.stderr}")
        return
    with open(os.path.join(out, target), "w") as f:
        f.write(result.stdout)
    rendered += 1


# ─── the shop: envs/<env>/workloads.yaml ─────────────────────────────────────────────────────────────────────────────
env_namespaces = {}  # env -> {namespace: [apps]}
shop_names = set()
for env_dir in sorted(glob.glob("envs/*/")):
    env = os.path.basename(env_dir.rstrip("/"))
    path = os.path.join(env_dir, "workloads.yaml")
    if not os.path.exists(path):
        continue
    if not os.path.exists(f"envs/{env}/common.yaml"):
        error(f"envs/{env}/common.yaml is missing: without it the environment would silently get the charts' HA defaults")
    for entry in load(path) or []:
        app, chart, namespace = entry["app"], entry["chart"], entry["namespace"]
        env_namespaces.setdefault(env, {}).setdefault(namespace, []).append(app)
        shop_names.add(f"{env}-{app}")
        if app != chart:
            error(f"{path}: app '{app}' must equal its chart directory '{chart}' (envs/{env}/values/{app}.yaml is found by that name)")
        if not os.path.isfile(f"{chart}/Chart.yaml"):
            error(f"{path}: chart directory '{chart}' for app '{app}' does not exist")
            continue
        value_file = f"envs/{env}/values/{app}.yaml"
        helm_template(app, chart, namespace, ["envs/common.yaml", f"envs/{env}/common.yaml", value_file], f"env-{env}-{app}.yaml", f"{env}/{app}")

        # Contract with the promotion workflows: our own service images are set as image.tag + image.digest in the app's env file.
        defaults = (load(f"{chart}/values.yaml") or {}).get("image", {})
        repo = defaults.get("repository", "")
        if repo.startswith(OWN_IMAGE_PREFIX) and app not in UNSIGNED_OWN_IMAGES:
            image = ((load(value_file) if os.path.exists(value_file) else None) or {}).get("image") or {}
            if not image.get("tag"):
                error(f"{value_file}: image.tag is not set")
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", str(image.get("digest", ""))):
                error(f"{value_file}: image.digest must be sha256:<64 hex digits>")

# Environments must not share a namespace: that would break the isolation between them.
seen = {}
for env, namespaces in env_namespaces.items():
    for ns in namespaces:
        if ns in seen and seen[ns] != env:
            error(f"namespace '{ns}' is used by environments '{seen[ns]}' and '{env}'")
        seen.setdefault(ns, env)

# ─── the platform: clusters/<cluster>/addons.yaml (+ the single-chart layer Applications) ────────────────────────────
platform_names = set()
STATIC = (("cluster-bootstrap", "cluster-bootstrap", "kube-system"),
          ("platform-network-policies", "platform-network-policies", "argocd"),
          ("istiod", "istiod", "istio-system"),
          ("karpenter-nodes", "karpenter-nodes", "karpenter"))
for cluster_dir in sorted(glob.glob("clusters/*/")):
    cluster = os.path.basename(cluster_dir.rstrip("/"))
    path = os.path.join(cluster_dir, "addons.yaml")
    entries = [(e["app"], e["chart"], e["namespace"]) for e in (load(path) or [])] if os.path.exists(path) else []
    for app, chart, namespace in entries:
        platform_names.add(app)
        if not os.path.isfile(f"{chart}/Chart.yaml"):
            error(f"{path}: chart directory '{chart}' for app '{app}' does not exist")
            continue
        helm_template(app, chart, namespace, [f"clusters/{cluster}/values/{app}.yaml"], f"cluster-{cluster}-{app}.yaml", f"{cluster}/{app}")
    if os.path.exists(f"clusters/{cluster}/values/cluster-bootstrap.yaml"):
        for app, chart, namespace in STATIC:  # their Application names come from gitops/layers (checked below)
            helm_template(app, chart, namespace, [f"clusters/{cluster}/values/{app}.yaml"], f"cluster-{cluster}-{app}.yaml", f"{cluster}/{app}")

# ─── Application names are unique ────────────────────────────────────────────────────────────────────────────────────
layer_names = []
for f in sorted(glob.glob("gitops/layers/*/*.yaml") + glob.glob("gitops/apps/layer-*.yaml")):
    for d in yaml.safe_load_all(open(f)):
        if d and d.get("kind") == "Application":
            layer_names.append(d["metadata"]["name"])
all_names = layer_names + sorted(platform_names) + sorted(shop_names)
for name in sorted({n for n in all_names if all_names.count(n) > 1}):
    error(f"the Argo CD Application name '{name}' would exist twice")

# ─── wiring: every shop namespace is known to every list that must know it ───────────────────────────────────────────
shop_ns = sorted({ns for namespaces in env_namespaces.values() for ns in namespaces})
for cluster_dir in sorted(glob.glob("clusters/*/")):
    cluster = os.path.basename(cluster_dir.rstrip("/"))
    boot = f"clusters/{cluster}/values/cluster-bootstrap.yaml"
    if not os.path.exists(boot):
        continue
    declared = {n["name"]: n for n in (load(boot) or {}).get("namespaces", [])}
    for ns in shop_ns:
        if ns not in declared:
            error(f"namespace '{ns}' is not declared in {boot}")
    # identical except the tenant, which must be the environment the namespace belongs to
    labels = {tuple(sorted((k, str(v)) for k, v in declared[ns].items() if k not in ("name", "tenant"))) for ns in shop_ns if ns in declared}
    if len(labels) > 1:
        error(f"the shop namespaces do not carry the same labels in {boot}: {sorted(labels)}")
    for env, namespaces in env_namespaces.items():
        for ns in namespaces:
            if ns in declared and declared[ns].get("tenant") != env:
                error(f"{boot}: shop namespace '{ns}' belongs to environment {env} and must have tenant: {env}")
    for ns in shop_ns:
        n = declared.get(ns, {})
        if n and (n.get("podSecurity") != "restricted" or n.get("profile") != "workload"):
            error(f"{boot}: shop namespace '{ns}' must be podSecurity restricted and profile workload")

    policies = chart_values("policies", cluster)
    for ns in shop_ns:
        if ns not in policies.get("scopes", {}).get("workload", []):
            error(f"namespace '{ns}' is missing from scopes.workload of the policies (policies/values.yaml): it would get no policy")

    # placement: the tenant of every namespace is known to the policies, and every priority class they set is created by cluster-bootstrap
    tenants = policies.get("placement", {}).get("tenants", {})
    for n in declared.values():
        if n.get("tenant") and n["tenant"] not in tenants:
            error(f"{boot}: namespace '{n['name']}' has tenant '{n['tenant']}', which is not in placement.tenants of the policies (policies/values.yaml)")
    created = {c["name"] for c in (load(boot) or {}).get("priorityClasses", [])}
    for tenant, cfg in tenants.items():
        for key in ("priorityClass", "lowPriorityClass"):
            if cfg.get(key) and cfg[key] not in created:
                error(f"placement.tenants.{tenant}.{key} '{cfg[key]}' (policies/values.yaml) is not in priorityClasses of {boot}")

    esc = chart_values("external-secrets-config", cluster)
    for ns in shop_ns:
        if ns not in esc.get("allowedNamespaces", []):
            error(f"namespace '{ns}' is missing from allowedNamespaces of external-secrets-config (the ClusterSecretStores would refuse it)")
    if esc.get("shop", {}).get("enabled"):
        covered = [e["namespace"] for e in esc["shop"].get("environments", [])]
        paths = [e["passwordPath"] for e in esc["shop"].get("environments", [])]
        for ns in shop_ns:
            if ns not in covered:
                error(f"namespace '{ns}' has no entry in shop.environments of external-secrets-config (no database credentials)")
        if len(set(paths)) != len(paths):
            error("two shop environments read the same Parameter Store entry (shop.environments[].passwordPath): credentials must be per environment")

    gateway = chart_values("platform-gateway", cluster)
    routes = {k: r for k, r in gateway.get("routes", {}).items() if r.get("enabled", True)}
    hosts = [r["host"] for r in routes.values()]
    for h in sorted({h for h in hosts if hosts.count(h) > 1}):
        error(f"two gateway routes claim the host '{h}' (platform-gateway)")
    for env, namespaces in env_namespaces.items():
        for ns, apps in namespaces.items():
            if "frontend" in apps and not any(r["namespace"] == ns and r["service"] == "frontend" for r in routes.values()):
                error(f"no gateway route (platform-gateway routes) for the frontend of '{env}' in namespace '{ns}'")

# ─── gateways: NodePort with a fixed port, a binding per gateway, routes only to existing gateways ──────────────────────
# Istio makes the Service of a Gateway a LoadBalancer unless the options ConfigMap (parametersRef) says otherwise; Kyverno refuses the
# Service at admission, but then the gateway just never comes up. Catch it here, and the node ports and bindings that Terraform relies on.
for cluster_dir in sorted(glob.glob("clusters/*/")):
    cluster = os.path.basename(cluster_dir.rstrip("/"))
    rendered_gateway = os.path.join(out, f"cluster-{cluster}-platform-gateway.yaml")
    if not os.path.exists(rendered_gateway):
        continue
    docs = [d for d in yaml.safe_load_all(open(rendered_gateway)) if d]
    by_kind = lambda kind: [d for d in docs if d["kind"] == kind]
    configmaps = {(d["metadata"]["namespace"], d["metadata"]["name"]): d for d in by_kind("ConfigMap")}
    bindings = {(d["metadata"]["namespace"], d["spec"]["serviceRef"]["name"]): d for d in by_kind("TargetGroupBinding")}
    node_ports, target_groups, gateways = [], [], set()
    for gw in by_kind("Gateway"):
        ns, name = gw["metadata"]["namespace"], gw["metadata"]["name"]
        gateways.add((ns, name))
        ref = gw["spec"].get("infrastructure", {}).get("parametersRef", {})
        cm = configmaps.get((ns, ref.get("name")))
        service = yaml.safe_load(cm["data"].get("service", "{}")) if cm else {}
        if service.get("spec", {}).get("type") != "NodePort":
            error(f"{cluster}: gateway {ns}/{name} has no options ConfigMap that makes its Service a NodePort (Istio would create a LoadBalancer)")
        ports = [p.get("nodePort") for p in service.get("spec", {}).get("ports", [])]
        if not ports or not all(isinstance(p, int) and 30000 <= p <= 32767 for p in ports):
            error(f"{cluster}: gateway {ns}/{name}: the Service needs fixed node ports in 30000-32767 (Terraform opens them), got {ports}")
        node_ports += ports
        binding = bindings.get((ns, f"{name}-istio"))
        if not binding:
            error(f"{cluster}: gateway {ns}/{name} has no TargetGroupBinding for its Service {name}-istio")
        else:
            target_groups.append(binding["spec"].get("targetGroupName"))
            if not binding["spec"].get("nodeSelector"):
                error(f"{cluster}: the TargetGroupBinding of {ns}/{name} has no nodeSelector (it would register every node, I-04)")
    for what, values in (("node port", node_ports), ("target group", target_groups)):
        for v in sorted({v for v in values if values.count(v) > 1}, key=str):
            error(f"{cluster}: two gateways share the {what} {v}")
    for route in by_kind("HTTPRoute"):
        for ref in route["spec"]["parentRefs"]:
            if (ref.get("namespace"), ref["name"]) not in gateways:
                error(f"{cluster}: route {route['metadata']['namespace']}/{route['metadata']['name']} names the gateway {ref.get('namespace')}/{ref['name']}, which does not exist")
    gateway_namespaces = {ns for ns, _ in gateways}
    declared = {n["name"] for n in (load(f"clusters/{cluster}/values/cluster-bootstrap.yaml") or {}).get("namespaces", [])}
    policies = chart_values("policies", cluster)
    if sorted(policies.get("gatewayNamespaces", [])) != sorted(gateway_namespaces):
        error(f"gatewayNamespaces of the policies {sorted(policies.get('gatewayNamespaces', []))} differ from the gateway namespaces of platform-gateway {sorted(gateway_namespaces)}")
    listed = {d["namespace"] for d in load("gitops/apps/appproject-platform.yaml")["spec"].get("destinations", [])}
    for ns in sorted(gateway_namespaces - listed):
        error(f"gitops/apps/appproject-platform.yaml: destination namespace '{ns}' is missing (a gateway namespace)")
    for ns in sorted(gateway_namespaces - declared):
        error(f"gateway namespace '{ns}' is not declared in clusters/{cluster}/values/cluster-bootstrap.yaml")

# ─── Kafka: the strimzi-kafka add-ons and the operator are wired to the lists that must know their namespaces ─────────────
KAFKA_CHART = "strimzi-kafka"
OPERATOR_APP = "gitops/layers/platform/application-strimzi-operator.yaml"
for cluster_dir in sorted(glob.glob("clusters/*/")):
    cluster = os.path.basename(cluster_dir.rstrip("/"))
    path = os.path.join(cluster_dir, "addons.yaml")
    boot = f"clusters/{cluster}/values/cluster-bootstrap.yaml"
    kafka_addons = [e for e in ((load(path) or []) if os.path.exists(path) else []) if e["chart"] == KAFKA_CHART]
    if not kafka_addons or not os.path.exists(boot):
        continue
    declared = {n["name"]: n for n in (load(boot) or {}).get("namespaces", [])}
    esc_allowed = set(chart_values("external-secrets-config", cluster).get("allowedNamespaces", []))
    platform_dest = {d["namespace"] for d in load("gitops/apps/appproject-platform.yaml")["spec"].get("destinations", [])}
    tenants = chart_values("policies", cluster).get("placement", {}).get("tenants", {})

    def known(ns, where):
        if ns not in declared and where == "cluster-bootstrap":
            error(f"Kafka namespace '{ns}' is not declared in {boot}")
        if where == "secrets" and ns not in esc_allowed:
            error(f"namespace '{ns}' (written by {KAFKA_CHART}) is missing from allowedNamespaces of external-secrets-config: the ClusterSecretStore would refuse its ExternalSecrets")
        if where == "project" and ns not in platform_dest:
            error(f"gitops/apps/appproject-platform.yaml: destination namespace '{ns}' is missing ({KAFKA_CHART} writes there)")

    for e in kafka_addons:
        app, kns = e["app"], e["namespace"]
        rendered_file = os.path.join(out, f"cluster-{cluster}-{app}.yaml")
        if not os.path.exists(rendered_file):
            continue  # the render failed: already an error
        docs = [d for d in yaml.safe_load_all(open(rendered_file)) if d]
        for ns in sorted({d["metadata"]["namespace"] for d in docs if d.get("metadata", {}).get("namespace")} | {kns}):
            if ns == kns:
                known(ns, "cluster-bootstrap")
            known(ns, "secrets")
            known(ns, "project")
        tenant = declared.get(kns, {}).get("tenant")
        if tenant not in tenants:
            error(f"{boot}: Kafka namespace '{kns}' needs a tenant that policies/values.yaml `placement.tenants` knows (has '{tenant}')")
            continue
        want = tenants[tenant]
        for pool in (d for d in docs if d.get("kind") == "KafkaNodePool"):
            pod = pool["spec"]["template"]["pod"]
            tol = [t.get("value") for t in pod.get("tolerations", [])]
            if tol != [want["pool"]]:
                error(f"{app}: the brokers tolerate pool {tol} but tenant '{tenant}' of '{kns}' runs on pool '{want['pool']}' (clusters/{cluster}/values/{app}.yaml `placement`)")
            if pod.get("priorityClassName") != want["priorityClass"]:
                error(f"{app}: the brokers use priority class '{pod.get('priorityClassName')}' but tenant '{tenant}' gets '{want['priorityClass']}' (the placement policy would refuse the pod)")

    # the operator: pinned chart, exactly the Kafka namespaces watched, its own namespace known, platform placement
    if os.path.exists(OPERATOR_APP):
        op = load(OPERATOR_APP)
        src, dest = op["spec"]["source"], op["spec"]["destination"]["namespace"]
        if not re.fullmatch(r"\d+\.\d+\.\d+", str(src.get("targetRevision", ""))):
            error(f"{OPERATOR_APP}: targetRevision must be an exact chart version, not '{src.get('targetRevision')}'")
        values = src.get("helm", {}).get("valuesObject", {})
        if sorted(values.get("watchNamespaces", [])) != sorted(e["namespace"] for e in kafka_addons):
            error(f"{OPERATOR_APP}: watchNamespaces {values.get('watchNamespaces')} must be exactly the namespaces of the {KAFKA_CHART} add-ons ({[e['namespace'] for e in kafka_addons]})")
        known(dest, "cluster-bootstrap")
        known(dest, "project")
        plat = tenants.get(declared.get(dest, {}).get("tenant"), {})
        if values.get("nodeSelector", {}).get("platform.demo/pool") != plat.get("pool") or values.get("priorityClassName") != plat.get("priorityClass"):
            error(f"{OPERATOR_APP}: nodeSelector and priorityClassName must equal the placement of tenant '{declared.get(dest, {}).get('tenant')}' ({plat.get('pool')}, {plat.get('priorityClass')})")
        if src["repoURL"] not in load("gitops/apps/appproject-platform.yaml")["spec"]["sourceRepos"]:
            error(f"gitops/apps/appproject-platform.yaml: sourceRepos does not list {src['repoURL']} (the Strimzi operator chart)")

# AppProject destinations (cluster `in-cluster` unless an entry names another one, which the projects must then list explicitly).
for project, needs in (("workloads", "every shop namespace"), ("platform", "the namespaces of the shop routes"), ("secrets", "the shop credentials")):
    spec = load(f"gitops/apps/appproject-{project}.yaml")["spec"]
    listed = {d["namespace"] for d in spec.get("destinations", []) if d.get("name") in ("in-cluster", None)}
    for ns in shop_ns:
        if ns not in listed:
            error(f"gitops/apps/appproject-{project}.yaml: destination namespace '{ns}' is missing ({needs})")

print(f"rendered {rendered} apps, {failures} failure(s)")
sys.exit(1 if failures else 0)
