# Secrets

No secret value is in Git. Every secret lives in AWS and **External Secrets Operator** (ESO) turns it into a Kubernetes Secret:

```mermaid
flowchart LR
  TF["Terraform"] -->|"String parameters"| SSM[("SSM Parameter Store<br/>/platform-demo/*")]
  ME(["a person"]) -->|"aws ssm put-parameter<br/>--type SecureString"| SSM
  RDS[("RDS platform-demo-backstage")] -->|"managed master password<br/>rotated every 7 days"| SM[("Secrets Manager")]
  SSM --> ESO["External Secrets Operator<br/>(IRSA role, read only)"]
  SM --> ESO
  ESO --> K["Kubernetes Secrets<br/>backstage-secrets, dex-secrets,<br/>argocd-oidc, dockerhub-read,<br/>product-catalog-db-credentials (stage, prod),<br/>cache-credentials (dev)"]
  K --> W["Backstage, Dex, Argo CD, Kyverno"]
  R["Reloader"] -.->|"restart on change"| W
```

| Piece | File |
|---|---|
| Operator (chart `external-secrets` 2.11.0) | `gitops/layers/security/application-external-secrets.yaml` |
| Stores and ExternalSecrets | chart `external-secrets-config/`, `gitops/layers/security/application-external-secrets-config.yaml` |
| Restart on change (chart `reloader` 2.2.18) | `gitops/layers/security/application-reloader.yaml` |
| Project (sources, namespaces, cluster kinds) | `gitops/apps/appproject-secrets.yaml` |

