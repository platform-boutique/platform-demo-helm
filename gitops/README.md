# GitOps: how Argo CD deploys this repository

After `terraform apply` the cluster contains Cilium (with SPIRE mutual authentication and WireGuard), the EBS CSI driver, CoreDNS, a default `gp3` StorageClass, the namespaces `argocd`, `external-secrets` and `karpenter`, the service accounts that carry an IAM role (External Secrets, Karpenter, AWS Load Balancer Controller), **Argo CD** (chart `argo/argo-cd` 10.10.0, bootstrap values only), and two objects Terraform creates from [`bootstrap/root.yaml`](bootstrap/root.yaml): the AppProject `platform-admin` and the Application `platform-root`. **Everything else comes from this repository**, through an app-of-apps with five layers, of which the fifth is the shop in dev, stage and prod. Nothing is applied by hand.

```
platform-root  (Terraform; path gitops/apps)
 |-- AppProjects (wave -10): platform-admin, bootstrap, secrets, security, mesh, lb-controller, karpenter, platform, environments, dev, stage, prod
 |-- layer-bootstrap  (wave 0)   gitops/layers/bootstrap
 |     `-- cluster-bootstrap          namespaces + labels
 |-- layer-security   (wave 10)  gitops/layers/security
 |     |-- external-secrets  (0) -> external-secrets-config (10) + reloader (10) -> kyverno (20) -> policies (30)
 |-- layer-mesh       (wave 15)  gitops/layers/mesh
 |     `-- istio-base (0) -> istiod (10) -> istio-cni (20) -> ztunnel (30) -> mesh-policies (40)        Istio ambient, namespace istio-system
 |-- layer-platform   (wave 20)  gitops/layers/platform
 |     |-- platform-network-policies (0) -> aws-load-balancer-controller (5) + strimzi-operator (5) + karpenter (5) -> platform-addons ApplicationSet (10) + metrics-server (10) + karpenter-nodes (10) -> argocd (20)
 |     |                                     `-- platform-gateway, dex, backstage, dev-/stage-/prod-kafka   (clusters/main/addons.yaml)
 `-- layer-workloads  (wave 20)  gitops/layers/workloads        one ApplicationSet per environment (directory.include in apps/layer-workloads.yaml)
       `-- workloads-<env> ApplicationSets -> <env>-<app> x 14   (envs/<env>/workloads.yaml) for dev, stage, prod
