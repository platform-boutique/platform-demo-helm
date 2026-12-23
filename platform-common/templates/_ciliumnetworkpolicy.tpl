{{/*
The static walls of an environment (INFRA-PLAN 5.4.1), rendered as one CiliumNetworkPolicy per service. Cilium keeps the
environments apart and limits the ways out; who may call whom inside an environment is Istio's job (AuthorizationPolicy).

Every service:
  in    pods of the environment's namespaces (label platform.demo/tenant) on the mesh port 15008
  out   the same, and DNS. Mesh traffic is a tunnel on 15008, so no application port appears for it.
Kubelet probes of meshed pods are admitted by the cluster-wide policy of chart platform-network-policies.

The shop's environments do not use this: envs/common.yaml switches it off, and chart environment-rules renders their walls, so that a
service chart cannot change them. It stays for a chart installed on its own.

Ways in or out a service switches on in its values (networkPolicy.walls, all default false):
  gateway    the environment's ingress gateway may reach it
  database   the environment's PostgreSQL (RDS), 5432
  cache      the environment's Valkey (ElastiCache Serverless), 6379 and 6380
  kafka      the environment's brokers (also 9093, in case Kafka has to leave the mesh, INFRA-PLAN I-24)
  aws        the AWS APIs of global.walls.awsHosts (VPC endpoints), 443
Also: egress.monitoring (global.monitoring.namespace on egress.monitoringPorts), ingress.extra / egress.extra (raw rules).
ingress.from and egress.to are not used here: they belong to the plain NetworkPolicy variant.

Facts of the environment (envs/common.yaml, envs/<env>/common.yaml):
  global.environment          dev | stage | prod (required)
  global.walls.databaseHost   DNS name pattern of the environment's database
  global.walls.cacheHost      DNS name pattern of the environment's cache
  global.walls.gateway        {namespace, name} of the environment's gateway
  global.walls.awsHosts       DNS names of the AWS APIs
  global.walls.kafkaCluster   name of the Kafka resource in <env>-kafka
Each one is required only by a service that switches the matching way on.
*/}}
{{- define "platform-common.ciliumnetworkpolicy" -}}
{{- if .Values.networkPolicy.enabled }}
{{- $np := .Values.networkPolicy }}
{{- $global := .Values.global | default dict }}
{{- $env := required "global.environment is required with networkPolicy.type cilium (envs/<env>/common.yaml)" $global.environment }}
{{- $walls := $global.walls | default dict }}
{{- $open := $np.walls | default dict }}
apiVersion: cilium.io/v2
kind: CiliumNetworkPolicy
metadata:
  name: {{ include "platform-common.fullname" . }}
  labels:
    {{- include "platform-common.labels" . | nindent 4 }}
spec:
  endpointSelector:
    matchLabels:
      {{- include "platform-common.selectorLabels" . | nindent 6 }}
  ingress:
    - fromEndpoints:
        - matchLabels:
            "k8s:io.cilium.k8s.namespace.labels.platform.demo/tenant": {{ $env }}
        {{- if $open.gateway }}
        {{- $gw := required "global.walls.gateway is required (envs/<env>/common.yaml)" $walls.gateway }}
        - matchLabels:
            "k8s:io.kubernetes.pod.namespace": {{ $gw.namespace }}
            "k8s:gateway.networking.k8s.io/gateway-name": {{ $gw.name }}
        {{- end }}
      toPorts:
        - ports:
            - { port: "15008", protocol: TCP }
    {{- with $np.ingress.extra }}
    {{- toYaml . | nindent 4 }}
    {{- end }}
  {{- if $np.egress.enabled }}
  egress:
    - toEndpoints:
        - matchLabels:
            "k8s:io.cilium.k8s.namespace.labels.platform.demo/tenant": {{ $env }}
      toPorts:
        - ports:
            - { port: "15008", protocol: TCP }
    {{- if $np.egress.dns }}
    - toEndpoints:
        - matchLabels:
            "k8s:io.kubernetes.pod.namespace": kube-system
            "k8s:k8s-app": kube-dns
      toPorts:
        - ports:
            - { port: "53", protocol: ANY }
          {{- if or $open.database $open.cache $open.aws }}
          # Cilium learns the addresses behind the DNS names below from the answers to these lookups.
          rules:
            dns:
              - matchPattern: "*"
          {{- end }}
    {{- end }}
    {{- if $open.database }}
    - toFQDNs:
        - matchPattern: {{ required "global.walls.databaseHost is required (envs/<env>/common.yaml)" $walls.databaseHost | quote }}
      toPorts:
        - ports:
            - { port: "5432", protocol: TCP }
    {{- end }}
    {{- if $open.cache }}
    - toFQDNs:
        - matchPattern: {{ required "global.walls.cacheHost is required (envs/<env>/common.yaml)" $walls.cacheHost | quote }}
      toPorts:
        - ports:
            - { port: "6379", protocol: TCP }
            - { port: "6380", protocol: TCP }
    {{- end }}
    {{- if $open.kafka }}
    - toEndpoints:
        - matchLabels:
            "k8s:io.kubernetes.pod.namespace": {{ $env }}-kafka
            "k8s:strimzi.io/name": {{ required "global.walls.kafkaCluster is required (envs/common.yaml)" $walls.kafkaCluster }}-kafka
      toPorts:
        - ports:
            - { port: "15008", protocol: TCP }
            - { port: "9093", protocol: TCP }
    {{- end }}
    {{- if $open.aws }}
    # These names resolve to the VPC interface endpoints (private DNS), so the traffic stays in the VPC (INFRA-PLAN I-10).
    - toFQDNs:
        {{- range required "global.walls.awsHosts is required (envs/common.yaml)" $walls.awsHosts }}
        - matchName: {{ . }}
        {{- end }}
      toPorts:
        - ports:
            - { port: "443", protocol: TCP }
    {{- end }}
    {{- if $np.egress.monitoring }}
    - toEndpoints:
        - matchLabels:
            "k8s:io.kubernetes.pod.namespace": {{ $global.monitoring.namespace }}
      toPorts:
        - ports:
            - { port: "15008", protocol: TCP }
            {{- range $np.egress.monitoringPorts }}
            - { port: {{ . | toString | quote }}, protocol: TCP }
            {{- end }}
    {{- end }}
    {{- with $np.egress.extra }}
    {{- toYaml . | nindent 4 }}
    {{- end }}
  {{- end }}
{{- end }}
{{- end -}}
