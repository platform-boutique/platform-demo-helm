#!/usr/bin/env python3
"""Render everything Argo CD deploys exactly like Argo CD does, and check that the wiring between the lists is complete.

usage: render-envs.py <output-dir>     (run from the repository root, after `helm dependency build`)

Two kinds of things are rendered (see gitops/layers/*/applicationset-*.yaml):

  the shop       envs/<env>/workloads.yaml  ->  value files envs/common.yaml + envs/<env>/common.yaml + envs/<env>/values/<app>.yaml
                 output: <output-dir>/env-<env>-<app>.yaml          (Argo CD Application <env>-<app>)
  the platform   clusters/<cluster>/addons.yaml  ->  value file clusters/<cluster>/values/<app>.yaml
                 plus the single-chart Applications of the layers that are not list entries (cluster-bootstrap,
                 platform-network-policies, istiod, mesh-policies, karpenter-nodes)
                 output: <output-dir>/cluster-<cluster>-<app>.yaml  (Argo CD Application <app>)

It also fails (with ::error:: lines) when
  - a gateway of platform-gateway lacks the NodePort options, a fixed node port or its TargetGroupBinding, or a route names an unknown gateway;
  - an environment has no envs/<env>/common.yaml (its sizing), or a listed chart directory does not exist, or an environment's app name differs from its chart directory name
    (the promotion workflows rely on  <app> == chart directory == envs/<env>/values/<app>.yaml);
  - a service image is not set as image.tag + image.digest (sha256:<64 hex>) in envs/<env>/values/<app>.yaml;
  - two Argo CD Applications would get the same name;
  - an app of environment <env> is not in namespace <env>-<app> (the in-cluster stores: in the namespace of the service that uses them);
  - an environment lacks its AppProject or ApplicationSet (project <env>, destinations: only declared namespaces of tenant <env>);
  - a shop namespace is missing from cluster-bootstrap or from the AppProject `secrets`, has the wrong tenant, profile or Pod Security, the
    policies are not given the namespace list (the policed namespaces are generated from it), or a gateway route for a frontend is missing;
  - an ExternalSecret uses a store that is not its tenant's, or an environment reads a parameter outside <ssmPrefix>/<env>/;
  - Kafka (add-ons of the chart strimzi-kafka and the Strimzi operator Application) is not wired completely: a namespace it writes to
    is missing from allowedNamespaces of external-secrets-config or from the AppProject `platform`, the operator does not watch exactly
    the Kafka namespaces, or the brokers are placed on another node pool or priority class than the tenant of their namespace gets;
  - a shop namespace or the Strimzi operator's namespace is rendered without the mesh label istio.io/dataplane-mode=ambient.
"""
import glob
import os
import re
import subprocess
import sys

import yaml

OWN_IMAGE_PREFIX = "mladenovskistefan/"
UNSIGNED_OWN_IMAGES = {"product-catalog-db"}  # hand-built, no promotion of its own (see .github/workflows/ci.yaml)
# The in-cluster stores have no namespace of their own (INFRA-PLAN MT-1): they run next to the one service that uses them.
STORE_OWNERS = {"product-catalog-db": "product-catalog-service", "cart-redis": "cart-service"}
# What only the platform may set in a service namespace (chart environment-rules)
PLATFORM_ONLY = {("", "Endpoints"), ("discovery.k8s.io", "EndpointSlice"), ("networking.k8s.io", "NetworkPolicy"), ("cilium.io", "*"),
                 ("gateway.networking.k8s.io", "*"), ("security.istio.io", "*"), ("networking.istio.io", "*"),
                 ("telemetry.istio.io", "*"), ("extensions.istio.io", "*")}
NAMESPACE_PROFILES = {"workload", "kafka", "waypoint"}  # the namespace types of the shop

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
        expected = f"{env}-{STORE_OWNERS.get(app, app)}"
        if namespace != expected:
            error(f"{path}: app '{app}' must run in namespace '{expected}', not '{namespace}'")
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

