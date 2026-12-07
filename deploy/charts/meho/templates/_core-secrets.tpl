{{/*
Built-in core: the Secrets the `secrets` hook Job makes (#4041,
docs/codebase/core-secrets.md). Every made Secret is named
`<release>-core-<kind>`; the Job's Python module fixes each kind's keys and
format (backend/src/meho_backplane/core/secrets.py).
*/}}

{{/*
"true" when any built-in part is on, else empty.
*/}}
{{- define "meho.core.enabled" -}}
{{- if or .Values.corePostgres.enabled .Values.coreKeycloak.enabled .Values.coreVault.enabled -}}
true
{{- end -}}
{{- end }}

{{/*
Name of the hook ServiceAccount, Role and RoleBinding. The `bootstrap` Job
(#4043) runs under the same account.
*/}}
{{- define "meho.core.hookName" -}}
{{- printf "%s-core-bootstrap" .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- end }}

{{/*
Every `<release>-core-*` Secret name the hook Role may read and patch, one
per line: the Secrets this Job makes, then the ones the realm stage (#4043:
`first-login`, `console-admin`, `ci-login`) makes.
*/}}
{{- define "meho.core.secretNames" -}}
{{- range list "postgres-superuser" "postgres-meho" "postgres-meho-app" "postgres-keycloak" "keycloak-bootstrap" "keycloak-admin" "ui-auth" "check-runner" "approval-handoff" "params-hash" "web-push" "broadcast-auth" "tls" "first-login" "console-admin" "ci-login" }}
{{ printf "%s-core-%s" $.Release.Name . }}
{{- end }}
{{- end }}

{{/*
"true" when the chart makes the TLS Secret `<release>-core-tls` itself: the
Ingress has TLS on and `ingress.tls.secretName` is empty or that name.
*/}}
{{- define "meho.core.makesTls" -}}
{{- if and .Values.ingress.enabled .Values.ingress.tls.enabled (or (not .Values.ingress.tls.secretName) (eq .Values.ingress.tls.secretName (printf "%s-core-tls" .Release.Name))) -}}
true
{{- end -}}
{{- end }}

{{/*
"true" when the install publishes the CA of the made TLS Secret: a built-in
part is on and the chart makes `<release>-core-tls`. The CA ConfigMap
(core-ca-configmap.yaml), its publish Job (core-ca-publish-job.yaml) and the
Role's rule for it render only then.
*/}}
{{- define "meho.core.publishesCa" -}}
{{- if and (include "meho.core.enabled" .) (include "meho.core.makesTls" .) -}}
true
{{- end -}}
{{- end }}

{{/*
Name of the ConfigMap with the CA certificate (`ca.crt`) of the made TLS
Secret. A CA certificate is public, so a person reads it without rights on
Secrets. The chart makes the ConfigMap with no `data`; the `ca-publish` Job
fills it.
*/}}
{{- define "meho.core.caConfigMap" -}}
{{- printf "%s-core-ca" .Release.Name -}}
{{- end }}

