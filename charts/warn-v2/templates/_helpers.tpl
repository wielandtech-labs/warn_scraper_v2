{{/* Common name helpers */}}
{{- define "warn-v2.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "warn-v2.fullname" -}}
{{- printf "%s-%s" .Release.Name (include "warn-v2.name" .) | trunc 63 | trimSuffix "-" -}}
{{- end -}}

{{- define "warn-v2.labels" -}}
app.kubernetes.io/name: {{ include "warn-v2.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end -}}

{{- define "warn-v2.image" -}}
{{- printf "%s:%s" .Values.image.repository (default .Chart.AppVersion .Values.image.tag) -}}
{{- end -}}

{{/* The enricher may run a derived PRIVATE image (the enrichment provider).
     Falls back to the public app image when no provider image is configured. */}}
{{- define "warn-v2.enricherImage" -}}
{{- if .Values.enricher.providerImage -}}
{{- .Values.enricher.providerImage -}}
{{- else -}}
{{- include "warn-v2.image" . -}}
{{- end -}}
{{- end -}}

{{- define "warn-v2.envSecrets" -}}
- name: DATABASE_URL
  valueFrom:
    secretKeyRef:
      name: {{ .Values.database.secretName }}
      key: {{ .Values.database.secretKey }}
- name: ANTHROPIC_API_KEY
  valueFrom:
    secretKeyRef:
      name: {{ .Values.anthropic.secretName }}
      key: {{ .Values.anthropic.secretKey }}
- name: SNAPSHOT_DIR
  value: /var/snapshots
{{- with .Values.tracing.endpoint }}
- name: OTEL_EXPORTER_OTLP_ENDPOINT
  value: {{ . | quote }}
{{- end }}
- name: SITE_BASE_URL
  value: {{ printf "https://%s" .Values.api.ingress.host | quote }}
{{- /* Omitted entirely when the list is empty, so adding this key to the chart
       leaves the rendered pod spec unchanged and triggers no rollout. */}}
{{- with .Values.api.ingress.redirectHosts }}
- name: REDIRECT_HOSTS
  value: {{ join "," . | quote }}
{{- end }}
{{- if .Values.smtp.enabled }}
# Host, username, and password all come from the warn-v2-smtp SealedSecret, to
# match the (working) w_tech website setup whose SMTP auth user/host differ from
# the no-reply@ From address. SMTP_FROM is intentionally unset so the app
# defaults From to SMTP_USERNAME (mirrors Django's DEFAULT_FROM_EMAIL=EMAIL_HOST_USER).
- name: SMTP_HOST
  valueFrom:
    secretKeyRef:
      name: {{ .Values.smtp.secretName }}
      key: {{ .Values.smtp.hostKey }}
- name: SMTP_PORT
  value: {{ .Values.smtp.port | quote }}
- name: SMTP_USERNAME
  valueFrom:
    secretKeyRef:
      name: {{ .Values.smtp.secretName }}
      key: {{ .Values.smtp.usernameKey }}
- name: SMTP_PASSWORD
  valueFrom:
    secretKeyRef:
      name: {{ .Values.smtp.secretName }}
      key: {{ .Values.smtp.passwordKey }}
{{- end }}
{{- if .Values.signup.enabled }}
- name: SIGNUP_ENABLED
  value: "1"
{{- end }}
{{- if .Values.repeatRisk.public }}
- name: REPEAT_RISK_PUBLIC
  value: "1"
{{- end }}
{{- if .Values.stripe.enabled }}
- name: STRIPE_SECRET_KEY
  valueFrom:
    secretKeyRef:
      name: {{ .Values.stripe.secretName }}
      key: {{ .Values.stripe.secretKeyKey }}
- name: STRIPE_WEBHOOK_SECRET
  valueFrom:
    secretKeyRef:
      name: {{ .Values.stripe.secretName }}
      key: {{ .Values.stripe.webhookSecretKey }}
- name: STRIPE_PRICE_ID
  valueFrom:
    secretKeyRef:
      name: {{ .Values.stripe.secretName }}
      key: {{ .Values.stripe.priceIdKey }}
{{- end }}
{{- end -}}

{{/* Pod security context */}}
{{- define "warn-v2.podSecurityContext" -}}
automountServiceAccountToken: false
{{- with .Values.podSecurityContext }}
securityContext:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end -}}

{{/* Container security context */}}
{{- define "warn-v2.containerSecurityContext" -}}
{{- with .Values.securityContext }}
securityContext:
  {{- toYaml . | nindent 2 }}
{{- end }}
{{- end -}}
