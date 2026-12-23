#!/usr/bin/env python3
"""Guardrails that `kyverno test` cannot check: exec / attach / debug (and who may use them), and who may change network policy.

  policies/tests/admission/test.py     run from the repository root; needs helm, kyverno and PyYAML

`kyverno test` counts a resource that no policy selects as passed, so it cannot show that a namespace is covered. Each case here states its
verdict: pass, fail, or none (the policy does not apply: not selected, or left out by a matchCondition). The policies are rendered from
the chart and run by `kyverno apply`.

The CLI knows no CONNECT requests and no subresources, so pd-no-exec-without-break-glass is rewritten first: it matches the creation of a
Pod, and `request.subResource` is read from a label of that Pod. Its matchConditions, variables and validations are otherwise the real
ones. What the API server really sends is tested on the cluster (../live/adversarial.sh)."""
import copy, os, subprocess, sys, tempfile
import yaml

CLUSTER_VALUES = ["clusters/main/values/cluster-bootstrap.yaml", "clusters/main/values/policies.yaml"]
ANNOTATION = "platform.demo/break-glass"
ENV_PROFILES = ("workload", "kafka", "waypoint")
SHELL_TENANT = "dev"   # developers get a shell there without break-glass (INFRA-PLAN 5.3.1)
EXEC_RULES = [{"apiGroups": [""], "apiVersions": ["v1"], "operations": ["CONNECT"], "resources": ["pods/exec", "pods/attach"]},
              {"apiGroups": [""], "apiVersions": ["v1"], "operations": ["UPDATE"], "resources": ["pods/ephemeralcontainers"]}]
problems = []
checked = 0


def render(chart, template):
    values = [x for f in CLUSTER_VALUES[:1 if chart == "cluster-bootstrap" else 2] for x in ("-f", f)]
    out = subprocess.run(["helm", "template", chart, chart, "-s", f"templates/{template}"] + values,
                         check=True, capture_output=True, text=True).stdout
    return [d for d in yaml.safe_load_all(out) if d]


def apply(policy, resources, context=None, user=None):
    """Verdicts of `kyverno apply` as {(kind, namespace, name): result}. A resource the policy does not select is absent; one a
    matchCondition leaves out is reported as `skip`, and both are `none` here."""
    with tempfile.TemporaryDirectory() as tmp:
        def write(name, *docs):
            path = os.path.join(tmp, name)
            with open(path, "w") as f:
                yaml.safe_dump_all(docs, f)
            return path

        def cli(kind, **body):
            return {"apiVersion": "cli.kyverno.io/v1alpha1", "kind": kind, "metadata": {"name": "test"}, **body}

        namespaces = sorted({r["metadata"]["namespace"] for r in resources})
        cmd = ["kyverno", "apply", write("policy.yaml", policy), "--resource", write("resources.yaml", *resources), "--policy-report",
               "--values-file", write("values.yaml", cli("Values", namespaceSelector=[
                   {"name": n, "labels": {"kubernetes.io/metadata.name": n}} for n in namespaces]))]
        if context:
            cmd += ["--context-file", write("context.yaml", cli("Context", spec={"resources": context}))]
        if user:
            cmd += ["--userinfo", write("user.yaml", cli("UserInfo", userInfo=user))]
        run = subprocess.run(cmd, capture_output=True, text=True)   # exits 1 when a resource fails
        start = run.stdout.find("apiVersion:")
        if start < 0:
            if run.returncode:
                sys.exit(f"kyverno apply failed: {run.stdout}{run.stderr}")
            return {}
        report = yaml.safe_load(run.stdout[start:])
        return {(r["kind"], r.get("namespace"), r["name"]): result["result"]
                for result in report.get("results") or [] if result["result"] != "skip" for r in result["resources"]}


def expect(what, got, resource, want):
    global checked
    checked += 1
    have = got.get((resource["kind"], resource["metadata"]["namespace"], resource["metadata"]["name"]), "none")
    if have != want:
        problems.append(f"{what}, {resource['metadata']['namespace']}/{resource['metadata']['name']}: expected {want}, got {have}")


def replace(node, old, new):
    if isinstance(node, str):
        return node.replace(old, new)
    if isinstance(node, list):
        return [replace(x, old, new) for x in node]
    if isinstance(node, dict):
        return {k: replace(v, old, new) for k, v in node.items()}
    return node


def shell(policy, subresource, cases):
    """cases: (namespace, the pod carries the break-glass annotation, verdict)."""
    requests, pods = [], []
    for namespace, annotated, _ in cases:
        pod = {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "marked" if annotated else "plain", "namespace": namespace},
               "spec": {"containers": [{"name": "c", "image": "i"}]}}
        if annotated:
            pod["metadata"]["annotations"] = {ANNOTATION: "true"}
        pods.append(pod)
        request = copy.deepcopy(pod)
        request["metadata"]["labels"] = {"sim/subresource": subresource}
        if subresource != "ephemeralcontainers":   # exec and attach send no pod: the policy has to look it up
            request["metadata"].pop("annotations", None)
        requests.append(request)
    got = apply(policy, requests, context=pods)
    for request, (_, _, want) in zip(requests, cases):
        expect(subresource, got, request, want)