# ─── the platform: clusters/<cluster>/addons.yaml (+ the single-chart layer Applications) ────────────────────────────
platform_names = set()
STATIC = (("cluster-bootstrap", "cluster-bootstrap", "kube-system"),
          ("platform-network-policies", "platform-network-policies", "argocd"),
          ("istiod", "istiod", "istio-system"),
          ("mesh-policies", "mesh-policies", "istio-system"),
          ("karpenter-nodes", "karpenter-nodes", "karpenter"),
          ("external-secrets-config", "external-secrets-config", "external-secrets"))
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
    for env, namespaces in env_namespaces.items():
        for ns in namespaces:
            n = declared.get(ns)
            if n and (n.get("tenant") != env or n.get("profile") != "workload" or n.get("podSecurity") != "restricted"):
                error(f"{boot}: shop namespace '{ns}' must have tenant {env}, profile workload and podSecurity restricted")
        if declared.get(f"{env}-waypoint", {}).get("profile") != "waypoint":
            error(f"{boot}: namespace '{env}-waypoint' (profile waypoint) is missing")
    # the tenant is what the policies and the secret stores trust: a namespace of an environment has its prefix, and only those have a type
    for name, n in declared.items():
        tenant = n.get("tenant")
        if tenant in env_namespaces and not name.startswith(f"{tenant}-"):
            error(f"{boot}: namespace '{name}' of tenant {tenant} must be named {tenant}-...")
        if tenant not in env_namespaces and n.get("profile") in NAMESPACE_PROFILES:
            error(f"{boot}: namespace '{name}' has profile {n['profile']} but not the tenant of an environment")

    # every environment has its own AppProject and ApplicationSet, and the project can only reach namespaces of its tenant
    for env, namespaces in env_namespaces.items():
        project_file, appset_file = f"gitops/apps/appproject-{env}.yaml", f"gitops/layers/workloads/applicationset-{env}.yaml"
        if not (os.path.exists(project_file) and os.path.exists(appset_file)):
            error(f"environment '{env}' needs {project_file} and {appset_file}")
            continue
        spec = load(project_file)["spec"]
        listed = {d["namespace"] for d in spec["destinations"] if d.get("name") == "in-cluster"}
        for ns in sorted(set(namespaces) - listed):
            error(f"{project_file}: destination namespace '{ns}' is missing")
        for ns in sorted(d["namespace"] for d in spec["destinations"]):
            if declared.get(ns, {}).get("tenant") != env or declared[ns].get("profile") != "workload":
                error(f"{project_file}: destination namespace '{ns}' is not a declared service namespace of tenant {env}")
        forbidden = {r["kind"] for r in spec.get("namespaceResourceBlacklist", [])}
        closed = {(r["group"], r["kind"]) for r in spec.get("namespaceResourceBlacklist", [])}
        for missing in sorted(PLATFORM_ONLY - closed):
            error(f"{project_file}: namespaceResourceBlacklist lacks {missing}: a service chart could open its own walls or access rules")
        if spec.get("clusterResourceWhitelist") != [] or not {"ResourceQuota", "LimitRange"} <= forbidden:
            error(f"{project_file}: an environment may create no cluster-wide objects, quotas or limit ranges")
        appset = load(appset_file)["spec"]
        files = [f["path"] for g in appset["generators"] for f in g["git"]["files"]]
        template = appset["template"]
        if files != [f"envs/{env}/workloads.yaml"] or template["spec"]["project"] != env or not template["metadata"]["name"].startswith(f"{env}-"):
            error(f"{appset_file}: must generate {env}-<app> Applications from envs/{env}/workloads.yaml in project {env}")

    # every service has its walls and its access rules, on the port its Service really has, and every caller exists
    for env, namespaces in env_namespaces.items():
        rules = load("environment-rules/values.yaml")
        rules = deep_merge(rules, load(f"clusters/{cluster}/values/{env}-rules.yaml") or {})
        apps = {a for listed_apps in namespaces.values() for a in listed_apps} - set(STORE_OWNERS)
        for app in sorted(apps - set(rules["walls"]["services"])):
            error(f"environment-rules: '{app}' of {env} has no entry in walls.services (it would have no network)")
        for app in sorted(apps - set(rules["services"]) - {"frontend"}):
            error(f"environment-rules: '{app}' of {env} has no entry in services (nobody could call it)")
        for app, s in rules["services"].items():
            for caller in sorted(set(s["callers"]) - set(rules["services"]) - {"frontend"}):
                error(f"environment-rules: '{app}' names the caller '{caller}', which is no service")
            rendered_app = os.path.join(out, f"env-{env}-{app}.yaml")
            if os.path.exists(rendered_app):
                ports = {p["port"] for d in yaml.safe_load_all(open(rendered_app)) if d and d["kind"] == "Service" for p in d["spec"]["ports"]}
                if s["port"] not in ports:
                    error(f"environment-rules: '{app}' has port {s['port']}, its Service in {env} has {sorted(ports)}")

    policies = chart_values("policies", cluster)
    application = load("gitops/layers/security/application-policies.yaml")
    if f"../{boot}" not in application["spec"]["source"]["helm"]["valueFiles"]:
        error(f"gitops/layers/security/application-policies.yaml does not give the policies the namespace list ({boot}): no namespace would be policed")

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
    for env in env_namespaces:
        if env not in esc.get("environments", []):
            error(f"environments of external-secrets-config lacks '{env}' (no secret store for it)")
    if esc.get("shop", {}).get("enabled"):
        covered = [e["namespace"] for e in esc["shop"].get("environments", [])]
        for env, namespaces in env_namespaces.items():
            for ns, apps in namespaces.items():
                if "product-catalog-db" in apps and ns not in covered:
                    error(f"namespace '{ns}' has no entry in shop.environments of external-secrets-config (no database credentials)")

    # every ExternalSecret of the rendered charts: only the tenant's store, and an environment reads only its own parameters
    stores = policies.get("secretStores", {})
    prefix = esc.get("ssmPrefix")
    writers = {}  # (namespace, Secret) -> the ExternalSecret that writes it
    for rendered_file in sorted(glob.glob(os.path.join(out, "env-*.yaml")) + glob.glob(os.path.join(out, f"cluster-{cluster}-*.yaml"))):
        for d in yaml.safe_load_all(open(rendered_file)):
            if not d or d.get("kind") != "ExternalSecret":
                continue
            ns, name = d["metadata"].get("namespace"), d["metadata"]["name"]
            what = f"{os.path.basename(rendered_file)}: ExternalSecret {ns}/{name}"
            # the operator refuses to merge into a Secret that another ExternalSecret owns (SecretOwnedByOther)
            secret = d["spec"].get("target", {}).get("name", name)
            if (ns, secret) in writers:
                error(f"{what} writes the Secret '{secret}', which ExternalSecret '{writers[(ns, secret)]}' writes too")
            writers[(ns, secret)] = name
            ref = d["spec"].get("secretStoreRef", {})
            if ref.get("kind") != "ClusterSecretStore":
                continue
            tenant = declared.get(ns, {}).get("tenant")
            if ref["name"] not in stores.get(tenant, []):
                error(f"{what} uses the store '{ref['name']}', not one of tenant '{tenant}' (secretStores of the policies)")
            if tenant == "platform" and ns not in esc.get("platformNamespaces", []):
                error(f"{what}: '{ns}' is missing from platformNamespaces of external-secrets-config (the store would refuse it)")
            # an entry may name its own store (data[].sourceRef), which then decides
            for entry in d["spec"].get("data", []):
                store = entry.get("sourceRef", {}).get("storeRef", {}).get("name", ref["name"])
                key = entry["remoteRef"]["key"]
                if store not in stores.get(tenant, []):
                    error(f"{what} reads '{key}' through the store '{store}', not one of tenant '{tenant}' (secretStores of the policies)")
                if tenant in env_namespaces:
                    # Parameter Store paths start with "/", Secrets Manager names do not
                    own = f"{prefix}/{tenant}/" if store.startswith("aws-parameter-store") else f"{prefix.lstrip('/')}/{tenant}/"
                    if not key.startswith(own):
                        error(f"{what} reads '{key}': environment {tenant} may read only {own}")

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
    platform_dest = {d["namespace"] for d in load("gitops/apps/appproject-platform.yaml")["spec"].get("destinations", [])}
    tenants = chart_values("policies", cluster).get("placement", {}).get("tenants", {})

    def known(ns, where):
        if ns not in declared and where == "cluster-bootstrap":
            error(f"Kafka namespace '{ns}' is not declared in {boot}")
        if where == "project" and ns not in platform_dest:
            error(f"gitops/apps/appproject-platform.yaml: destination namespace '{ns}' is missing ({KAFKA_CHART} writes there)")

    for e in kafka_addons:
        app, kns = e["app"], e["namespace"]
        rendered_file = os.path.join(out, f"cluster-{cluster}-{app}.yaml")
        if not os.path.exists(rendered_file):
            continue  # the render failed: already an error
        docs = [d for d in yaml.safe_load_all(open(rendered_file)) if d]
        for ns in sorted({d["metadata"]["namespace"] for d in docs if d.get("metadata", {}).get("namespace")} | {kns}):
            known(ns, "cluster-bootstrap")
            known(ns, "project")
        # the cluster issues the CA: an ExternalSecret that copies it in the same or an earlier wave waits for ever
        wave = lambda d: int(d["metadata"].get("annotations", {}).get("argocd.argoproj.io/sync-wave", 0))
        cluster_wave = max((wave(d) for d in docs if d.get("kind") == "Kafka"), default=0)
        for es in (d for d in docs if d.get("kind") == "ExternalSecret" and d["spec"]["secretStoreRef"]["kind"] == "SecretStore"):
            if wave(es) <= cluster_wave:
                error(f"{app}: ExternalSecret {es['metadata']['namespace']}/{es['metadata']['name']} (wave {wave(es)}) must come after the Kafka cluster (wave {cluster_wave})")
        if declared.get(kns, {}).get("profile") != "kafka":
            error(f"{boot}: Kafka namespace '{kns}' must have profile kafka")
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
        operator_env = {e["name"]: e.get("value") for e in values.get("extraEnvs", [])}
        restricted = any(declared.get(e["namespace"], {}).get("podSecurity") == "restricted" for e in kafka_addons)
        if restricted and operator_env.get("STRIMZI_POD_SECURITY_PROVIDER_CLASS") != "restricted":
            error(f"{OPERATOR_APP}: the Kafka namespaces enforce Pod Security restricted: extraEnvs must set STRIMZI_POD_SECURITY_PROVIDER_CLASS=restricted")
        known(dest, "cluster-bootstrap")
        known(dest, "project")
        plat = tenants.get(declared.get(dest, {}).get("tenant"), {})
        if values.get("nodeSelector", {}).get("platform.demo/pool") != plat.get("pool") or values.get("priorityClassName") != plat.get("priorityClass"):
            error(f"{OPERATOR_APP}: nodeSelector and priorityClassName must equal the placement of tenant '{declared.get(dest, {}).get('tenant')}' ({plat.get('pool')}, {plat.get('priorityClass')})")
        if src["repoURL"] not in load("gitops/apps/appproject-platform.yaml")["spec"]["sourceRepos"]:
            error(f"gitops/apps/appproject-platform.yaml: sourceRepos does not list {src['repoURL']} (the Strimzi operator chart)")

