{{- define "gbfs.name" -}}
{{- printf "%s-gbfs" .Release.Name | trunc 42 | trimSuffix "-" -}}
{{- end -}}

{{- define "gbfs.pgEnv" -}}
- name: PGHOST
  value: {{ .Values.database.host | quote }}
- name: PGPORT
  value: {{ .Values.database.port | quote }}
- name: PGDATABASE
  value: {{ .Values.database.name | quote }}
- name: PGUSER
  value: {{ .Values.database.user | quote }}
- name: PGPASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ .Values.existingSecret | quote }}
      key: PGPASSWORD
{{- end -}}

{{- define "gbfs.deployment" -}}
{{- $root := .root -}}
{{- $name := printf "%s-%s" (include "gbfs.name" $root) .component -}}
apiVersion: apps/v1
kind: Deployment
metadata:
  name: {{ $name }}
spec:
  replicas: {{ .replicas }}
  {{- if ne .component "api" }}
  strategy: {type: Recreate}
  {{- end }}
  selector:
    matchLabels: {app: {{ $name }}}
  template:
    metadata:
      labels: {app: {{ $name }}}
    spec:
      automountServiceAccountToken: false
      containers:
        - name: {{ .kind }}
          image: {{ .image | quote }}
          imagePullPolicy: {{ $root.Values.images.pullPolicy }}
          {{- if .command }}
          command: {{ .command | toJson }}
          {{- end }}
          env:
            {{- include "gbfs.pgEnv" $root | nindent 12 }}
            {{- if eq .kind "api" }}
            - {name: DB_ROLE, value: app_api}
            - name: AUTH_SECRET
              valueFrom:
                secretKeyRef: {name: {{ $root.Values.existingSecret | quote }}, key: AUTH_SECRET}
            {{- else if eq .kind "registry" }}
            - {name: DB_ROLE, value: app_admin}
            {{- else if eq .kind "ingest" }}
            - {name: DB_ROLE, value: app_ingest}
            {{- end }}
            {{- if hasKey . "shard" }}
            - {name: SHARD_COUNT, value: {{ $root.Values.shards | quote }}}
            - {name: SHARD_INDEX, value: {{ .shard | quote }}}
            {{- end }}
            {{- if eq .kind "ingest" }}
            - {name: INGEST_CONCURRENCY, value: {{ $root.Values.ingestConcurrency | quote }}}
            {{- end }}
          {{- if eq .kind "api" }}
          ports: [{name: http, containerPort: 8000}]
          readinessProbe:
            httpGet: {path: /readyz, port: http}
          livenessProbe:
            httpGet: {path: /livez, port: http}
          {{- end }}
{{- end -}}
