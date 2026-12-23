# Repository layout

```
platform-common/          library chart (templates only): Deployment, StatefulSet, Service, HPA, PDB, NetworkPolicy and
                          CiliumNetworkPolicy (networkPolicy.type), probes, security context helpers
<service>/                10 Deployments + product-catalog-db / cart-redis StatefulSets (and, not enabled yet, 4 more services + 4 databases + kafka); thin charts over platform-common
platform-gateway/         the two Istio gateways (prod, other: NodePort Services, TargetGroupBindings for the ALB, plain HTTP on 80) and the HTTPRoutes: shop (prod) + dev.shop + stage.shop, argocd, backstage, dex
karpenter-nodes/          Karpenter NodePools and EC2NodeClasses of the prod and platform pools (the controller: gitops/layers/platform/)
strimzi-kafka/            Kafka of one environment (Strimzi: KRaft, SCRAM over TLS, ACLs): Kafka, KafkaTopic, KafkaUser per service, secrets for the services; one add-on per environment (dev-kafka, stage-kafka, prod-kafka)
db-bootstrap/             Job that creates the database and database user of every service in an environment's RDS; add-on <env>-db-bootstrap (today dev-db-bootstrap)
cluster-bootstrap/        namespaces with their labels (Pod Security, Kyverno profile, tenant)
istiod/                   vendored upstream istio/istiod 1.32.2 plus a hostNetwork switch (the other Istio charts come from the Istio repository, gitops/layers/mesh/)
environment-rules/        what one environment's service charts cannot change: waypoint, who may call whom, timeouts and retries, network walls; add-on <env>-rules
mesh-policies/            rules for the whole mesh (namespace istio-system): strict mutual TLS, and nothing passes a waypoint unless a policy allows it
platform-network-policies/ default-deny and allow rules (CiliumNetworkPolicy) for argocd, sso, backstage, gateway-system, strimzi-system and the prod gateway; who may reach the observability backends, their collectors and Grafana; kubelet probes of meshed pods
external-secrets-config/  ClusterSecretStores and ExternalSecrets (AWS SSM Parameter Store / Secrets Manager -> Kubernetes Secrets)
dex/, backstage/          SSO provider (Dex) and the developer portal (Backstage on RDS); deployed as add-ons from clusters/main/addons.yaml
observability/            one observability stack (Mimir, Loki, Tempo, Pyroscope, one copy each, data in S3); add-ons stage-observability and prod-observability
node-collector/           Grafana Alloy on every node
grafana/                  the one Grafana (dashboards: platform-demo-observability)
platform-demo/            umbrella chart: `helm install` of the whole app without Argo CD (values-dev/prod.yaml)
envs/common.yaml          only what is identical in every environment (network policy type, AWS API names)
envs/{dev,stage,prod}/    the shop per environment: workloads.yaml (app list + namespace), common.yaml (sizing), values/<app>.yaml (image tag + digest, differences)
clusters/main/            the platform of the cluster: addons.yaml, values/{cluster-bootstrap (the namespace list),policies,external-secrets-config,istiod,platform-gateway,dex,backstage}.yaml
gitops/                   app-of-apps: bootstrap/root.yaml (Terraform mirrors it), apps/ (AppProjects + one Application per layer), layers/{bootstrap,security,mesh,platform,workloads}/ (sync-wave ordered Applications and ApplicationSets), argocd/values.yaml, kyverno/values.yaml
policies/                 Kyverno policies (CEL policy types) + tests; README explains each policy, rollout, exceptions, break-glass
.github/                  ci.yaml (PR gate, two lanes), scripts/ (classify-change.py, render-envs.py, policy-check.sh, inject-namespaces.py), CODEOWNERS, dependabot.yml
```

Every service chart is ~6 tiny template files that call into `platform-common` plus a fully commented `values.yaml`, so behaviour is identical everywhere and a fix in the library reaches all charts.
