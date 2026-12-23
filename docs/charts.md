# What each chart provides

| | |
|---|---|
| Workload | `Deployment` (or `StatefulSet` for the two stores), RollingUpdate with `maxUnavailable: 0`, `minReadySeconds`, `revisionHistoryLimit` |
| Scaling | `HorizontalPodAutoscaler` v2 (CPU 70 %, scale-down stabilisation 300 s), replicas owned by the HPA when enabled |
| Availability | `PodDisruptionBudget` (`maxUnavailable: 1`, `AlwaysAllow` for unhealthy pods), soft topology spread, `preStop` sleep, per-service termination grace |
| Probes | startup / readiness / liveness (native `grpc` probes for gRPC services, `httpGet` for the frontend, `exec` for Postgres/Redis) |
| Resources | requests + limits for every container (sized from measured usage) |
| Security | restricted Pod Security profile: non-root numeric UID/GID, read-only root FS with explicit `/tmp`, no privilege escalation, all capabilities dropped, `RuntimeDefault` seccomp, no ServiceAccount token, no service links |
| Network | default-deny with allow-lists: `NetworkPolicy` (any CNI: ingress only from the documented callers; egress only to DNS, documented dependencies and Alloy) or, with `networkPolicy.type: cilium`, static walls per environment. In the cluster the service charts render no policy (`envs/common.yaml`): walls and access rules are in chart `environment-rules`, which a service chart cannot change: in and out only within the environment on the mesh port 15008, plus DNS and what the service needs outside it (database, cache, Kafka, AWS APIs); who may call whom inside an environment is an Istio `AuthorizationPolicy` at the environment's waypoint |
| Config | `env` map (templated with `tpl`), `secretEnv` for credentials, shared `global.monitoring` endpoints, downward-API `OTEL_RESOURCE_ATTRIBUTES` |
| Telemetry | OTLP/gRPC to Alloy for traces/metrics/logs, Pyroscope push for profiles — no scrape config needed |
| Admission | In the cluster, Kyverno additionally requires: known app name bound to its own ServiceAccount, allowed registries + digest + our cosign signature, read-only root FS, requests/limits, probes, no API token (`policies/README.md`) |
| Hygiene | `app.kubernetes.io/*` labels, `values.schema.json`, `NOTES.txt`, image precedence `digest > tag > appVersion`, `global.imageRegistry` |

| Chart | Kind | Port | Called by | Calls |
|---|---|---|---|---|
| frontend | Deployment | 8080 (svc 80) | ingress | product-catalog, currency, cart, recommendation, checkout, shipping, ad |
| ad-service | Deployment | 9555 | frontend | — |
| cart-service | Deployment | 7070 | frontend, checkout | cart-redis |
| checkout-service | Deployment | 5050 | frontend | product-catalog, cart, currency, shipping, payment, email |
| currency-service | Deployment | 7000 | frontend, checkout | — |
| email-service | Deployment | 8080 | checkout | — |
| payment-service | Deployment | 50051 | checkout | — |
| product-catalog-service | Deployment | 3550 | frontend, checkout, recommendation | product-catalog-db |
| recommendation-service | Deployment | 8080 | frontend | product-catalog |
| shipping-service | Deployment | 50051 | frontend, checkout | — |
| inventory-service | Deployment | 8087 | frontend, checkout | inventory-db |
| order-service | Deployment | 8085 | frontend, checkout | order-db, kafka |
| review-service | Deployment | 8084 | frontend | review-db |
| user-service | Deployment | 8086 | frontend | user-db |
| product-catalog-db | StatefulSet | 5432 | product-catalog-service | — |
| inventory-db, order-db, review-db, user-db | StatefulSet | 5432 | their service | — |
| kafka | StatefulSet | 9092 | checkout, order, email | — |
| cart-redis | StatefulSet | 6379 | cart-service | — |

Resource names equal the chart names on purpose: they are the DNS names the services are configured with (`cart-service:7070`, …). Install everything into one namespace, or override every `*_ADDR` with an FQDN.

**Not wired in yet (state 2026-11-22):** `inventory-service`, `order-service`, `review-service`, `user-service`, their four databases (plain `postgres:17-alpine`, in-cluster like `product-catalog-db` until RDS) and a single-node `kafka` (KRaft, test grade) exist as charts only. They are in no `envs/<env>/workloads.yaml` yet, because the first signed images do not exist and `render-envs.py` needs an image digest per listed app. They are enabled in a second pull request once the images are published and the 12 database SecureStrings exist. `load-generator` is a batch tool (no port, no probes, exits after `RUN_TIME`) and has no chart on purpose: a Deployment would restart it forever and Kyverno requires probes.