def test_shell(namespaces):
    policy = next(d for d in render("policies", "guardrails.yaml") if d["metadata"]["name"] == "pd-no-exec-without-break-glass")
    if policy["spec"]["matchConstraints"]["resourceRules"] != EXEC_RULES:
        sys.exit("pd-no-exec-without-break-glass matches other requests than this test simulates")
    simulated = replace(policy, "request.subResource", "object.metadata.labels['sim/subresource']")
    simulated["spec"]["matchConstraints"]["resourceRules"] = [
        {"apiGroups": [""], "apiVersions": ["v1"], "operations": ["CREATE"], "resources": ["pods"]}]

    env = [n for n in namespaces if n.get("profile") in ENV_PROFILES]
    shell(simulated, "exec", [(n["name"], False, "none" if n["tenant"] == SHELL_TENANT else "fail") for n in env])
    shell(simulated, "exec", [("stage-frontend", True, "pass"), ("prod-frontend", True, "pass")])
    # exec is the shell: attach and debug containers need break-glass in dev too
    shell(simulated, "attach", [("dev-frontend", False, "fail"), ("stage-frontend", False, "fail"), ("prod-frontend", False, "fail")])
    shell(simulated, "attach", [("prod-frontend", True, "pass")])
    shell(simulated, "ephemeralcontainers", [("dev-frontend", False, "fail"), ("prod-frontend", False, "fail")])
    shell(simulated, "ephemeralcontainers", [("dev-frontend", True, "pass"), ("prod-frontend", True, "pass")])


def test_shell_roles(namespaces):
    """Who may exec is RBAC's: developer in the namespaces where the guardrail is open, otherwise cluster admins only."""
    global checked
    docs = render("cluster-bootstrap", "access.yaml")
    subresources = {"*", "pods/*", "pods/exec", "pods/attach", "pods/ephemeralcontainers"}
    with_shell = {d["metadata"]["name"]: sorted(subresources & {x for r in d["rules"] for x in r.get("resources", [])})
                  for d in docs if d["kind"] == "ClusterRole"}
    admins, others = set(), set()
    for d in docs:
        if not d["kind"].endswith("RoleBinding"):
            continue
        role, namespace = d["roleRef"]["name"], d["metadata"].get("namespace", "*")
        for s in d["subjects"]:
            if role == "cluster-admin":
                admins.add((s["name"], namespace))
            elif role not in with_shell:
                problems.append(f"RoleBinding {namespace}/{d['metadata']['name']} names a role this chart does not define: {role}")
            elif with_shell[role]:
                others.update((s["name"], namespace, x) for x in with_shell[role])
    dev = {n["name"] for n in namespaces if n.get("profile") in ENV_PROFILES and n["tenant"] == SHELL_TENANT}
    want = {("platform-boutique:developer", n, "pods/exec") for n in dev}
    checked += 2
    if others != want:
        problems.append(f"shell access besides admins: too much {sorted(others - want)}, missing {sorted(want - others)}")
    if admins != {("platform-boutique:platform-admin", "*")}:
        problems.append(f"cluster-admin is bound to {sorted(admins)}")


def test_network_policy_writers():
    policy = next(d for d in render("policies", "guardrails.yaml") if d["metadata"]["name"] == "pd-protect-network-policy")
    objects = [{"apiVersion": api, "kind": kind, "metadata": {"name": "open-up", "namespace": namespace}, "spec": spec}
               for namespace in ("dev-kafka", "stage-kafka", "prod-kafka", "strimzi-system")
               for api, kind, spec in (("networking.k8s.io/v1", "NetworkPolicy", {"podSelector": {}}),
                                       ("cilium.io/v2", "CiliumNetworkPolicy", {"endpointSelector": {}}))]
    for user, groups, want in (
            ("mallory", ["system:authenticated"], "fail"),
            ("system:serviceaccount:strimzi-system:default", ["system:serviceaccounts"], "fail"),
            ("system:serviceaccount:argocd:argocd-application-controller", ["system:serviceaccounts"], "pass"),
            ("system:serviceaccount:strimzi-system:strimzi-cluster-operator", ["system:serviceaccounts"], "pass"),
            ("arn:aws:sts::123456789012:assumed-role/platform-demo-github-apply/session", ["system:authenticated"], "pass")):
        got = apply(policy, objects, user={"username": user, "groups": groups})
        for o in objects:
            expect(f"{o['kind']} by {user}", got, o, want)


def main():
    with open(CLUSTER_VALUES[0]) as f:
        namespaces = yaml.safe_load(f)["namespaces"]
    test_shell(namespaces)
    test_shell_roles(namespaces)
    test_network_policy_writers()
    for p in problems:
        print(f"FAIL {p}")
    print(f"admission: {checked} cases checked, {len(problems)} failed")
    sys.exit(1 if problems else 0)


if __name__ == "__main__":
    main()
