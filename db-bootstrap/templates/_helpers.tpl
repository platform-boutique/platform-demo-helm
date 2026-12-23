{{- define "dbb.name" -}}db-bootstrap{{- end }}

{{- define "dbb.ns" -}}{{ printf "%s-db-bootstrap" .Values.environment }}{{- end }}

{{- define "dbb.labels" -}}
app.kubernetes.io/name: {{ include "dbb.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: platform-demo
app.kubernetes.io/managed-by: {{ .Release.Service }}
platform.demo/env: {{ .Values.environment }}
{{- end }}
