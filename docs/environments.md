# Environments: dev, stage, prod on one cluster

The shop runs three times on the one cluster, each service of each copy in its own namespace `<env>-<app>`. Everything that is not the shop (Argo CD, Kyverno, Dex, Backstage,
the Gateway, External Secrets, ...) exists once, in namespaces without a prefix, and is described under `clusters/main/`.

| | prod | stage | dev |
|---|---|---|---|
| Directory | `envs/prod/` | `envs/stage/` | `envs/dev/` |
| Namespaces (tenant) | `prod-<app>`, `prod-kafka`, `prod-waypoint` (`prod`) | `stage-...` (`stage`) | `dev-...` (`dev`) |
| Argo CD Applications | `prod-<app>` | `stage-<app>` | `dev-<app>` |
| Host | `shop.platform-demo.click` | `stage.shop.platform-demo.click` | `dev.shop.platform-demo.click` |
| Deployed | not yet (INFRA-PLAN P6) | not yet (P6) | yes |
| Database passwords (SSM) | `/platform-demo/prod/<name>-db/postgres-password` | `/platform-demo/stage/...` | `/platform-demo/dev/...` |
| Size | one replica per service, no HPA/PDB (`envs/prod/common.yaml`, written out explicitly) | one replica (`envs/stage/common.yaml`) | one replica (`envs/dev/common.yaml`) |

```
envs/common.yaml              only what is identical in every environment (network policy type, AWS API names)
envs/<env>/common.yaml        sizing of the environment (replicas, HPA, PDB, topology spread)
envs/<env>/workloads.yaml     the app list: { app, chart, namespace }   (app == chart directory name)
envs/<env>/values/<app>.yaml  what differs: image.tag + image.digest, plus app-specific settings
clusters/main/addons.yaml     the platform's own apps (Gateway, Dex, Backstage)
clusters/main/values/*.yaml   cluster-bootstrap (the namespace list), policies, external-secrets-config, platform-gateway, dex, backstage
```

Why `<env>-<app>` for every environment, prod included: an Application name has to be unique across environments, a scheme with one
exception ("prod has no prefix") is harder to read and to script, and Backstage's plugins already split `argocd/app-name` at the first dash.
Platform Applications (`kyverno`, `dex`, `policies` ...) carry no prefix because they belong to no environment.

## How an image reaches an environment

The image of an app is set in `envs/<env>/values/<app>.yaml`, nowhere else:

```yaml
image:
  tag: "1.0.0"
  digest: sha256:...   # v1.0.0
```

One file per app per environment, `<app>` = the chart directory at the repository root. Promotion is a pull request that changes `tag` and
`digest` (and the comment) of that file; each environment takes its digest from the one before it (dev -> stage -> prod, see [promote.md](promote.md)). With a digest set the pod runs `repository@digest`;
the tag only shows up as the `app.kubernetes.io/version` label. `render-envs.py` fails when a service's `tag` is missing or its digest is
not `sha256:<64 hex>`, and CI verifies the cosign signature of every digest.

`product-catalog-db` and `cart-redis` pin their (unsigned / upstream) image in the chart and have no image entry in the env files.

## Isolation

- **Network:** static walls in Cilium (INFRA-PLAN 5.4.1). Kyverno generates a default-deny `CiliumNetworkPolicy` into every service
  namespace (`platform.demo/profile: workload`), and chart `environment-rules` (add-on `<env>-rules`) adds one policy `walls` to each: in
  and out only within the namespaces of the same `platform.demo/tenant`, on the mesh port 15008, plus DNS. What a service needs beyond that
  is listed in `walls.services` (`gateway`, `database`, `cache`, `kafka`, `aws`), with what differs per environment in
  `clusters/main/values/<env>-rules.yaml`. Database, cache and AWS APIs are selected by DNS name (the AWS names resolve to VPC interface
  endpoints). Kafka's side is in chart `strimzi-kafka`. The service charts render no network policy (`envs/common.yaml`).
- **Who may call whom:** calls to a service go through the environment's waypoint (namespace `<env>-waypoint`), which admits only the
  `callers` named for that service in `environment-rules/values.yaml`; its pods accept only the waypoint (the frontend only the gateway).
  The same file sets timeouts and retries per gRPC method. A new call between services needs the caller added there.
- **Addresses:** short service names do not resolve across namespaces. With `global.namespacePerApp` (`envs/common.yaml`) the charts build
  `<service>.<env>-<service>.svc.cluster.local:<port>` (`platform-common.address`; use it for every new dependency).
- **Data services (dev):** PostgreSQL is RDS: chart `db-bootstrap` creates the databases and puts `database-credentials` (`DATABASE_URL`,
  TLS with full verification) and the CA bundle `database-ca` in each service's namespace. The cart's cache is ElastiCache Serverless
  (`cache-credentials`, chart `external-secrets-config`). Kafka is the add-on `dev-kafka` (`kafka-credentials`, `kafka-ca`). The charts'
  defaults still describe the in-cluster stores; `envs/dev/values/` overrides them. SES is off (only prod sends mail), and dev sends no
  telemetry (`OTEL_SDK_DISABLED`, `envs/dev/common.yaml`).