The operator runs as the ServiceAccount `external-secrets` in the namespace `external-secrets`, both created by Terraform; the account
carries the IAM role of the platform tenant. The environments have their own ServiceAccounts, `external-secrets-<env>`, each with its own
role (also Terraform's).

## One store per tenant

A tenant is dev, stage, prod or the platform (INFRA-PLAN MT-8). Each has its own `ClusterSecretStore`s, and its role reads only its own
secrets:

| Tenant | Stores | May be used by | Reads |
|---|---|---|---|
| dev, stage, prod | `aws-parameter-store-<env>`, `aws-secrets-manager-<env>` | every namespace labelled `platform.demo/tenant=<env>` | `/platform-demo/<env>/*`; the Secrets Manager secrets of its own database and cache |
| platform | `aws-parameter-store-platform`, `aws-secrets-manager-platform` | `backstage`, `sso`, `argocd`, `kyverno` (`platformNamespaces`) | the platform's listed paths; Backstage's RDS secret |

Kyverno refuses an ExternalSecret that names another tenant's store (`pd-secret-store-<tenant>`), and a namespaced `SecretStore` with any
provider other than `kubernetes` (`pd-secret-store-provider`): such a store would sign in as the operator, with the platform's role.

An environment's database master secret has a random name and is found by name pattern **and** tag (`platform.demo/db:
platform-demo-<env>`), like Backstage's: the roles allow `ListSecrets` and `GetSecretValue`, not `BatchGetSecretValue`, which a search
by tag alone would need. The cache secret has the fixed name `platform-demo/<env>/valkey`.

Until INFRA-PLAN P6 only dev has a database and a cache: there are no `/platform-demo/{stage,prod}/{rds,valkey}/*` parameters and no such
secrets, and the stage and prod roles have no Secrets Manager statements. Their Secrets Manager stores exist but nothing reads them; add
no ExternalSecret for stage or prod data services before then.

## Every SSM parameter

All paths are in `us-east-1`. **Typed** parameters are created once by a person (type `SecureString`); **Terraform** parameters are
written by `infra/terraform` and must not be edited by hand.

| SSM path | Becomes | Consumer | Created by | How to generate |
|---|---|---|---|---|
| `/platform-demo/github-oauth/client-id` | `sso/dex-secrets` `GITHUB_CLIENT_ID` | Dex (GitHub login) | typed | GitHub: organisation settings, *OAuth Apps*, callback `https://dex.platform-demo.click/callback` |
| `/platform-demo/github-oauth/client-secret` | `sso/dex-secrets` `GITHUB_CLIENT_SECRET` | Dex | typed | same OAuth App: *Generate a new client secret* |
| `/platform-demo/sso/argocd-client-secret` | `sso/dex-secrets` `ARGOCD_CLIENT_SECRET` and `argocd/argocd-oidc` `clientSecret` | Dex and Argo CD (same value) | typed | `openssl rand -base64 32` |
| `/platform-demo/sso/backstage-client-secret` | `sso/dex-secrets` `BACKSTAGE_CLIENT_SECRET` and `backstage/backstage-secrets` `BACKSTAGE_OIDC_CLIENT_SECRET` | Dex and Backstage (same value) | typed | `openssl rand -base64 32` |
| `/platform-demo/backstage/auth-session-secret` | `backstage/backstage-secrets` `AUTH_SESSION_SECRET` | Backstage (OAuth handshake session) | typed | `openssl rand -base64 32` |
| `/platform-demo/prod/product-catalog-db/postgres-password` | `prod-product-catalog-service/product-catalog-db-credentials` `POSTGRES_PASSWORD` (`POSTGRES_DB` and `POSTGRES_USER` are plain values in the same Secret) | the **prod** shop database and product-catalog-service | typed | `openssl rand -hex 32` |
| `/platform-demo/stage/product-catalog-db/postgres-password` | `stage-product-catalog-service/product-catalog-db-credentials` `POSTGRES_PASSWORD` | the **stage** shop database and product-catalog-service | typed | `openssl rand -hex 32` (a different value than prod) |
| `/platform-demo/dev/{product-catalog-db,review-db,user-db,order-db,inventory-db,email-db,payment-db}/postgres-password` (7 SecureStrings) | `dev-<service>/database-credentials` `DATABASE_URL` and `dev-db-bootstrap/db-bootstrap` | the role of that database in dev's RDS and the service that connects with it (chart `db-bootstrap`) | typed | `openssl rand -hex 32` (a different value each) |
| `/platform-demo/dev/valkey/{host,port,username}` and the Secrets Manager secret `platform-demo/dev/valkey` | `dev-cart-service/cache-credentials` `REDIS_ADDR` | cart-service (chart `external-secrets-config`, `cache`) | Terraform | (String parameters; the password is generated) |
| `/platform-demo/{prod,stage,dev}/inventory-db/postgres-password` | `<env>-inventory-service/inventory-db-credentials` `POSTGRES_PASSWORD` (db name and user are plain values in the same Secret) | the inventory-db StatefulSet and inventory-service of each environment | typed, **before** `shopDatabases.enabled` is switched on | `openssl rand -hex 32`, a different value per environment |
| `/platform-demo/{prod,stage,dev}/order-db/postgres-password` | `<env>-order-service/order-db-credentials` `POSTGRES_PASSWORD` (db name and user are plain values in the same Secret) | the order-db StatefulSet and order-service of each environment | typed, **before** `shopDatabases.enabled` is switched on | `openssl rand -hex 32`, a different value per environment |
| `/platform-demo/{prod,stage,dev}/review-db/postgres-password` | `<env>-review-service/review-db-credentials` `POSTGRES_PASSWORD` (db name and user are plain values in the same Secret) | the review-db StatefulSet and review-service of each environment | typed, **before** `shopDatabases.enabled` is switched on | `openssl rand -hex 32`, a different value per environment |
| `/platform-demo/{prod,stage,dev}/user-db/postgres-password` | `<env>-user-service/user-db-credentials` `POSTGRES_PASSWORD` (db name and user are plain values in the same Secret) | the user-db StatefulSet and user-service of each environment | typed, **before** `shopDatabases.enabled` is switched on | `openssl rand -hex 32`, a different value per environment |
| `/platform-demo/{prod,stage,dev}/{email-db,payment-db}/postgres-password` | `<env>-db-bootstrap/db-bootstrap`, key `email-db` / `payment-db` | chart `db-bootstrap` (sets it as the database role's password) | typed | `openssl rand -hex 32`, a different value per environment |
| `/platform-demo/{prod,stage,dev}/kafka/{checkout-service,order-service,email-service}/password` (9 SecureStrings) | `<env>-kafka/<service>-kafka-password` `password` (the SCRAM password of the KafkaUser) and `<env>-<service>/kafka-credentials` `KAFKA_SASL_PASSWORD` (same value, read twice) | the Kafka of that environment (chart `strimzi-kafka`) and the service | typed | `openssl rand -hex 32` (a different value per service and environment; no commas, the services take it as it is) |
| `/platform-demo/github/token` | `backstage/backstage-secrets` `GITHUB_TOKEN` | Backstage (catalog discovery, users and teams) | typed | a GitHub token with the permissions in [The GitHub token](#the-github-token) |
| `/platform-demo/dockerhub/username` | `kyverno/dockerhub-read` (username) | Kyverno image-signature verification | typed | the Docker Hub user name |
| `/platform-demo/dockerhub/token` | `kyverno/dockerhub-read` (password) | Kyverno | typed | Docker Hub: *Account settings, Personal access tokens*, permission **Public Repo Read-only** |
| `/platform-demo/rds/backstage/host` | `backstage-secrets` `POSTGRES_HOST` | Backstage | Terraform | (String) RDS endpoint address |
| `/platform-demo/rds/backstage/port` | `backstage-secrets` `POSTGRES_PORT` | Backstage | Terraform | (String) `5432` |
| `/platform-demo/rds/backstage/username` | `backstage-secrets` `POSTGRES_USER` | Backstage | Terraform | (String) `backstage` |
| `/platform-demo/rds/backstage/database` | not read by a chart (Backstage creates one database per plugin) | documentation | Terraform | (String) `backstage` |
| Secrets Manager: the RDS-managed secret of `platform-demo-backstage` (JSON `username`, `password`) | `backstage-secrets` `POSTGRES_PASSWORD` (property `password`) | Backstage | RDS (managed, rotated every 7 days) | none; found by name (`rds!db-*`) and tag (`platform.demo/db: platform-demo-backstage`) by the ExternalSecret, so the random id never reaches Git (needs `secretsmanager:ListSecrets` for the operator role) |
| `/platform-demo/sso/grafana-client-secret` | `sso/dex-secrets` `GRAFANA_CLIENT_SECRET`, `monitoring/grafana-oidc` `clientSecret` | Dex client `grafana`, Grafana | typed, **before the Deploy**: without it Dex gets no Secret and nobody can sign in anywhere | `openssl rand -base64 32` |

Chart `db-bootstrap` reads the seven `<name>-db/postgres-password` parameters of its environment (product-catalog, review, user, order,
inventory, email, payment), plus `/platform-demo/<env>/rds/{host,port}` and the database's master secret (both Terraform's), and creates the
databases and users in the environment's RDS ([db-bootstrap](../db-bootstrap/README.md)). After changing one of those passwords, sync
`<env>-db-bootstrap` so the database gets it. Only dev has the add-on until INFRA-PLAN P6.

The four rows `<name>-db/postgres-password` (12 SecureStrings: 4 databases x prod, stage, dev) are read by `external-secrets-config/templates/shop-databases.yaml`, which is OFF (`shopDatabases.enabled: false`) until they all exist; switching it on earlier would leave 12 unhealthy ExternalSecrets.

Stage and prod, which have no RDS yet, still read their in-cluster database password through the list `shop.environments` in
`external-secrets-config/values.yaml` (every path starts with the environment name, so a leaked or rotated dev password says nothing
about prod). Both parameters
must exist before the first sync of the security layer finishes, like the others: an ExternalSecret is Healthy only once its Secret exists.
The Secret has the same name in every environment, so the charts need no per-environment setting. A new shop environment adds one
entry to that list and one more SecureString (see [Environments](environments.md)).

The Kafka cluster CA is not in Parameter Store: Strimzi creates it, and External Secrets copies its public certificate (`ca.crt` of
`<env>-kafka/shop-cluster-ca-cert`) into `<env>-<service>/kafka-ca` through a `SecretStore` of the Kubernetes provider. The ServiceAccount
that store signs in with may read that one Secret and nothing else in `<env>-kafka` (`strimzi-kafka/templates/clients.yaml`). The services
read the file at start: a renewed CA reaches them only after a restart (annotate the Deployment for Reloader).

Creating a typed parameter (the value never touches a file or the shell history; paste it when asked):

```bash
read -rsp "value: " V && echo
aws ssm put-parameter --region us-east-1 --name /platform-demo/sso/argocd-client-secret \
  --type SecureString --value "$V" && unset V
# or generate it in one go (not printed):
aws ssm put-parameter --region us-east-1 --name /platform-demo/backstage/auth-session-secret \
  --type SecureString --value "$(openssl rand -base64 32)"
```

The Argo CD and Backstage client secrets are used on both sides of the login, which is why each is **one** parameter read by two
ExternalSecrets: change it in SSM, and within an hour (`refreshInterval`) Dex, Argo CD and Backstage all see the new value
(Reloader restarts Dex and Backstage; Argo CD re-reads its Secret).

## The GitHub token

Backstage reads the organisation's repositories, members and teams with `/platform-demo/github/token`. A classic personal access token
(GitHub: *Settings, Developer settings, Personal access tokens, Tokens (classic)*) needs these scopes:

| Scope | For |
|---|---|
| `read:org` | the organisation's members and teams |
| `read:user`, `user:email` | the members' names and e-mail addresses. Without these two the import fails with `INSUFFICIENT_SCOPES`, the catalog has no users and signing in to Backstage says "User not found" |

Reading the organisation's repositories needs no scope, because they are public: do not give the token `repo`, which can write. Changing
a classic token's scopes keeps its value, so the parameter stays as it is. A fine-grained token or a GitHub App owned by the organisation
is the narrower alternative (read-only *Contents* and *Metadata* on all repositories, *Members* read on the organisation); the user import
has not been run with one.

## Order, and what happens when something is missing

1. Terraform creates the namespace and ServiceAccount `external-secrets` and the parameters it owns.
2. Argo CD syncs `external-secrets` (operator, CRDs) and `reloader` first, then `external-secrets-config` (sync-wave order of the
   app-of-apps; inside that chart the stores are wave 0 and the ExternalSecrets wave 1, and Argo CD waits for the stores to be healthy).
3. The target namespaces (`backstage`, `sso`, `kyverno`, `argocd` and the shop's namespaces) must exist; the Application retries until they do.

Backstage does not crash-loop while its Secret is missing: the Deployment reads every key with `secretKeyRef`, so the pod stays in
`CreateContainerConfigError`, which the kubelet retries by itself (back-off up to five minutes), and starts as soon as the Secret exists.
A typed parameter that does not exist yet leaves the ExternalSecret in `SecretSyncedError` (visible with
`kubectl get externalsecret -A`); the operator retries with back-off, and `kubectl annotate externalsecret <name> -n <ns> force-sync=$(date +%s) --overwrite`
retries at once after you created the parameter.

## RDS password rotation

RDS rotates the master password every seven days in Secrets Manager. `backstage-secrets` is re-read every hour (`refreshInterval: 1h`),
and the Deployment carries `secret.reloader.stakater.com/reload: backstage-secrets`, so Reloader restarts the pod when the value changes.
Worst case, Backstage has a stale password for about an hour after a rotation and reconnects after the restart (the strategy is
`Recreate`: a short outage of the portal). Dex has the same annotation for its `dex-secrets`.

## What the portal image needs

RDS forces TLS and its certificate is signed by the Amazon RDS CA, which is not in the trust store of the (distroless) Node image. The
chart sets `PGSSLMODE=require`; node-postgres turns that into a verified TLS connection (certificate and host name checked) because
the app-config sets no `ssl` option. The image therefore has to trust the RDS CA bundle. In `platform-demo-backstage` (not changed
from here), in the `Dockerfile`:

```dockerfile
# runtime-prep stage: the public AWS RDS trust bundle (pin the checksum when you add it)
RUN curl -fsSL -o /app/rds-global-bundle.pem https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem
# runtime stage
ENV NODE_EXTRA_CA_CERTS=/app/rds-global-bundle.pem
```

`NODE_EXTRA_CA_CERTS` takes one file and is added to the built-in roots, so Dex, GitHub and RDS all verify. The chart does not
override it unless `caConfigMap` is set. No app-config change is required.