{{/*
The Job's plan as JSON: `make` lists the core Secrets to make when missing,
`check` lists Secrets the operator named in values instead, with the keys
MEHO reads from them. A values key that is empty, or that holds the
`<release>-core-<kind>` name itself, means "make it". A TLS Secret named in
`ingress.tls.secretName` is never checked: cert-manager may create it after
the install.
*/}}
{{- define "meho.core.secretsPlan" -}}
{{- $rel := .Release.Name -}}
{{- $want := list -}}
{{- if .Values.corePostgres.enabled -}}
{{- $want = append $want (dict "kind" "postgres-superuser" "named" .Values.corePostgres.existingSecrets.superuser "valuesKey" "corePostgres.existingSecrets.superuser" "keys" (list "password")) -}}
{{- /* The database Service is `<release>-postgres` (core design §1, #4039). */ -}}
{{- $want = append $want (dict "kind" "postgres-meho" "named" .Values.postgres.credentialsSecret "valuesKey" "postgres.credentialsSecret" "keys" (list "password" "url") "host" (printf "%s-postgres" $rel)) -}}
{{- /* The login of the running backplane; the owner login above stays for the migration. */ -}}
{{- $want = append $want (dict "kind" "postgres-meho-app" "named" .Values.postgres.runtime.credentialsSecret "valuesKey" "postgres.runtime.credentialsSecret" "keys" (list "password" "url") "host" (printf "%s-postgres" $rel)) -}}
{{- $want = append $want (dict "kind" "postgres-keycloak" "named" .Values.corePostgres.existingSecrets.keycloak "valuesKey" "corePostgres.existingSecrets.keycloak" "keys" (list "password")) -}}
{{- else if .Values.coreKeycloak.enabled -}}
{{- /* Your own PostgreSQL: the role's password Secret is made unless the operator names one. */ -}}
{{- $want = append $want (dict "kind" "postgres-keycloak" "named" .Values.coreKeycloak.database.passwordSecret.name "valuesKey" "coreKeycloak.database.passwordSecret.name" "keys" (list .Values.coreKeycloak.database.passwordSecret.key)) -}}
{{- if .Values.coreKeycloak.database.create.enabled -}}
{{- $want = append $want (dict "kind" "keycloak-db-admin" "named" .Values.coreKeycloak.database.create.adminSecret.name "valuesKey" "coreKeycloak.database.create.adminSecret.name" "keys" (list "username" "password")) -}}
{{- end -}}
{{- end -}}
{{- if .Values.coreKeycloak.enabled -}}
{{- $want = append $want (dict "kind" "keycloak-bootstrap" "named" .Values.coreKeycloak.existingSecrets.bootstrap "valuesKey" "coreKeycloak.existingSecrets.bootstrap" "keys" (list "client_id" "client_secret")) -}}
{{- $want = append $want (dict "kind" "keycloak-admin" "named" .Values.keycloakAdmin.clientSecret.secretName "valuesKey" "keycloakAdmin.clientSecret.secretName" "keys" (list .Values.keycloakAdmin.clientSecret.secretKey)) -}}
{{- $want = append $want (dict "kind" "ui-auth" "named" .Values.uiConsole.secretName "valuesKey" "uiConsole.secretName" "keys" (list .Values.uiConsole.clientSecretKey .Values.uiConsole.sessionEncryptionKey)) -}}
{{- $want = append $want (dict "kind" "check-runner" "named" .Values.checkRunner.clientSecret.secretName "valuesKey" "checkRunner.clientSecret.secretName" "keys" (list .Values.checkRunner.clientSecret.secretKey)) -}}
{{- end -}}
{{- $want = append $want (dict "kind" "approval-handoff" "named" .Values.approvalHandoff.secretName "valuesKey" "approvalHandoff.secretName" "keys" (list .Values.approvalHandoff.secretKey)) -}}
{{- $want = append $want (dict "kind" "params-hash" "named" .Values.paramsHashKey.secretName "valuesKey" "paramsHashKey.secretName" "keys" (list .Values.paramsHashKey.secretKey)) -}}
{{- if .Values.webPush.enabled -}}
{{- $want = append $want (dict "kind" "web-push" "named" .Values.webPush.secretName "valuesKey" "webPush.secretName" "keys" (list .Values.webPush.secretKey)) -}}
{{- end -}}
{{- if and .Values.broadcast.enabled .Values.broadcast.auth.enabled -}}
{{- $want = append $want (dict "kind" "broadcast-auth" "named" .Values.broadcast.auth.existingSecret "valuesKey" "broadcast.auth.existingSecret" "keys" (list .Values.broadcast.auth.existingSecretPasswordKey)) -}}
{{- end -}}
{{- if include "meho.core.makesTls" . -}}
{{- $want = append $want (dict "kind" "tls" "host" .Values.ingress.host) -}}
{{- end -}}
{{- $make := list -}}
{{- $check := list -}}
{{- range $want -}}
{{- $coreName := printf "%s-core-%s" $rel .kind -}}
{{- if and .named (ne .named $coreName) -}}
{{- $check = append $check (dict "name" .named "values_key" .valuesKey "keys" .keys) -}}
{{- else -}}
{{- $entry := dict "name" $coreName "kind" .kind -}}
{{- with .host -}}
{{- $_ := set $entry "host" . -}}
{{- end -}}
{{- $make = append $make $entry -}}
{{- end -}}
{{- end -}}
{{- dict "make" $make "check" $check | toJson -}}
{{- end }}
