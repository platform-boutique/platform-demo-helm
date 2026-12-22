{{- define "sk.ns" -}}{{ printf "%s-kafka" .Values.environment }}{{- end }}

{{- define "sk.labels" -}}
app.kubernetes.io/name: strimzi-kafka
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: platform-demo
app.kubernetes.io/managed-by: {{ .Release.Service }}
platform.demo/env: {{ .Values.environment }}
{{- end }}

{{/* Namespace of a client service: its own value or <env>-<service> (I-11). Argument: dict "root" . "client" <entry> */}}
{{- define "sk.clientNs" -}}
{{- default (printf "%s-%s" .root.Values.environment .client.service) .client.namespace -}}
{{- end }}

{{/* Pod template fields that place a pod on the environment's pool. Strimzi has no nodeSelector, so the selector is a node affinity. */}}
{{- define "sk.placement" -}}
{{- $p := .Values.placement -}}
affinity:
  nodeAffinity:
    requiredDuringSchedulingIgnoredDuringExecution:
      nodeSelectorTerms:
        - matchExpressions:
            - { key: {{ $p.poolLabel }}, operator: In, values: [{{ $p.pool | quote }}] }
tolerations:
  - { key: {{ $p.taintKey }}, operator: Equal, value: {{ $p.pool | quote }}, effect: NoSchedule }
priorityClassName: {{ $p.priorityClass }}
{{- end }}
