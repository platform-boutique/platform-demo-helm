{{- define "er.env" -}}{{ required "environment is required (clusters/main/values/<env>-rules.yaml)" .Values.environment }}{{- end -}}

{{- define "er.labels" -}}
app.kubernetes.io/name: environment-rules
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/part-of: platform-demo
app.kubernetes.io/managed-by: {{ .Release.Service }}
platform.demo/env: {{ include "er.env" . }}
{{- end -}}
