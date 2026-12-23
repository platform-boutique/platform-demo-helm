# Kyverno policies

Admission control for the cluster: what Cilium network policy and Pod Security cannot say. Kyverno **1.19.1** (chart 3.9.1) installed by Argo CD (`../gitops/layers/security/application-kyverno.yaml`, values in `../gitops/kyverno/values.yaml`); this chart (`policies/`) holds the policies, deployed by `../gitops/layers/security/application-policies.yaml` with `../clusters/main/values/policies.yaml` (the policies are cluster-wide, so they live with the cluster, not with a shop environment). On EKS the admission controller runs on the host network (port 9443): the pod network is an overlay the control plane cannot reach.

All policies use the CEL policy types of `policies.kyverno.io/v1` (`ValidatingPolicy`, `MutatingPolicy`, `ImageValidatingPolicy`, `GeneratingPolicy`). The old `ClusterPolicy` API is deprecated upstream and not used.

## What it protects against

| Threat | Policy |
|---|---|
| **A pod claims another service's network identity.** Cilium (network policy *and* SPIFFE mutual authentication) identifies a pod by its `app.kubernetes.io/name` label, so any pod labelled `frontend` *is* the frontend. | `pd-pod-identity` |
| A foreign, mutable or unsigned image runs in the cluster. | `pd-image-source`, `pd-verify-images` |
| A compromised workload is easy to turn into a foothold (writable filesystem, API token, no limits). | `pd-readonly-rootfs`, `pd-service-account`, `pd-require-resources`, `pd-require-probes`, mutations |
| Traffic is exposed or opened around the gateways and the network policies; a load balancer is created behind Terraform's back. | `pd-restrict-service-types`, `pd-no-loadbalancer-services`, `pd-restrict-route-hostnames`, `pd-protect-network-policy` |
| Someone runs `kubectl exec` in a workload without it being deliberate. | `pd-no-exec-without-break-glass` |
| Pod Security is switched off for a namespace. | `pd-namespace-pod-security` |
| A tenant adds a toleration and lands on prod nodes, or takes a priority class that preempts another tenant. | `pd-placement-<tenant>` |
| A new namespace has no quota, no defaults and no default-deny. | `pd-namespace-baseline` (generated) |

## Catalog

The rule set follows the namespace type, the `profile` of the namespace list (INFRA-PLAN I-09). Scope **workload** = the service namespaces `<env>-<app>` of dev, stage and prod (strict, enforced; see [Environments](../docs/environments.md)); the database bootstrap Job (`<env>-db-bootstrap`, chart `db-bootstrap`) runs under the same rules. **kafka** = `<env>-kafka` (Strimzi's brokers and entity operator) and **waypoint** = `<env>-waypoint` (Istio's proxy): third-party images by tag, no signature of ours, no own-ServiceAccount rules, enforced too. **env** = all three. Scope **platform** = `argocd`, `backstage`, `sso` (third-party stacks, the developer portal and Dex: only the generic checks, reported but never enforced unless `enforcePlatform: true`; their images - Dex, PostgreSQL, the portal - are on the platform allow-list in `values.yaml`). The namespaces of a scope are **generated** from the namespace list of `cluster-bootstrap` (given to this chart as a second value file, by `profile`) and written into the policies by name, not selected by label, so a namespace cannot opt out by being relabelled. The flip side: a namespace missing from the list gets no policy at all (`tests/pod-identity` documents the effect); `render-envs.py` fails the pull request when an app's namespace is not declared or the list is not passed to the policies.