- **Policy:** the policed namespaces are generated from the namespace list (`cluster-bootstrap`); its `profile` is the namespace type
  (`workload`, `kafka`, `waypoint`) and decides the rule set and the quota.
- **Mesh:** every one of these namespaces is in Istio ambient, with no opt-out, and mutual TLS is strict.
- **Secrets:** each environment has its own stores and IAM role (see [Secrets](secrets.md#one-store-per-tenant)).
- **Argo CD:** AppProject and ApplicationSet per environment; a project lists only its environment's service namespaces and may create no
  cluster-wide objects, quotas or limit ranges, and no network policy, Istio or Gateway API object and no Endpoints: the `<env>-rules`
  add-ons hold those, in the project `environments`. The `platform` project may create the HTTPRoutes in `<env>-frontend` and the Kafka and database
  Secrets in the services' namespaces, `secrets` the ExternalSecrets in `dev-cart-service` and `{stage,prod}-product-catalog-service`.
- **Shared on purpose:** the node pools (dev and stage), the Gateway, the Kyverno cluster policies.
  `envs/common.yaml` is one file for all three environments (a change there reaches prod as well), which is why it holds nothing that may differ; sizing is per environment, so a production HA change touches `envs/prod/common.yaml` only.

## Add an app to the shop

1. Chart at the repository root (`<app>/`, thin over `platform-common`). Its name is the app name.
2. One line `{ app: <app>, chart: <app>, namespace: <env>-<app> }` in `envs/<env>/workloads.yaml` of each environment that runs it.
3. `envs/<env>/values/<app>.yaml` with `image.tag` and `image.digest` (signed image) for each of those environments.
   Then add the app to the `app` options of `.github/workflows/promote.yaml` (after `all`) and `rollback.yaml`, alphabetically: the dropdowns of the browser workflows. `check-dispatch-apps.py` fails the pull request with the exact line to paste.
4. `policies/values.yaml`: the name in `identity.workloads`, and a new image repository in `images.workload.repositories`. The Kyverno check in CI fails otherwise.
5. The namespaces `<env>-<app>` in `clusters/main/values/cluster-bootstrap.yaml` and in the destinations of `gitops/apps/appproject-<env>.yaml`
   (the 14 services of the shop are already there).
6. The catalog entry in the app's own repository (`argocd/app-name: <env>-<app>`, see the portal documentation).
7. `environment-rules/values.yaml`: the app in `walls.services` (what it reaches outside the mesh), an entry in `services` (port, callers,
   methods) and its name in the `callers` of what it calls. CI fails without the first two.

A platform add-on is one line in `clusters/main/addons.yaml` and, if it has a namespace of its own, one
entry in `clusters/main/values/cluster-bootstrap.yaml`.

## Add an environment (say `qa`)

1. `envs/qa/workloads.yaml` (copy of another environment, namespaces `qa-<app>`), `envs/qa/common.yaml` (sizing) and `envs/qa/values/` (copy; set the digests you want).
2. The namespaces (`qa-<app>`, `qa-kafka`, `qa-waypoint`, tenant `qa`) in `clusters/main/values/cluster-bootstrap.yaml`.
3. `policies/values.yaml`: `placement.tenants.qa` and `secretStores.qa`.
4. `external-secrets-config/values.yaml`: `qa` in `environments` and an entry in `shop.environments` with its own `passwordPath`
   (`qa/product-catalog-db/postgres-password`); create that SecureString by hand (`docs/secrets.md`).
5. `gitops/apps/appproject-qa.yaml` and `gitops/layers/workloads/applicationset-qa.yaml`; destinations in `appproject-{platform,secrets,environments}.yaml`;
   `clusters/main/values/qa-rules.yaml` and the add-on line `qa-rules` in `clusters/main/addons.yaml`.
6. `platform-gateway/values.yaml`: a route (`shop-qa`, host `qa.shop`) in `qa-frontend`.
7. The databases: `clusters/main/values/qa-db-bootstrap.yaml`, the add-on line in `clusters/main/addons.yaml`, the namespace
   `qa-db-bootstrap` (list and `appproject-platform.yaml`), `qa` in the `environment` list of `db-bootstrap/values.schema.json`, and the
   seven password SecureStrings ([db-bootstrap](../db-bootstrap/README.md)).
8. Terraform (infra repository): the environment's secret role, database and cache, the DNS name `qa.shop` and a certificate name for it (the wildcard `*.shop.platform-demo.click` covers all of them).

`.github/scripts/render-envs.py` checks steps 2 to 6 and the uniqueness of hosts, parameter paths and Application names, so the
pull request fails instead of the first sync. Steps 7 and 8 and the SecureStrings cannot be checked from this repository.

## Terraform's part (not in this repository)

Hosts `dev.shop` and `stage.shop` under the domain must point at the ALB (the `hostnames` list of stack `platform`: `"dev.shop"`, `"stage.shop"`),
and the ACM certificate needs a name that covers them: `*.platform-demo.click` does not (a wildcard stops at one label), so add
`*.shop.platform-demo.click` (or the two names) to `subject_alternative_names` of `modules/certificate`. The ALB's HTTPS listener forwards every
host to the Gateway, which routes by host name, so no listener rule is needed.
