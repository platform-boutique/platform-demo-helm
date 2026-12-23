{{/* Grafana expands $name and ${name} in provisioning files; $$ is a plain dollar sign. */}}
{{- define "grafana.datasources" -}}
apiVersion: 1
prune: true
datasources:
{{- range $i, $t := .Values.tenants }}
{{- $tenant := $t.name }}
{{- $host := printf "%s.svc.cluster.local" $t.namespace }}
  - name: {{ $tenant }}-mimir
    uid: {{ $tenant }}-mimir
    type: prometheus
    access: proxy
    url: http://mimir.{{ $host }}:8080/prometheus
    isDefault: {{ eq $i 0 }}
    jsonData:
      httpMethod: POST
      prometheusType: Mimir
      httpHeaderName1: X-Scope-OrgID
    secureJsonData: { httpHeaderValue1: {{ $tenant }} }
  - name: {{ $tenant }}-loki
    uid: {{ $tenant }}-loki
    type: loki
    access: proxy
    url: http://loki.{{ $host }}:3100
    jsonData:
      httpHeaderName1: X-Scope-OrgID
      derivedFields:
        - name: trace
          matcherType: label
          matcherRegex: trace_id
          url: $${__value.raw}
          datasourceUid: {{ $tenant }}-tempo
    secureJsonData: { httpHeaderValue1: {{ $tenant }} }
  - name: {{ $tenant }}-tempo
    uid: {{ $tenant }}-tempo
    type: tempo
    access: proxy
    url: http://tempo.{{ $host }}:3200
    jsonData:
      httpHeaderName1: X-Scope-OrgID
      tracesToLogsV2:
        datasourceUid: {{ $tenant }}-loki
        spanStartTimeShift: -5m
        spanEndTimeShift: 5m
        customQuery: true
        query: '{service_name=~".+"} | trace_id="$${__trace.traceId}"'
      tracesToProfiles:
        datasourceUid: {{ $tenant }}-pyroscope
        profileTypeId: process_cpu:cpu:nanoseconds:cpu:nanoseconds
        tags: [{ key: service.name, value: service_name }]
    secureJsonData: { httpHeaderValue1: {{ $tenant }} }
  - name: {{ $tenant }}-pyroscope
    uid: {{ $tenant }}-pyroscope
    type: grafana-pyroscope-datasource
    access: proxy
    url: http://pyroscope.{{ $host }}:4040
    jsonData: { httpHeaderName1: X-Scope-OrgID }
    secureJsonData: { httpHeaderValue1: {{ $tenant }} }
{{- end }}
  - name: cloudwatch
    uid: cloudwatch
    type: cloudwatch
    jsonData: { authType: default, defaultRegion: {{ .Values.cloudwatchRegion }} }
{{- end }}
