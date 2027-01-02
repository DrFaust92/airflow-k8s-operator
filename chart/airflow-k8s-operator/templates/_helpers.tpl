{{/*
Expand the name of the chart.
*/}}
{{- define "airflow-k8s-operator.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
We truncate at 63 chars because some Kubernetes name fields are limited to this (by the DNS naming spec).
If release name contains chart name it will be used as a full name.
*/}}
{{- define "airflow-k8s-operator.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Create chart name and version as used by the chart label.
*/}}
{{- define "airflow-k8s-operator.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels
*/}}
{{- define "airflow-k8s-operator.labels" -}}
helm.sh/chart: {{ include "airflow-k8s-operator.chart" . }}
{{ include "airflow-k8s-operator.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Selector labels
*/}}
{{- define "airflow-k8s-operator.selectorLabels" -}}
app.kubernetes.io/name: {{ include "airflow-k8s-operator.name" . }}
app.kubernetes.io/instance: {{ .Release.Name | quote }}
{{- end }}

{{/*
Name of the cluster-scoped objects of a namespaced release. It includes the
namespace, so releases in different namespaces can have the same name.
*/}}
{{- define "airflow-k8s-operator.crdReaderName" -}}
{{- printf "%s-%s-crd-reader" .Release.Namespace (include "airflow-k8s-operator.fullname" .) }}
{{- end }}

{{/*
Create the name of the service account to use
*/}}
{{- define "airflow-k8s-operator.serviceAccountName" -}}
{{- if not .Values.serviceAccount.name }}
{{- include "airflow-k8s-operator.fullname" . }}
{{- else }}
{{- .Values.serviceAccount.name }}
{{- end }}
{{- end }}