```

**All three environments are on.** To switch one off, leave its ApplicationSet out of `directory.include` in `apps/layer-workloads.yaml`.

## Layers, waves, why this order

Sync waves order the Applications *inside* one parent: Argo CD syncs a wave, waits until everything in it is Healthy, then starts the next. Layer Applications are the unit of ordering; waves inside a layer order its Applications.

Argo CD has no health for an Application itself, so the waves wait only because of the check in `argocd/values.yaml` (`configs.cm`; Terraform's bootstrap values carry the same text): an Application is Healthy once a sync has finished and the health computed after it is Healthy. Every Application and ApplicationSet template, and `platform-root`, retries a failed sync without limit (`retry.limit: -1`, at most 3 minutes apart), and each retry takes the newest commit (`refresh: true`). So a slow start delays the platform instead of ending the sync for good. A child whose source cannot be read, or whose sync has been retried 5 times, counts as Degraded: that ends the waiting sync of its parent, whose retry then applies a fix to the child's own Application file.

A retry renews the commit, not the Application's own settings: path, chart version and inline values stay as they were when the sync started. After changing one of those for an Application whose sync keeps failing, end that sync once: `kubectl -n argocd patch application <name> --type merge -p '{"status":{"operationState":{"phase":"Terminating"}}}'`.

| Layer / wave | Application | Project | What it is | Why here |
|---|---|---|---|---|
| bootstrap / 0 | `cluster-bootstrap` | `bootstrap` | Chart `cluster-bootstrap/` with `clusters/main/values/cluster-bootstrap.yaml`: every Namespace with its Pod Security, Kyverno-profile and tenant labels (wave -10) and the PriorityClasses (-5) | Namespaces must exist, labelled, before secrets, policies or apps; the priority classes before the first pod that names one |
| security / 0 | `external-secrets` | `secrets` | External Secrets Operator (chart 2.11.0) | CRDs and webhook first |
| security / 10 | `external-secrets-config`, `reloader` | `secrets` | ClusterSecretStore + ExternalSecrets (`sso/dex-secrets`, `backstage/backstage-secrets`, `argocd/argocd-oidc`, `monitoring/grafana-oidc`, `kyverno/dockerhub-read`, the cache connection of each environment), Reloader | An ExternalSecret is Healthy only once its Secret exists, so the next wave cannot start without them |
| security / 20 | `kyverno` | `security` | Kyverno 1.19 (chart 3.9.1), 2 admission replicas on the host network | After `kyverno/dockerhub-read` exists ("Kyverno waits for it") |
| security / 30 | `policies` | `security` | Chart `policies/` (enforcing: workload scope; reporting: platform scope), incl. node placement by tenant | Needs the Kyverno CRDs |
| mesh / 0 | `istio-base` | `mesh` | Istio CRDs and the default validating webhook (chart `istio/base` 1.32.2) | The CRDs before anything that uses them |
| mesh / 10 | `istiod` | `mesh` | The control plane, from the vendored chart `istiod/` (upstream 1.32.2 plus a host-network switch) with `clusters/main/values/istiod.yaml`: profile ambient, node network, platform pool, `meshConfig.defaultHttpRetryPolicy.attempts: 0`, untaint controller | The node agents need istiod; Healthy only with a Ready pod |
| mesh / 20 | `istio-cni` | `mesh` | The CNI node agent (DaemonSet, every node, tolerates all taints; chart `istio/cni` 1.32.2) | Redirects enrolled pods' traffic to ztunnel; istiod removes the startup taint when it is Ready |
| mesh / 30 | `ztunnel` | `mesh` | The per-node proxy (DaemonSet, every node, tolerates all taints; chart `istio/ztunnel` 1.32.2) | After istiod and the CNI agent: needs istiod for certificates and the CNI agent for redirection |
| mesh / 40 | `mesh-policies` | `mesh` | Chart `mesh-policies/`: strict mutual TLS for the whole mesh, and a Service behind a waypoint is closed until a policy opens it | After istiod, whose webhook checks these objects |
| platform / 0 | `platform-network-policies` | `platform` | Default-deny + allow rules for argocd, sso, backstage, gateway-system (the Istio gateway `other` is the way in), strimzi-system and the prod gateway; the kubelet probe rule of meshed pods; ingress rules of the observability backends, the two gateway collectors and Grafana | Rules exist before the pods |
| platform / 5 | `aws-load-balancer-controller` | `lb-controller` | AWS Load Balancer Controller (chart 3.8.0) in `kube-system`, on the host network (webhooks 9444); registers nodes in Terraform's target groups; no Ingress, no load balancers | The `TargetGroupBinding` CRD and webhooks before the gateways' bindings (wave 10) |
| platform / 5 | `strimzi-operator` | `platform` | Strimzi cluster operator (chart 1.4.0, `strimzi.io/charts`) in `strimzi-system`, on the platform pool, watching `dev-kafka`, `stage-kafka`, `prod-kafka`, with Strimzi's generated NetworkPolicies off (they block the mesh port 15008) | The Kafka CRDs and the operator must exist before the Kafka resources of the add-ons (wave 10) |
| platform / 5 | `karpenter` | `karpenter` | Karpenter (chart 1.15.5, `oci://public.ecr.aws/karpenter`) in `karpenter`, on the platform pool | The NodePool and EC2NodeClass CRDs before `karpenter-nodes` |
| platform / 10 | `karpenter-nodes` | `karpenter` | Chart `karpenter-nodes/`: NodePool and EC2NodeClass of `prod` and `platform` (extra Spot nodes, at most 8 vCPU each; same labels, taints and security groups as the managed node groups) | Needs the CRDs and the controller |
| platform / 10 | ApplicationSet `platform-addons` | `platform` | `platform-gateway` (two Istio gateways, bindings, routes), `dex`, `backstage`, `stage-observability`, `prod-observability`, `node-collector` and `grafana` ([Observability](#observability)), `dev-kafka`, `stage-kafka`, `prod-kafka` (chart `strimzi-kafka`, one per environment), `dev-rules`, `stage-rules`, `prod-rules` (chart `environment-rules`, project `environments`) and `dev-db-bootstrap`, `stage-db-bootstrap`, `prod-db-bootstrap` (chart `db-bootstrap`: the databases and database users inside that environment's RDS) (from `clusters/main/addons.yaml`) | Admission control and secrets are in place |
| platform / 10 | `grafana-dashboards` | `platform` | Grafana's dashboards: a ConfigMap in `monitoring`, built from `grafana/` of platform-demo-observability (`main`) | Next to Grafana itself |
| platform / 10 | `metrics-server` | `platform` | metrics-server (chart 3.14.0) in `kube-system`, on the host network (port 4443); with its own platform placement | `metrics.k8s.io` for HorizontalPodAutoscalers and `kubectl top`; the API server must reach it, which the pod network does not allow |
| platform / 20 | `argocd` | `platform-admin` | Argo CD managing itself from `argocd/values.yaml` (admin off, Dex SSO) | Last on purpose: `admin.enabled=false` is applied only after the `argocd-oidc` Secret exists and Dex was deployed |
| workloads / 20 | ApplicationSets `workloads-dev`, `workloads-stage`, `workloads-prod` | `dev`, `stage`, `prod` | The shop three times: 14 services, each in its own namespace `<env>-<app>`, on RDS, ElastiCache and the Kafka of `<env>-kafka` (no in-cluster stores) | Needs security (policies, mutation, secrets) but not Dex/Backstage, hence the same wave as platform: a missing GitHub OAuth parameter must not keep the shop from deploying |

Generated Applications (ApplicationSets) cannot be ordered against each other - the controller creates them, a sync does not - so the shop's services and the add-ons rely on retries until their dependencies are up (as before).

**Projects (least privilege).** `platform-admin` (Argo CD itself and the layer definitions, cluster-admin, unchanged and mirrored by Terraform), `bootstrap` (Namespace, PriorityClass and the access roles: ClusterRoles, their bindings, RoleBindings), `secrets` (the two operators, CRDs and webhooks), `security` (Kyverno and the policies), `mesh` (Istio: CRDs, cluster roles, webhook configurations; destination `istio-system` only), `lb-controller` (the Load Balancer Controller: CRDs, cluster roles, webhooks; destination `kube-system` only), `karpenter` (Karpenter: CRDs, cluster roles, NodePools, EC2NodeClasses), `platform` (namespaced add-on resources, the Strimzi CRDs, incl. the gateways' Gateways, routes and bindings in `gateway-system` and `prod-gateway`, the two ClusterRoles Dex/Backstage need and the metrics-server `APIService`; **no Namespace rights**), `environments` (the `<env>-rules` add-ons: only ConfigMaps, Gateways, HTTPRoutes, AuthorizationPolicies, DestinationRules and CiliumNetworkPolicies, only in `dev-*`, `stage-*`, `prod-*`), `dev`, `stage`, `prod` (one per tenant: namespaced resources in that environment's service namespaces only, no cluster-wide objects, no quota or LimitRange changes, no network policy, Istio or Gateway API objects, no Endpoints). The layer Applications themselves are in `platform-admin`: anyone who may create Applications in the `argocd` namespace can name any project, so only the leaf projects carry the restrictions.

## Istio ambient (layer `mesh`)

- **Versions:** all four charts are pinned to 1.32.2 (Istio 1.32 is built with Gateway API v1.7.0, which Terraform vendors). Change them together. `istio/base`, `istio/cni` and `istio/ztunnel` come straight from `https://blob.istio.io/istio-release/charts`; `istiod` is vendored in [`istiod/`](../istiod/README.md) because the upstream chart cannot run on the host network.
- **Namespace:** `istio-system`, declared in `cluster-bootstrap` (Pod Security `privileged`: the CNI agent and ztunnel are privileged and use hostPath, istiod uses the host network). Kyverno's webhooks skip it (`gitops/kyverno/values.yaml`), so the placement policy does not reach it: istiod carries the platform pool's `nodeSelector`, toleration and `platform-high` itself; the CNI agent and ztunnel are DaemonSets that tolerate every taint (`operator: Exists`) and run on every node.
- **Webhooks on the node network (I-01):** the EKS control plane cannot reach pod addresses on the Cilium overlay, so istiod runs with `hostNetwork` (port 15017 for the webhooks). Terraform must open, in the node security group of the platform pool and from the control plane, TCP 15017 (and the Load Balancer Controller's 9444, see below). Host ports istiod takes on its node: 8080, 15010, 15012, 15014, 15017.
- **Retries off:** `meshConfig.defaultHttpRetryPolicy.attempts: 0`; retries come per safe method in HTTPRoutes (INFRA-PLAN 5.5).
- **Startup taint (I-13):** Istio offers one. istiod's untaint controller (`taint.enabled`) removes the taint `cni.istio.io/not-ready` from a node when the Istio CNI pod there is Ready. Istio never sets the taint: the node groups (Terraform) and the Karpenter NodePools (`startupTaints`) create nodes with `cni.istio.io/not-ready` (effect `NoSchedule`), next to Cilium's own startup taint. Without it, pods that start before the agent is ready are not captured and fail under strict mTLS. Test in session 1.
- **What tolerates it:** whatever must run before the mesh layer on a new cluster, or the sync would deadlock: istiod (its chart adds the toleration), the CNI agent and ztunnel (every taint), Argo CD, External Secrets, Reloader and Kyverno (their values). Terraform does the same for what it installs (CoreDNS, EBS CSI controller, Cilium operator, the Argo CD bootstrap). Shop pods must not tolerate it: the placement policy allows it to the platform tenant only.
- **Webhook configuration drift:** istiod writes its CA bundle (and the failure policy of the validating webhook) into the webhook configurations; the Applications ignore those fields (`ignoreDifferences` with `RespectIgnoreDifferences`).

## How to ...

- **Add a shop app or a platform add-on:** one line in `envs/<env>/workloads.yaml` (every environment that should run it) or `clusters/main/addons.yaml` (`{ app, chart, namespace }`), values in `envs/<env>/values/<app>.yaml` or `clusters/main/values/<app>.yaml`. *The namespace must be declared in `clusters/main/values/cluster-bootstrap.yaml`* (with its labels): the ApplicationSets do not create namespaces, so an undeclared one fails the sync, and CI (`render-envs.py`, `inject-namespaces.py`) fails the pull request first. A new shop app also needs its name in `policies/values.yaml` (`identity.workloads`); step by step in [docs/environments.md](../docs/environments.md).
- **Add a cluster-level piece:** a file in `gitops/layers/<layer>/` with a `argocd.argoproj.io/sync-wave` annotation; pick the layer by what it needs.
- **Switch a layer off:** delete its `apps/layer-<name>.yaml` (the shop: `apps/layer-workloads.yaml`). Do not empty a list in `envs/<env>/workloads.yaml`: CI reads the environments' namespaces from it and fails. Namespaces are never pruned (`Prune=false,Delete=false`), so PVCs survive.
- **A new shop environment:** `envs/<new>/workloads.yaml` + `values/`, plus its namespace in the lists that CI cross-checks; the checklist is in [docs/environments.md](../docs/environments.md). Application names are `<env>-<app>`, so they never clash.
- **Another cluster:** to target one, register it in Argo CD and put `cluster: <name>` on the entries (the ApplicationSets read it, default `in-cluster`), then add the destinations to the projects. The platform of a second cluster gets its own `clusters/<name>/` directory (the add-ons ApplicationSet already reads `clusters/*/addons.yaml`; give its Applications a name prefix then, see the comment in `applicationset-addons.yaml`).
- **Promote or roll back an image:** the pipeline runs in the application repository (its Publish run): after a merge it opens the dev pull request here, then waits for one click per environment (GitHub environments `stage` and `prod` of that repository) and opens the stage and prod pull requests. Each promotion changes `image.tag` and `image.digest` in `envs/<env>/values/<app>.yaml` and passes the normal checks (required check: `gate`). The manual forms here are Actions -> *Promote* (several apps at once, optional `version`) and *Rollback*. See [docs/promote.md](../docs/promote.md). A new service must also be added to the `app` options of both manual workflows (CI tells you the exact line).

## First boot: from "terraform apply finished" to "everything synced"

1. **You, once, before the first apply or at any time before step 4:** type the secrets that cannot be generated into Parameter Store (SecureString, `/platform-demo/...`): see the infra repository's `docs/secrets.md` for the table (GitHub OAuth App id and secret for Dex, a GitHub token for Backstage, a read-only Docker Hub token for Kyverno). The OAuth App's callback is `https://dex.platform-demo.click/callback`.
2. `platform-root` syncs `gitops/apps` (a few seconds): the AppProjects, then the four layer Applications.
3. **bootstrap** (seconds): the namespaces appear with their labels.
4. **security** (about 5-10 minutes): External Secrets, then its configuration; the layer stays at this step until every ExternalSecret reports Ready, i.e. until the Parameter Store entries exist (a missing one shows as `SecretSyncedError` on the ExternalSecret: `kubectl get externalsecrets -A`). Then Kyverno, then the policies. The mesh, the platform and the shop are later waves of `platform-root` and wait behind this.
5. **platform and workloads** in parallel: network policy, Gateway/Dex/Backstage, the shop (database first by retries), finally Argo CD applies its own configuration: from that moment the local admin is off and sign-in is GitHub through Dex.
6. Done when `kubectl -n argocd get applications` shows everything `Synced` and `Healthy`, and https://argocd.platform-demo.click, https://backstage..., https://shop... answer.

If something is stuck: `kubectl -n argocd get applications -o wide`, then `argocd app get <name> --core` (needs no login; cluster-admin IAM is the break-glass path).

A sync that waits for something which stays `Progressing` does not time out, and until it ends Argo CD takes no newer version of that parent's own files (a child still follows Git by itself). If the fix is in those files (`apps/` for `platform-root`, `layers/<layer>/` for a layer), end the sync after merging it: `argocd app terminate-op <name> --core`. The next sync uses the newest commit.

## What Terraform must provide (contract)

Namespaces `argocd`, `external-secrets` (ServiceAccount `external-secrets` with the IRSA annotation); Cilium with `authentication.mutual.spire` (server as root, gp3 PVC), WireGuard; the Gateway API CRDs (experimental channel, v1.7.0); default StorageClass `gp3`; an ALB that terminates TLS, with host rules to two target groups (names `platform-demo-gw-prod`: `shop`, and `platform-demo-gw-other`: everything else) that forward HTTP to the fixed node ports **30080** (prod gateway, targets: prod pool) and **30081** (other gateway, targets: platform pool), with the security group rules for them and health checks; an IAM role for the Load Balancer Controller (IRSA; output `load_balancer_controller_role_arn`, limited to registering targets in these two target groups) with the ServiceAccount `kube-system/aws-load-balancer-controller` annotated with it; node security group rules from the control plane for the webhook ports of istiod (15017) and the Load Balancer Controller (9444); managed node groups that create nodes with the startup taint `cni.istio.io/not-ready` (NoSchedule); for Karpenter (the namespace `karpenter` with the ServiceAccount `karpenter` annotated with its IRSA role; node role `platform-demo-karpenter-node` with an access entry; queue `platform-demo-karpenter`; the tag `karpenter.sh/discovery=platform-demo` on the private subnets and the node security group, and `platform.demo/pool=<pool>` on the pool security groups); Route 53 records for argocd, backstage, dex, grafana, shop, dev.shop, stage.shop (and a certificate that covers `*.shop.platform-demo.click`: the wildcard `*.platform-demo.click` stops at one label); Argo CD helm release `argocd` (chart 10.10.0, `server.insecure=true`, the Application health check of `argocd/values.yaml`); `root.yaml` mirrored. **The ALB must also admit the NAT gateways' public addresses on 443**: Argo CD and Backstage fetch `https://dex.platform-demo.click` from inside the cluster, which goes out through the NAT gateway and back in through the ALB.

## Namespaces and Pod Security

All namespaces are declared in [`clusters/main/values/cluster-bootstrap.yaml`](../clusters/main/values/cluster-bootstrap.yaml): Pod Security level, Kyverno profile (`workload` for the shop) and tenant (`prod`, `stage`, `dev`, `platform`). Spot interruption of the node that hosts the only Kyverno replica is mitigated by two replicas on two different nodes (host port 9443); with one node left, the second replica stays Pending and the PDB blocks a drain.

## Network policy

Cilium keeps static walls, one set per environment, and Istio decides who may call whom inside it. Both come from chart `environment-rules` (add-on `<env>-rules`, project `environments`), so a service chart cannot change them: on top of the default-deny Kyverno generates per service namespace (`<env>-<app>`), nothing passes between dev, stage and prod, and a service reaches its own environment (mesh port 15008), DNS and what `walls.services` lists for it (database, cache, Kafka, AWS APIs). Each environment has one waypoint that admits only the named callers and holds the timeouts and retries. Kafka's rules are in chart `strimzi-kafka`, those of the platform namespaces and the prod gateway, and the rule that admits kubelet probes of meshed pods (`169.254.7.127`), in `platform-network-policies`.

### After the first real deploy: verify

```bash
kubectl -n argocd get applications                      # all Synced / Healthy
cilium status --wait                                     # Cilium and Operator OK
kubectl -n platform-demo exec deploy/frontend -- true    # refused (break-glass policy) - expected
kubectl get externalsecrets -A                           # all SecretSynced / Ready
kubectl get vpol,mpol,ivpol,gpol                         # all READY
kubectl -n kube-system exec ds/cilium -- cilium-dbg monitor --type drop    # on a node; nothing unexpected (there is no Hubble)
kubectl -n istio-system get pods -o wide; kubectl get nodes -o custom-columns=NAME:.metadata.name,TAINTS:.spec.taints[*].key   # ztunnel and the CNI agent on every node; no cni.istio.io/not-ready left
kubectl get gateways,targetgroupbindings -A              # both gateways Programmed; one binding per gateway
policies/tests/live/adversarial.sh                       # live admission suite
curl -sI https://argocd.platform-demo.click | head -3    # 200 from the ALB through the gateway; the same for backstage, dex (/.well-known/openid-configuration), shop, dev.shop, stage.shop
```

## Observability

The chart [`observability/`](../observability/values.yaml) is one stack: Mimir, Loki, Tempo and Pyroscope, each monolithic with one replica and a `gp3` volume, on the platform pool. It is installed twice, `stage-observability` in `stage-monitoring` and `prod-observability` in `prod-monitoring` (dev has none); what differs (buckets, sizes) is in `clusters/main/values/<stack>-observability.yaml`. Terraform creates the two namespaces and, in each, the service accounts `mimir`, `loki`, `tempo` and `pyroscope` with the stack's IAM role (it holds the AWS account id). Loki, Tempo and Pyroscope are upstream charts pinned in `observability/Chart.yaml`; Mimir is the chart's own template, because there is no monolithic upstream chart. Change the Mimir image by tag and digest together.

- **Tenants** (header `X-Scope-OrgID`, set by the collectors): `prod` and `platform` in the prod stack, `stage` in the stage stack.
- **Data:** 3 days retention in every backend, in the S3 buckets of `stacks/foundation` (infra-terraform), one IAM role per stack. The volume holds recent data that is not in S3 yet; a Spot interruption can lose it. Mimir and Loki flush to S3 on a normal shutdown. Pyroscope keeps the index of its blocks (the metastore) on the volume: when the volume is deleted, as by a destroy, the profiles stay in S3 but cannot be queried.
- **Access:** no login. `platform-network-policies` lets only pods of the stack's namespace and Grafana (`monitoring`) reach them.
- **Gateway collector** (Grafana Alloy, Service `alloy` in each stack, `observability/files/*.alloy`): the only way into the backends. Services of that environment send traces and metrics (4317) and profiles (4040), browsers post to `/collect` on the shop's hostname (12347), the node collector sends logs and metrics. It sets the tenant.
- **Node collector** (chart `node-collector/`, namespace `node-collector`, every node): container logs and container metrics through the Kubernetes API and the kubelet, no host path. dev is ignored; stage and prod go to their stack, everything else to the prod stack as tenant `platform`. Its namespace has no tenant label, or Kyverno would pin it to one node pool.
- **Grafana** (chart `grafana/`, namespace `monitoring`, `https://grafana.platform-demo.click`): sign-in with GitHub through Dex (team `platform-admin` is Admin, everybody else Viewer), no database and no volume, so what is saved in the UI is gone after a restart. Data sources `<tenant>-mimir|loki|tempo|pyroscope` and `cloudwatch`; dashboards come from platform-demo-observability and use the variable `Environment`.
- **Live test** (read-only, after traffic in stage and prod): `observability/tests/observability-test.py`; after a destroy and a deploy, `--before 2h` also asks for the old data.

## Gateways on EKS

`platform-gateway` declares **two Istio gateways** (Gateway API, GatewayClass `istio`; INFRA-PLAN 5.6): `prod` in `prod-gateway` (tenant prod, so Kyverno places it on the prod pool; host `shop`) and `other` in `gateway-system` (platform pool; every other host). Each has:

- a ConfigMap (`<gateway>-options`, the Gateway's `infrastructure.parametersRef`) that makes the Service Istio generates (`<gateway>-istio`) a **NodePort with a fixed port** (30080 prod, 30081 other) and sets the replicas. Istio would otherwise create a `LoadBalancer` Service, and Kyverno refuses those (`pd-no-loadbalancer-services`);
- a `TargetGroupBinding` that the AWS Load Balancer Controller (`aws-load-balancer-controller`, platform layer wave 5) uses to register the nodes of the gateway's pool (`nodeSelector` on the pool label) in the Terraform target group of that gateway, found by name. The controller creates no load balancer and no security group rule: Terraform owns both;
- an HTTP listener on port 80 that accepts routes only from the namespaces of its tenants (`platform.demo/tenant`: prod from `prod`; other from `dev`, `stage`, `platform`).

HTTPRoutes (one per entry of `routes`, in the namespace of the Service) cover the shop (`shop` on `prod`, `dev.shop` and `stage.shop` on `other`), argocd, backstage, dex and grafana under `platform-demo.click`; on the prod and stage shop hostnames `/collect` goes to the gateway collector of that stack (a ReferenceGrant in `<env>-monitoring` allows it). TLS and the HTTP-to-HTTPS redirect are the ALB's. The gateway's Envoy replaces `X-Forwarded-Proto` with the scheme of its own connection, so each route sets `X-Forwarded-Proto: https` explicitly. Argo CD runs with `server.insecure` (plain HTTP behind the ALB). There is no Hubble route: Hubble is gone.

The Load Balancer Controller runs on the node network like istiod (webhooks, port 9444; I-01) and finds the VPC by its `Name` tag (`vpcTags`), because the instance metadata service is not reachable from pods (hop limit 1) and the VPC id changes with every deploy. Its IAM role annotation holds a placeholder for the account id.

## Operating

```bash
kubectl -n argocd get applications,applicationsets
kubectl -n argocd annotate application <name> argocd.argoproj.io/refresh=hard --overwrite     # force a re-read of Git
argocd app diff <name> --core        # CLI in "core" mode talks to the cluster directly (set the kubectl namespace to argocd)
```

Git is polled every 2 minutes. There are no local accounts (`admin` is disabled): people sign in through Dex with GitHub, and what they may do follows from their teams (below).

## Access roles

One role per GitHub team of `platform-boutique` (`platform-admin`, `developer`, `operator`, `viewer`). A person in several teams gets the sum, so the admin team wins; someone in none of them gets nothing.

| Role | dev | stage | prod | platform |
|---|---|---|---|---|
| platform-admin | all | all | all | all |
| developer | deploy, restart, logs, shell | read, logs | read | none |
| operator | read | deploy, restart, logs | deploy, restart, logs | none |
| viewer | read | read | read | read |

Everyone but platform-admin: no Secrets, no shell into stage or prod, no hand changes to network walls, access rules or quotas (Git only).

- **Argo CD** (`argocd/values.yaml`, `configs.rbac`): deploy is Sync, restart is the Restart action of a Deployment or StatefulSet. The environments are the AppProjects `dev`, `stage`, `prod`; every other project is platform, which includes the Kafka of each environment. The web terminal is off, so there is no shell here.
- **Kubernetes** (`../cluster-bootstrap/`, values `access`): the same teams by group name. Restart is deleting a pod, shell is `kubectl exec`, and exec still needs the break-glass annotation on the pod ([policies](../policies/README.md#break-glass)). **Nothing signs in to the API with these groups yet**: EKS has to be told to, in Terraform. Until then only IAM identities reach it.

## Secrets

Git holds no secrets. They come from Parameter Store through External Secrets; the table of parameters is in the infra repository (`docs/secrets.md`), not repeated here.

## Branch testing and `targetRevision`

All Git references here say `main`. To test a branch, change them in a throw-away commit on that branch (`targetRevision:` in `bootstrap/root.yaml`, `apps/layer-*.yaml`, `layers/*/*.yaml`; `revision:` in the generators), re-apply `bootstrap/root.yaml`, and revert the commit before merging.
