# strimzi-kafka

Kafka of **one environment**, run by the Strimzi operator (INFRA-PLAN 5.7, KF-1 to KF-8). The chart is installed three times as an add-on
(`clusters/main/addons.yaml`: `dev-kafka`, `stage-kafka`, `prod-kafka`) into the namespace `<env>-kafka`; the values of an environment are
`clusters/main/values/<env>-kafka.yaml`, everything else is in `values.yaml`. The operator is not part of the chart: it is the Application
`strimzi-operator` (`gitops/layers/platform/application-strimzi-operator.yaml`, wave 5, namespace `strimzi-system`, platform pool).

| Resource | What |
|---|---|
| `Kafka` `shop` + `KafkaNodePool` `brokers` | KRaft, every node is broker and controller. dev, stage: 1 node. prod: 3 nodes, one per zone (rack awareness and a strict topology spread), replication factor 3, writes need 2 in sync. 5 GiB volume per node (default StorageClass). One internal TLS listener (`shop-kafka-bootstrap.<env>-kafka.svc:9093`) with SCRAM-SHA-512, ACL authorization, automatic topic creation off |
| `KafkaTopic` `orders.placed` | 6 partitions, retention 1 day, no prefix (KF-8, I-08). The only topic; no service may create topics |
| `KafkaUser` per service | `checkout-service`: Write, Describe on the topic. `order-service`, `email-service`: Read, Describe on the topic and Read on the group named like the service. No Create right |
| `ExternalSecret` `<service>-kafka-password` (in `<env>-kafka`) | the user's password from Parameter Store `/platform-demo/<env>/kafka/<service>/password` |
| `CiliumNetworkPolicy` `default-deny`, `kafka-brokers`, `kafka-entity-operator` | the walls of the namespace (below) |
| `AuthorizationPolicy` `kafka-brokers`, `kafka-entity-operator` | which port who may reach inside the mesh (below) |
| in `<env>-<service>`: `kafka-credentials`, `kafka-ca` | `KAFKA_SASL_USERNAME` and `KAFKA_SASL_PASSWORD`; and `ca.crt`, the cluster CA's public certificate copied from `<env>-kafka` (KF-4). Needs the namespaces `<env>-<service>` (INFRA-PLAN P3-06) |

Placement: the brokers and the Entity Operator carry the node affinity, the toleration and the priority class of the environment's pool
(`placement`), which are also what Kyverno sets from the namespace's tenant; CI (`render-envs.py`) fails when the two differ.

Network walls (`templates/networkpolicy.yaml`; Strimzi's own NetworkPolicies are switched off in the operator): default deny in both
directions. The brokers admit each other, the Entity Operator, the cluster operator (`strimzi-system`) and the namespaces of `clients`; they
reach each other, DNS and the Kubernetes API. The Entity Operator reaches DNS, the API and the brokers. In the mesh everything arrives on
port 15008 and Cilium does not see the port inside the tunnel, so these rules say which pods, not which port. The operator's egress and the
kubelet probe rule are in `platform-network-policies`; a client service's side is `kafka` in `walls.services` of chart `environment-rules`.

Ports (`templates/authorization.yaml`; ztunnel enforces them, it knows the real port; Kafka has no waypoint): the services of `clients` reach
only the TLS listener 9093; 9090, 9091 and 8443 are for the brokers, the Entity Operator (9091) and the cluster operator, on top of Strimzi's
mutual TLS. Nobody connects to the Entity Operator.

The service charts take it from there (INFRA-PLAN P4-01): `KAFKA_BROKERS=shop-kafka-bootstrap.<env>-kafka.svc.cluster.local:9093`,
`KAFKA_SECURITY_PROTOCOL=SASL_SSL`, `KAFKA_SASL_MECHANISM=SCRAM-SHA-512`, the two keys of `kafka-credentials` as environment, `ca.crt` of
`kafka-ca` mounted and named in `KAFKA_SSL_CA_FILE`, `KAFKA_TOPIC_PREFIX` empty, `KAFKA_CONSUMER_GROUP` equal to the ACL group.

To add a service: one entry in `clients` (`service`, `access`, optionally `group` and `namespace`), its namespaces
(`<env>-<service>`) in the namespace list (`cluster-bootstrap`, tenant = environment) and in the AppProject `platform`, and three
SecureStrings (docs/secrets.md). CI checks the two lists.

Local check: `helm template dev-kafka strimzi-kafka -n dev-kafka -f clusters/main/values/dev-kafka.yaml`. The local stack
(`local/compose.secure.yaml`) is the same setup without Kubernetes.
