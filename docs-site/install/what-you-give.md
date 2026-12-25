# What you give at install

This page lists what a person gives when they install MEHO, what the
install fills by itself, and what each add-on needs.

An install variable is a setting that MEHO reads once, when it starts.
Most installs set none of them by hand: the built-in parts fill them.
Each variable below has one line: what it is, who fills it, and what
happens without it. A test checks that MEHO still reads every variable
on this page.

## What each install form asks you

| Install form | What you give | What the install fills |
|---|---|---|
| [Linux server](form-2-linux-server.md) | The DNS name of the machine, the network that may use SSH, and the networks of the systems MEHO manages. They are [options of the install script](form-2-linux-server.md#the-options), not variables. | Everything in the next two tables, except the AI key. |
| [Your Kubernetes](form-3-your-kubernetes.md), with the built-in parts | `image.tag`, `ingress.host`, `coreKeycloak.hostname` and `coreKeycloak.firstTenantId`. For the web console also `uiConsole.enabled: true`: the chart leaves it off. | Everything in the next two tables, except the AI key. |
| Your Kubernetes, with [your own parts](index.md#part-b-bring-your-own-parts-expert-path) | The chart values that the next two tables name for the parts you bring. | Only what belongs to a built-in part that you keep. |

Names such as `ingress.host` are chart values: you write them in your
Helm values file, and the chart sets the variable. A password or a key
never goes into that file. You put it in a Kubernetes Secret and give
the name of the Secret.

"The install" in the tables means the Linux server install, and the chart
with the built-in parts.

## Without these, MEHO does not start

| Variable | What it is | Who fills it |
|---|---|---|
| `DATABASE_URL` | The address and the login of the PostgreSQL database. | The install. With your own PostgreSQL: you, in the Secret that `postgres.credentialsSecret` names, under the key `url`. |
| `KEYCLOAK_ISSUER_URL` | The address of the login server's realm. | The install. With your own Keycloak: you, with `keycloak.issuer`. |
| `KEYCLOAK_AUDIENCE` | The name that a login token must be made for. | The chart: `meho-backplane`. With your own Keycloak you can change it with `keycloak.audience`. |
| `BACKPLANE_URL` | The public address of MEHO. | The chart, from `ingress.host`. Without an ingress: you, with `config.backplaneUrl`. |

## Without these, a part of MEHO is off

MEHO starts without them.

| Variable | What it is | Who fills it | Without it |
|---|---|---|---|
| `VAULT_ADDR` | The address of the password safe. | The install. With your own Vault: you, with `vault.address` and the same address in `config.vaultAddr`. | MEHO cannot read the logins of your systems from a password safe. With [Google Secret Manager](#google-secret-manager) you do not need it. |
| `KEYCLOAK_CLI_CLIENT_ID` | The login client of the `meho` command. | The install. With your own Keycloak: you, with `config.keycloakCliClientId`. | `meho login` does not work. |
| `UI_KEYCLOAK_CLIENT_ID` | The login client of the web console. | The install. With your own Keycloak: you, with `config.uiKeycloakClientId`. | Nobody can log in to the web console. |
| `UI_KEYCLOAK_CLIENT_SECRET` | The secret of that client. | The install. With your own Keycloak: you, in the Secret that `uiConsole.secretName` names. | The same. |
| `UI_SESSION_ENCRYPTION_KEY` | The key that protects the sessions of the web console. | The install. With your own Keycloak: you, in the same Secret. | The same. |
| `KEYCLOAK_ADMIN_URL` | The admin address of the login server's realm. | The install. With your own Keycloak: you, with `keycloakAdmin.enabled: true` and `keycloakAdmin.url`. | MEHO cannot make logins for agents and remote runners. |
| `KEYCLOAK_ADMIN_CLIENT_ID` | The client that MEHO uses for that. | The install. With your own Keycloak: you, with `keycloakAdmin.clientId`. | The same. |
| `KEYCLOAK_ADMIN_CLIENT_SECRET` | The secret of that client. | The install. With your own Keycloak: you, in the Secret that `keycloakAdmin.clientSecret.secretName` names. | The same. |
| `APPROVAL_HANDOFF_ENCRYPTION_KEY` | The key that protects a secret value while its write waits for approval. | The install. With no built-in part: you, see [the approval hand-off key](index.md#the-approval-hand-off-key). | MEHO refuses every write of a secret that must wait for approval. |
| `ANTHROPIC_API_KEY` | The key of the AI server. | You, on every install form. See [the AI key](#the-ai-key). | MEHO's own agents fail at the start of a run, MEHO cannot sort the operations of an imported API description into groups, and the docs add-on finds pages but writes no answers. |

## The AI key

Only three parts need this key: MEHO's own agents, the import of an API
description, and the written answers of the docs add-on. An AI client
that you connect to MEHO, for example Claude Code, brings its own model
and does not need it.

- **Your Kubernetes:** put the key in a Secret, under `api_key`. Set
  `agent.enabled: true` and `agent.secretName`. Open the way to the AI
  server in `networkPolicy.extraEgress`. Then run `helm upgrade`. See
  [Give hosted agents a model](form-3-your-kubernetes.md#give-hosted-agents-a-model-optional).
- **Linux server:** there is no way to add the key today. The install
  script and `sudo meho-host` have no option for it. Do not write it into
  the files in `/etc/meho` by hand: an update writes them again, and your
  change is lost. If you need the key, use the form "Your Kubernetes", or
  ask evoila.

## What each add-on needs

Every add-on is off until you set it up. You need nothing here for a
normal install.

Where the table names no chart value, set the variable in the list
`extraEnv` of your values file. A password comes from a Secret there too:

```yaml
extraEnv:
  - name: MAIL_SMTP_HOST
    value: smtp.example.com
  - name: MAIL_SMTP_PASSWORD
    valueFrom:
      secretKeyRef:
        name: meho-mail
        key: password
```

The Linux server install has no option for these add-ons today. Ask evoila
when you need one there.

You fill every variable in the lists below, unless its line says
something else.

### Mail

MEHO sends mail, for example when a check turns red.

| Variable | What it is | Without it |
|---|---|---|
| `MAIL_SMTP_HOST` | The name of your mail server. | MEHO sends no mail. |
| `MAIL_FROM` | The sender address. | MEHO sends no mail. |
| `MAIL_RECIPIENT_ALLOWLIST` | The addresses and domains that may get mail, with commas between them. | MEHO sends no mail. |
| `MAIL_SMTP_USERNAME` | The login of the mail server. | MEHO sends without a login. |
| `MAIL_SMTP_PASSWORD` | The password of that login. | A mail server that asks for a login refuses the mail. |
| `MAIL_SMTP_PORT` | The port of the mail server. | MEHO uses 587. |

### Docs add-on

MEHO searches your vendor documents through a docs service.

| Variable | What it is | Without it |
|---|---|---|
| `CORPUS_URL` | The address of the docs service. | Only document collections that name their own address work. |
| `CORPUS_ALLOWED_HOSTS` | More hosts that a collection may name, with commas between them. | A collection may use only the host of `CORPUS_URL`. |
| `CORPUS_SERVICE_TOKEN` | The token that MEHO sends to the docs service. | A docs service that asks for a token refuses the search. |

A docs service on a private address must also be in
`config.targetSsrfAllowlist`.

### Session upload store

People upload the sessions of their AI clients. See
[Agent sessions](../guides/agent-sessions.md).

| Variable | What it is | Without it |
|---|---|---|
| `SESSION_STORE_ENDPOINT` | The address of an S3 object storage. Set `config.sessionStore.endpoint`. | Uploads are off. |
| `SESSION_STORE_BUCKET` | The bucket for the files. Set `config.sessionStore.bucket`. | Uploads are off. |
| `SESSION_STORE_CREDENTIALS_VAULT_PATH` | The place of the storage login in the password safe. Set `config.sessionStore.credentialsVaultPath`. | Uploads are off. |
| `SESSION_STORE_RETENTION_DAYS_DEFAULT` | How many days MEHO keeps a session. Set `config.sessionStore.retentionDaysDefault`. | 90 days. |

### Google Secret Manager

MEHO reads the logins of your systems from Google Cloud and not from a
password safe. This needs `coreVault.enabled: false`. See
[Credential backends](credential-backends.md).

| Variable | What it is | Without it |
|---|---|---|
| `CREDENTIAL_BACKEND` | Where MEHO reads logins. Set `config.credentialBackend: gsm`. | MEHO uses the password safe. |
| `GSM_PROJECT` | The Google Cloud project with the secrets. Set `gsm.enabled: true` and `gsm.project`. | The chart does not install. |
| `GSM_PARAM_ALLOWED_PROJECTS` | The projects that MEHO may read from. Set `gsm.allowedProjects`. | The chart allows only the project above. |
| `GSM_IMPERSONATE_SA` | A Google service account that MEHO acts as. Set `config.gsmImpersonateSa`. | MEHO uses the identity of its pod. |
| `GSM_WIF_AUDIENCE` | Lets MEHO read with the login of the person who asks. Set `gsm.workloadIdentityFederation.audience`. | MEHO reads with its own identity. |
| `GSM_WIF_SERVICE_ACCOUNT` | The service account for these reads. Set `gsm.workloadIdentityFederation.serviceAccount`. | Google checks the rights of the person's login itself. |

### Another AI server

MEHO's own agents can use another AI server than Anthropic. The answers of
the docs add-on can use `openai` or Anthropic. The import of an API
description always needs `ANTHROPIC_API_KEY`.

| Variable | What it is | Without it |
|---|---|---|
| `AGENT_MODEL_BACKEND` | Which AI server: `anthropic`, `openai`, `bedrock` or `vcf-paif`. Set `agent.modelBackend`. | MEHO uses Anthropic. |
| `OPENAI_BASE_URL` | For `openai`: the address of the server, for example vLLM. Set `agent.openai.enabled: true` and `agent.openai.baseUrl`. | The agents call OpenAI itself. The docs add-on writes no answers. |
| `OPENAI_API_KEY` | For `openai`: the key, in the Secret that `agent.openai.secretName` names. | Every agent run fails at the start. |
| `OPENAI_DEFAULT_MODEL` | For `openai`: the name of the model. Set `agent.openai.defaultModel`. | MEHO uses its own default model name. |
| `BEDROCK_REGION` | For `bedrock`: the AWS region. | MEHO uses the AWS settings of its pod. |
| `BEDROCK_DEFAULT_MODEL` | For `bedrock`: the id of the model. | MEHO uses its own default model id. |
| `VCF_PAIF_BASE_URL` | For `vcf-paif`: the address of the VMware Private AI server. | Every agent run fails at the start. |
| `VCF_PAIF_MODEL` | For `vcf-paif`: the name of the model. | MEHO uses its own default model name. |
| `VCF_PAIF_OIDC_TOKEN_URL` | For `vcf-paif`: where MEHO gets its login token. | Every agent run fails at the start. |
| `VCF_PAIF_OIDC_CLIENT_ID` | For `vcf-paif`: the login client. | Every agent run fails at the start. |
| `VCF_PAIF_OIDC_CLIENT_SECRET` | For `vcf-paif`: the secret of that client. | Every agent run fails at the start. |

### Remote runner

A runner is a second MEHO process in a network that MEHO cannot reach.
You set these variables on the runner, not on MEHO. See
[Satellite gateway](../guides/satellite-gateway.md).

| Variable | What it is | Without it |
|---|---|---|
| `MEHO_RUNNER_CENTRAL_URL` | The address of your MEHO. | The runner does not start. |
| `MEHO_RUNNER_ID` | The name of the runner. | The runner does not start. |
| `MEHO_RUNNER_ENROLLMENT_CODE` | The one-time code for the first start. | The first start fails, unless you give a token. |
| `MEHO_RUNNER_TOKEN` | A fixed token in place of the code. | The runner uses the code, or the login it saved. |
| `SATELLITE_WRITE_VERIFY_KEY` | The public key that checks the signature of a command. Leave it out: [changes through a runner](../guides/satellite-gateway.md#changes-through-a-satellite-not-built-yet) are not built yet. | The runner takes no commands. |
| `SATELLITE_WRITE_ALLOWLIST` | The changes this runner may run. Leave it out, like the key. | The runner refuses every change. |

### Checks that need a login

Checks run in the background, with no person logged in. To read the login
of a system, they need a login of their own. See
[The check-runner principal](credential-backends.md#the-check-runner-principal).

| Variable | What it is | Without it |
|---|---|---|
| `CHECK_RUNNER_CLIENT_ID` | The login client of the checks. Set `checkRunner.enabled: true`. The install fills the client. With your own Keycloak: you, with `checkRunner.clientId`. | With a password safe, a check that needs a login shows `unknown`. |
| `CHECK_RUNNER_CLIENT_SECRET` | The secret of that client. The install fills it. With your own Keycloak: you, in the Secret that `checkRunner.clientSecret.secretName` names. | The same. |
| `VAULT_CHECK_RUNNER_ROLE` | With a password safe: a role that may read only what the checks need. | With the two variables above set, no check runs at all. |

### Browser notifications

A person can get a notification when a request waits for approval. See
[MEHO on your phone and laptop](../guides/phone-and-laptop.md).

| Variable | What it is | Without it |
|---|---|---|
| `WEB_PUSH_ENABLED` | The switch. Set `webPush.enabled: true`. | Notifications are off. |
| `WEB_PUSH_VAPID_PRIVATE_KEY` | The key that signs notifications. The install makes it. With no built-in part: you, in the Secret that `webPush.secretName` names. | The chart does not install with the switch on. |

### Result cache

A second store for large answers, so that they do not fill the store of
the activity feed.

| Variable | What it is | Without it |
|---|---|---|
| `RESULT_CACHE_REDIS_URL` | The address of the store. The chart fills it when you set `resultCache.enabled: true`. | MEHO uses the store of the activity feed. |
| `RESULT_CACHE_REDIS_PASSWORD` | The password of the store. The chart makes it. | MEHO connects without a password. |
| `RESULT_CACHE_WRITER_ENABLED` | MEHO writes new answers to the store. Set `resultCache.writerEnabled: true` after the store runs. | New answers go to the store of the activity feed. |

## Three choices for any install

You need none of them. The Linux server install has no option for them
today.

### How long MEHO keeps data

There is no single switch for this yet. Each kind of data has its own
variable, in days:

| Variable | What MEHO keeps | Default | With `0` |
|---|---|---|---|
| `RAW_PAYLOAD_RETENTION_DAYS` | The full answer of a system, before MEHO hides secret values in it. Set `auditRawPayload.retentionDays`. | `90` | For ever |
| `OPERATION_RESULT_RETENTION_DAYS` | The stored answer of a run. Set `storedAnswers.retentionDays`. | `30` | For ever |
| `TOPOLOGY_HISTORY_RETENTION_DAYS` | Old versions of the system map. Set `topology.historyRetentionDays`. | `90` | For ever |
| `BROADCAST_ANNOUNCEMENT_RETENTION_DAYS` | Announcements of agents. Set `broadcastAnnouncement.retentionDays`. | `90` | For ever |
| `CHECKS_EVIDENCE_RETENTION_DAYS` | The history of the checks. | `7` | MEHO writes no history |
| `RUNNER_CHECK_RESULTS_RETENTION_DAYS` | Check results from remote runners. | `7` | For ever |
| `FLIGHT_RECORDER_RETENTION_DAYS_DEFAULT` | Recorded calls to systems. | `7` | Not allowed |
| `REQUEST_USAGE_RETENTION_DAYS` | One short record per request, for counting. | empty: MEHO keeps none | Not allowed |

The audit log itself has no such variable. None of these variables
deletes an audit row. But when you set `REQUEST_USAGE_RETENTION_DAYS`,
MEHO writes no new audit row for routine requests: the short record takes
its place.

### Keep the words of search questions

| Variable | What it is | Without it |
|---|---|---|
| `KEEP_SEARCH_QUESTION_TEXT` | With `true`, MEHO keeps the words that people and agents search for. They can show what someone works on. | MEHO keeps only a hash (a short code that does not show the words). |

### Test mode

Only for a test install. Never turn it on where MEHO reaches real systems:
a robot login then approves every waiting request.

| Variable | What it is | Without it |
|---|---|---|
| `YOLO_MODE` | The switch. Set `config.yoloMode.enabled: true`. | Test mode is off. |
| `YOLO_MODE_ROBOT_SUB` | The login id of the robot. Set `config.yoloMode.robotSub`. | With test mode on, MEHO does not start. |

## What is not on this page

MEHO reads more variables than these. The install writes some of them by
itself, and the others have a default that fits. You do not need them to
install MEHO.