| Policy | Kind | Scope | Rule |
|---|---|---|---|
| `pd-pod-identity` | Validating | workload | `app.kubernetes.io/name` must be one of the known workload names (`identity.workloads`); the pod must run under the ServiceAccount of the same name; the label is immutable on a running pod |
| `pd-image-source` (+`-kafka`, `-waypoint`, `-platform`) | Validating | workload, kafka, waypoint, platform | every container (init and regular; not the debug containers of a running pod) from the scope's repository allow-list (`images.<scope>.repositories`, as `image()` normalises them: `index.docker.io/library/redis`), pinned by digest (except `digestExempt`), never `:latest`/untagged |
| `pd-verify-images` | ImageValidating | workload | images `mladenovskistefan/*` need a keyless cosign signature (classic tag format) from one of the workflows in `verifyImages.signers` (see [Who may sign](#who-may-sign-an-image)); the Helm CI gate builds its identity regexp from the same list. Admission only, background scan off |
| `pd-readonly-rootfs` (+`-waypoint`, `-platform`) | Validating | workload, waypoint, platform | `readOnlyRootFilesystem: true` on every container |
| `pd-require-resources` (+`-platform`) | Validating | env, platform | cpu+memory requests and a memory limit (no CPU limit: it only throttles) |
| `pd-require-probes` (+`-kafka`, `-platform`) | Validating | workload, kafka, platform | readiness + liveness probe; pods of Jobs are skipped |
| `pd-service-account` | Validating | workload | not the `default` ServiceAccount; `automountServiceAccountToken: false` |
| `pd-no-loadbalancer-services` | Validating | cluster | no Service of type `LoadBalancer`, in any namespace (the gateway namespaces included): the ALB is Terraform's and the Load Balancer Controller must never create a load balancer. Kyverno's webhooks skip `kube-system` and `istio-system`, so nothing is admitted-checked there: the Services of every chart rendered in CI (`istiod/`, the gateways) are evaluated by this policy offline, and the upstream charts installed there from their own repositories (Istio base/cni/ztunnel, Load Balancer Controller, metrics-server) define no Service of that type (checked with `helm template` when their versions are pinned or changed) |
| `pd-restrict-service-types` | Validating | cluster (except the gateway namespaces `gatewayNamespaces`: `gateway-system`, `prod-gateway`) | `ClusterIP` only, no `externalIPs`. The Services of the two Istio gateways are NodePorts there |
| `pd-restrict-route-hostnames` | Validating | cluster | HTTPRoutes must name hostnames, all under `domain` (`.platform-demo.click`); a route whose parents are all Services (timeouts and retries at the waypoint) has none and is left out |
| `pd-protect-network-policy` | Validating | env, platform, the gateway namespaces, `strimzi-system` (`protectedChanges.namespaces`) | create/update/delete of CiliumNetworkPolicy, CiliumClusterwideNetworkPolicy, NetworkPolicy, Gateway API routes and Gateways and Istio's security, networking and telemetry objects only by Argo CD, Kyverno's generator, Strimzi, istiod, the namespace/garbage-collector controllers or a cluster admin, the `platform-admin` team included (`protectedChanges`: users, groups, and `userPatterns` - regular expressions over the IAM identity EKS gives admins, because EKS access entries carry no Kubernetes group). Reads `request.userInfo`, so admission only |
| `pd-no-exec-without-break-glass` | Validating | env | `pods/exec`, `pods/attach`, `pods/ephemeralcontainers` refused unless the pod has `platform.demo/break-glass: "true"`; `pods/exec` alone is open in dev (`breakGlass.execTenants`) |
| `pd-namespace-pod-security` | Validating | cluster | the namespaces of the environments (listed, or labelled `platform.demo/profile: workload|kafka|waypoint`) must enforce Pod Security `restricted`; platform namespaces at least `baseline` |
| `pd-default-no-api-token` | Mutating | workload | sets `automountServiceAccountToken: false` when the pod says nothing |
| `pd-default-seccomp-workload/-platform` | Mutating | env, platform | sets `seccompProfile: RuntimeDefault` when unset |
| `pd-placement-<tenant>-mutate` (prod, stage, dev, platform) | Mutating | namespaces labelled `platform.demo/tenant=<tenant>` | node pool, toleration and priority class of the tenant (see Node placement); `failurePolicy: Fail` |
| `pd-placement-<tenant>` (platform: `pd-placement`) | Validating | same | only the pool's toleration and the node-condition tolerations, no `spec.nodeName` on a new pod, only the tenant's priority classes |
| `pd-backstage-kubernetes-id` | Mutating | workload | copies `app.kubernetes.io/name` into `backstage.io/kubernetes-id` (the Backstage Kubernetes plugin's selector) |
| `pd-namespace-baseline` (+`-kafka`, `-waypoint`) | Generating | namespaces labelled `platform.demo/profile: workload` / `kafka` / `waypoint` | ResourceQuota and LimitRange sized by namespace type (`baseline.types`); service namespaces also a `default-deny` CiliumNetworkPolicy; kept in sync, regenerated within seconds if deleted |
| `pd-secret-store-<tenant>` | Validating | namespaces labelled `platform.demo/tenant=<tenant>` | an ExternalSecret names only its tenant's ClusterSecretStores (`secretStores`) |
| `pd-secret-store-provider` | Validating | cluster | a namespaced SecretStore uses the `kubernetes` provider only (an AWS one would sign in with the platform's role) |

| `pd-mesh-namespace` | Validating | env | the namespace carries `istio.io/dataplane-mode: ambient` (`cluster-bootstrap` sets it) |
| `pd-mesh-no-opt-out` (+`-kafka`) | Validating | workload, kafka | no pod label `istio.io/dataplane-mode` other than `ambient` and no annotation `sidecar.istio.io/status` (Istio skips such a pod); waypoint namespaces are left out because Istio labels its waypoint proxies `none` |
| `pd-no-permissive-mtls` | Validating | cluster | no PeerAuthentication with mode `PERMISSIVE` or `DISABLE`, per port neither. Webhooks skip `istio-system`, so a mesh-wide one there is not checked |
| `pd-environment-hosts-<env>` | Validating | namespaces labelled `platform.demo/tenant=<env>` | a route on a Gateway claims only the environment's hostname (`environmentHosts`) |
Mutations only touch Pods (autogen off), so Deployments stay exactly as rendered and Argo CD sees no drift.

## Modes and rolling out

`defaultAction` is `Audit` in the chart (reports and kubectl warnings, blocks nothing). `../clusters/main/values/policies.yaml` sets `Deny` for the workload scope; the platform scope stays Audit. Override one policy with `actions: { <name without pd->: Audit|Deny }`.

**Rolling out a new policy or scope**

1. Add it with `defaultAction: Audit` (or `actions: { new-policy: Audit }`).
2. Look at what it would block:
   ```bash
   kubectl get polr,cpolr -A                                           # PolicyReports (pass/fail counts per resource)
   kubectl get polr -A -o json | jq -r '.items[] | .metadata.namespace as $ns | .scope as $s | .results[]? | select(.result=="fail") | "\($ns) \($s.kind)/\($s.name) \(.policy): \(.message)"'
   ```
   `kubectl apply` also prints each Audit failure as a `Warning:`.
3. Fix real findings in the charts; add a `PolicyException` only for knowing, documented deviations.
4. Flip to `Deny`, run the live suite (below), merge.

Failure policy is derived from the action: `Fail` when a policy can deny, `Ignore` while auditing, so auditing can never block admission. Webhooks skip `kube-system`, `kube-public`, `kube-node-lease`, `cilium-secrets`, `istio-system`, `karpenter` and `kyverno` (`../gitops/kyverno/values.yaml`): a Kyverno outage must never stop the CNI, the mesh node agents or Karpenter. Those charts therefore carry their own node placement (see Node placement).

## Exceptions

A `PolicyException` lives in the **`kyverno` namespace** (Kyverno ignores exceptions from anywhere else, `features.policyExceptions.namespace`), so nobody can exempt their own workload from inside its namespace. They are rendered from `values.yaml`:

- `verifyImages.unsigned`: images that are knowingly unsigned. Today only `product-catalog-db` (a hand-built image of the shop's in-cluster PostgreSQL, which stays a StatefulSet for now; the same entry is allow-listed by name in the Helm CI). Matched with **CEL on the pod** (label `app.kubernetes.io/name` *and* every container image starting with `mladenovskistefan/product-catalog-db@sha256:`).
- `exceptions`: anything else. Today: the Argo CD application controller has no liveness probe (upstream removed it on purpose).

Do not use `spec.images` in an exception: Kyverno before 1.19.1 ignored it (the exception then disabled verification for the *whole pod*), and matching on CEL is explicit anyway. Every exception needs a `reason`.

## Break-glass

`kubectl exec`, `attach` and `kubectl debug` into pods of the shop namespaces are refused. One exception: in dev, `kubectl exec` needs no annotation (developers get a shell there, INFRA-PLAN 5.3.1; RBAC gives it to them and to admins only). For an incident:

```bash
kubectl -n prod-frontend annotate pod <pod> platform.demo/break-glass=true
kubectl -n prod-frontend exec -it <pod> -- sh
kubectl -n prod-frontend annotate pod <pod> platform.demo/break-glass-          # always remove it again
```

Annotating a pod needs `update` on pods, i.e. the same trust level as exec, but it is a deliberate, visible (audit log, `kubectl get pod -o yaml`) step. Images here are mostly distroless/read-only, so also consider `kubectl debug --profile=restricted`.

## Testing

| Layer | How | What it proves |
|---|---|---|
| Unit tests | `kyverno test policies/tests` (identity, image source, hardening, guardrails, mutation, placement, tenancy: secret stores, mesh, hostnames and the Kafka and waypoint rule sets; `update`: running objects being updated pass every policy). Render first: `helm template policies policies -f clusters/main/values/cluster-bootstrap.yaml -f clusters/main/values/policies.yaml -s templates/<file>.yaml > policies/.rendered/<file>.yaml` | each rule passes good and rejects bad fixtures |
| Rendered environments | `.github/scripts/policy-check.sh <dir with render-envs.py output>` (CI job *Kyverno policy tests*) | every workload/add-on that Argo CD would deploy satisfies the policies that can be evaluated offline; a chart change that admission would refuse fails the PR |
| Admission request | `policies/tests/admission/test.py` (from the repository root) | exec, attach and debug per environment (the subresource is simulated), that RBAC gives a shell to developer in dev only, and who may change network policy in the Kafka and Strimzi namespaces |
| Live | `policies/tests/live/adversarial.sh` (dev, stage and prod, or one with `ENV=`; 48 cases per environment, 46 where there is no in-cluster database; needs cluster-admin) | the policies as deployed: identity theft, foreign/unpinned images, NodePort, foreign HTTPRoute, a non-admin editing CiliumNetworkPolicy, namespace Pod Security, node placement, updates of a running pod, exec/debug with and without break-glass, the dev shell, and that no pod outside reaches argocd-server; each denial is asserted to come from the intended policy |
| Live, mesh and tenancy | `ENV=dev policies/tests/live/mesh-test.sh`, then `ENV=stage`, `ENV=prod` (needs cluster-admin and `python3`, about 3 minutes; creates pods and objects named `mesh-test*` and removes them) | the environments as deployed (chart `environment-rules`, `mesh-policies`): who may call whom, the waypoint cannot be skipped, Kafka ports, timeouts and retries, unencrypted traffic refused (dev), nothing reaches another environment, IAM refuses another environment's parameters, the access roles, in prod one replica per zone |

`kyverno test` cannot see a subresource, so signature checks and what the API server really sends for exec are covered live only. In CI the offline evaluation of the rendered environments skips policies with background scanning off.

## Node placement

INFRA-PLAN NP-2, NP-3, NP-8. The nodes of a pool carry the label `platform.demo/pool=<pool>` and a `NoSchedule` taint with the same key and value (pools `prod`, `nonprod`, `platform`; Terraform node groups and Karpenter NodePools). Every namespace has the label `platform.demo/tenant` (`prod`, `stage`, `dev`, `platform`), set in the namespace list of `cluster-bootstrap`. The values `placement` in `values.yaml` map each tenant to a pool and to its priority classes; per tenant one MutatingPolicy and one ValidatingPolicy are generated (`templates/placement.yaml`).

- **Mutation** (on pod creation): `nodeSelector` of the tenant's pool (overwrites a pool the pod picked), the pool toleration (other tolerations stay), `priorityClassName` unless the pod names one (with it, the `priority: 0` the API server had filled in is removed, or the pod would be refused). Prod has a lower class for `ad-service`, `recommendation-service`, `review-service` and `email-service`; the platform tenant for `backstage`, `reloader` and the monitoring namespaces. Idempotent. `failurePolicy: Fail`: the pool nodes are tainted, so a pod created without the mutation would stay Pending for ever.
- **Validation**: a toleration that is neither the tenant's pool toleration nor a node-condition one (`tolerationKeys`) is refused; the platform tenant may also tolerate `cni.istio.io/not-ready` (`tenants.platform.tolerationKeys`: Argo CD, External Secrets and Reloader run before Istio CNI is on the nodes, I-13) (this includes a toleration without a key, which tolerates everything, and `Exists` on the pool key); so are `spec.nodeName` on a new pod (it skips the scheduler and the taints; a running pod has the scheduler's node, so updates are not checked for it) and a priority class that is not the tenant's. The platform tenant is only reported unless `enforcePlatform: true`, like the other platform checks.
- **The tenant label is what the policies trust.** Unlike the other policies they select by label, because the namespace list is generated from it (INFRA-PLAN 5.3.2). Changing a namespace label needs rights tenants do not have; Argo CD (project `bootstrap`) and admins set it. A namespace without the label is not placed: its pods stay Pending.
- **What is not placed by these policies**: namespaces the webhooks skip (`kube-system`, `kyverno`, `istio-system`, `karpenter`, ...) and everything installed before Kyverno (External Secrets, Reloader). Their charts set `nodeSelector`, `tolerations` and `priorityClassName` themselves (`gitops/kyverno/values.yaml`, `gitops/layers/security/application-external-secrets.yaml`, `application-reloader.yaml`, `gitops/layers/platform/application-metrics-server.yaml`, `application-karpenter.yaml`); DaemonSets that must run on every node (Alloy, in a platform namespace) need an exception.
- The priority classes are created by `cluster-bootstrap` (`priorityClasses`); `render-envs.py` fails when `placement` names one that is missing, or a namespace has a tenant that `placement` does not know.
- Tests: `tests/placement` (the Kyverno CLI test gets the namespace labels from its `values`, it does not read them from Namespace objects); live: `tests/live/adversarial.sh`.

## Who may sign an image

`pd-verify-images` and the `Cosign verify images` job of the Helm CI accept a signature only when the certificate identity (the workflow
that ran the signing step) matches an entry of `verifyImages.signers` in `values.yaml` - and nothing else. The old pattern accepted *any*
workflow file of *any* repository of either owner; now each form that exists is listed, with the reason it exists and when it can go:

| Signer (identity of the certificate) | Why it exists | Remove when |
|---|---|---|
| `https://github.com/platform-boutique/platform-demo-workflows/.github/workflows/service-publish.yaml@<40-hex>` | the flat publish workflow every app repository calls: all new images | never (it is the current pipeline) |
| `.../platform-boutique/platform-demo-workflows/.github/workflows/docker-promote.yaml@<40-hex>` | previous generation (v3.0 - v3.3); signed checkout-service `sha-d016e02` (dev, stage) and the portal image `0.1.1` | no digest in `envs/*/values` (or a rollback target) and no platform image was signed this way |
| `.../mladenovskistefan111/platform-demo-workflows/.github/workflows/docker-promote.yaml@<40-hex>` | the same workflow before the repository moved to the organisation (certificates keep the owner of the time): the v1.0.0 images in stage and prod | stage and prod run digests signed under `platform-boutique` and no rollback target predates the move |
| `.../mladenovskistefan111/<service>/.github/workflows/ci-main.yaml@refs/heads/feat/otlp-grpc-telemetry` (the 10 service names) | the oldest per-repository pipeline; the umbrella chart's default values (`platform-demo/values*.yaml`) still pin such digests | the umbrella chart pins digests signed by one of the entries above, or is retired |

Pinning: workflows of `platform-demo-workflows` must be called by a 40-character commit SHA (`@<40-hex>`), which is how every caller pins them;
a branch, a tag or a short SHA in the identity is refused. Per-repository `release.yaml` / `ci.yaml` signatures and any workflow of
another repository are not accepted: no image the charts reference carries them.

**How it was verified (2026-10-23, cosign v3.1.3, `--new-bundle-format=false`):** every `mladenovskistefan/*` digest in the rendered charts
(23 images: `envs/*`, the umbrella chart, the portal) was verified with the combined regexp: 22 pass, the 23rd is the unsigned
`product-catalog-db` (allow-listed). The signers of the real signatures are exactly the last three rows above; no real image is signed by
`service-publish.yaml` yet (it is new) - that identity is covered by the fixtures only. The Kyverno CLI 1.19.1 also evaluated the rendered
policy against three real signed images (one per identity form) and an unsigned one on Docker Hub: signed pass, unsigned fails; with only
the `service-publish` entry left, the three signed ones fail (so the list is an OR and the identity matters). That run needs the network and Docker Hub quota, so it is a
manual check: `kyverno apply <rendered pd-verify-images> --resource <pods with the digests>`.

**Tests (no network):** `policies/tests/signer-identities/fixtures.yaml` lists identities that must be allowed (real ones and a
`service-publish` one) and look-alikes that must be refused (foreign owner or repository, other workflow files of the workflows repository,
branch/tag/short-SHA refs, a service repo's own `publish.yaml`, `release.yaml`, ...). `.github/scripts/signer-identities.py test` renders the
real policy and checks the fixtures against its regexps and against the CI gate's combined regexp, that the template carries exactly the
list, that no cluster values file overrides it, and that every entry is covered by an allowed fixture; `policy-check.sh` runs it. The
Kyverno CLI cannot verify signatures offline, hence the identity-level test instead of a `kyverno-test.yaml`.

## Docker Hub and signature verification (read this)

`pd-verify-images` reads the image manifest and its `sha256-<digest>.sig` from Docker Hub **at every pod admission**. Anonymous pulls are limited (100 per hour per IP; on AWS all nodes share the NAT gateways' addresses), and for an enforcing policy a lookup *error* is a denial (`failurePolicy` does not change that). Therefore:

- background re-verification is off (`evaluation.background.enabled: false`);
- the policy reads Docker Hub with the read-only token in the Secret `kyverno/dockerhub-read` (`verifyImages.pullSecret`). External Secrets creates it from Parameter Store (`/platform-demo/dockerhub/username|token`, see the infra repository's `docs/secrets.md`); the GitOps order installs Kyverno only after that Secret exists. The Secret never goes into Git;
- the policy is enforced in every shop environment. If a lookup misbehaves on a first deploy, demote only this policy while debugging: `actions: { verify-images: Audit }` in `clusters/main/values/policies.yaml`.

Expected behaviour (from the unit tests and the earlier checks on the former local cluster, which no longer exists): all deployed service images verify; an image without a valid signature is denied (`image signature verification failed`); the `product-catalog-db` exception admits only that image under its own label. **Not yet verified on EKS.**

## Gotchas found building this

- **CEL: an absent map key is an error, not `false`.** `labels['x'] == 'y'` on an object without that label errors; with `failurePolicy: Fail` that turned ordinary namespace updates into denials in a first draft. Always `'x' in labels && labels['x'] == 'y'`. The unit tests cover it.
- `image()` normalises references (`mladenovskistefan/x` -> registry `index.docker.io`, repository `mladenovskistefan/x`; `redis` -> `library/redis`), but `matchImageReferences` globs match the string **as written in the pod** (`mladenovskistefan/*`, not `index.docker.io/...`).
- Server-side apply merges `validationActions` (a set) across field managers: a leftover `kubectl apply` made a policy show `[Deny, Audit, Warn]` after Argo CD changed it. Change policies through Git; if you must patch live, `kubectl apply --server-side --force-conflicts --field-manager=kubectl` the rendered chart again afterwards.
- `kubectl get vpol` shows `READY` empty for a while after creation; `status.conditionStatus.ready` is the field. "Not ready" with *missing permissions* means the reports controller lacks RBAC for that kind (`extraResources` in `../gitops/kyverno/values.yaml`).
- A `GeneratingPolicy` needs the background controller to be allowed to create what it generates (CiliumNetworkPolicy is added in the Kyverno values).
- The LimitRange generated by the baseline fills in requests/limits **before** validation, so `pd-require-resources` only bites where the baseline does not exist (platform namespaces) or the pod sets partial values.
- Kubernetes Pod Security (`restricted` label on the namespace) is still the first line for privileged/host* settings; Kyverno deliberately does not duplicate it.
- A validating rule holds for updates too: it must pass what the scheduler and the controllers added to a running object (`tests/update`), or finalizers, labels and annotations can no longer be changed.
- `kyverno test` counts a resource that no policy selects as passed, whatever result was expected: check with `--detailed-results` that a new case is not `Excluded`.
- Metrics: Kyverno exposes Prometheus metrics; they are not scraped yet.

## Adding a workload

Add its name to `identity.workloads` (and a ServiceAccount of the same name; the charts do that), and, if it uses a new image repository, to `images.workload.repositories`. The Helm CI fails the PR otherwise.

## Adding a shop environment

Declare its namespaces in `../clusters/main/values/cluster-bootstrap.yaml` (name `<env>-...`, `profile`, `tenant`): the policed namespaces follow from the list. Add `placement.tenants.<env>` and `secretStores.<env>` in `values.yaml`, and add a fixture for a new namespace next to the existing ones in `tests/` (see `tests/pod-identity`). The workload names (`identity.workloads`) and image repositories are the same in every environment.