# The mesh (I-02): what cluster-bootstrap renders enrols every shop namespace and the Strimzi operator's.
for cluster_dir in sorted(glob.glob("clusters/*/")):
    cluster = os.path.basename(cluster_dir.rstrip("/"))
    rendered_file = os.path.join(out, f"cluster-{cluster}-cluster-bootstrap.yaml")
    if not os.path.exists(rendered_file):
        continue  # no list for this cluster, or the render failed: already an error
    operator_ns = load(OPERATOR_APP)["spec"]["destination"]["namespace"] if os.path.exists(OPERATOR_APP) else None
    for d in yaml.safe_load_all(open(rendered_file)):
        if not d or d.get("kind") != "Namespace":
            continue
        name, labels = d["metadata"]["name"], d["metadata"].get("labels", {})
        in_mesh = labels.get("platform.demo/profile") in NAMESPACE_PROFILES or name == operator_ns
        if in_mesh and labels.get("istio.io/dataplane-mode") != "ambient":
            error(f"clusters/{cluster}/values/cluster-bootstrap.yaml: namespace '{name}' must be in the mesh (label istio.io/dataplane-mode=ambient)")

# AppProject destinations (cluster `in-cluster` unless an entry names another one, which the projects must then list explicitly).
for project, needs, apps_of in (("platform", "the shop routes", "frontend"), ("secrets", "the shop credentials", "product-catalog-db")):
    spec = load(f"gitops/apps/appproject-{project}.yaml")["spec"]
    listed = {d["namespace"] for d in spec.get("destinations", []) if d.get("name") in ("in-cluster", None)}
    for ns in sorted(ns for namespaces in env_namespaces.values() for ns, apps in namespaces.items() if apps_of in apps):
        if ns not in listed:
            error(f"gitops/apps/appproject-{project}.yaml: destination namespace '{ns}' is missing ({needs})")

print(f"rendered {rendered} apps, {failures} failure(s)")
sys.exit(1 if failures else 0)
