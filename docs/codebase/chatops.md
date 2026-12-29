# Chat channel notices (`chatops/`)

MEHO can tell a shared chat channel that an approval waits. What the
notice may say is decided in
[the decision record](../decisions/2026-12-22-chat-channel-disclosure.md):
"An approval waits" and a link to the approvals page, nothing else.

**What is built so far.** The check of the webhook address and the sender
(`chatops/webhooks.py`), the text rule that hides the address
(`redaction/webhook_secret.py`), the saved channels with REST, CLI and a
test message (`chatops/channels.py`,
`api/v1/approval_chatops_channels.py`), the notice itself for Slack, Teams
Workflows and Mattermost (`chatops_notify/`), and the console page
(`ui/routes/approvals/notifications.py`) that lists the channels and sends the
test.

## The notice

`record_approval_step_event` calls
`chatops_notify.dispatcher.notify_approval_waits` next to the web push
call. Every caller runs it only after the transaction with the audit row
committed. It starts a background task and returns at once. It does not
need web push or Broadcast.

- **When.** Only for a new request. A decision or an expiry sends nothing.
  The level from `approval_risk_level()` must reach the channel's
  `min_risk_level`; a level MEHO cannot read counts as `destructive`.
- **What.** The fixed words and the link `<BACKPLANE_URL>/ui/approvals`, in
  the form of the product (table below). The background task has only ids
  and the risk level, not the request, so nothing of the request can reach
  the message or a log line.
- **Checked again before each send.** The channel is on and of this tenant,
  its level fits, the request still waits, and the address passes the full
  check of `send_webhook`.
- **At most once, over all copies of MEHO.** Before the send MEHO commits
  the audit row "started". Its id is made from the tenant, the channel and
  the audit id of the request, so a second copy cannot write it and sends
  nothing. If the row cannot be written, nothing is sent.
- **Limits, per copy.** 100 waiting requests, 4 sends at once, 10 seconds
  for a send. A request over the limit gets no notice, and MEHO logs
  `chatops_notice_dropped`.
- **No second try.** A send that failed, or that was cut off by a restart,
  is not repeated. The approvals page always shows every request.
- **One notice per request.** Many new requests give many notices. There is
  no summary as in web push.
- **Audit.** Two rows, `approval_chatops_channel.notify`, below the audit
  row of the request and with its agent session: `delivery: started`, then
  `delivered`, `refused`, `failed` or `not_sent` with `delivery_reason`.
- **Off without** `APPROVAL_HANDOFF_ENCRYPTION_KEY` (no address opens) or
  `BACKPLANE_URL` (no link).

| Product | File in `chatops_notify/` | Form |
|---|---|---|
| Slack | `slack.py` | Block Kit. The link is text, not a button: Slack sends a click on a button back to the app |
| Teams Workflows | `teams.py` | A `message` with one Adaptive Card 1.2, as the Teams trigger "When a Teams webhook request is received" [asks for it](https://learn.microsoft.com/en-us/connectors/teams/). The button is `Action.OpenUrl`: it opens the link and sends nothing back |
| Mattermost | `mattermost.py` | Only `text`, with a [Markdown link](https://docs.mattermost.com/developers/integrate/webhooks/incoming). No channel, user name or mention |

Teams answers before the flow has posted the card. So `delivered` means that
the service accepted the message, not that the card is in the channel.

## Saved channels

One row of `approval_chatops_channel` (migration `0216`) is one channel of
one tenant: `label` (unique in the tenant), `provider` (`slack`,
`teams_workflows` or `mattermost`), the encrypted webhook address,
`enabled`, and `min_risk_level` (empty means every level).

| REST, under `/api/v1/approvals/chatops-channels` | CLI, `meho approvals notifications` |
|---|---|
| `GET ""` (pages with `cursor`), `GET /{id}` | `list` (reads every page), `show` |
| `POST ""` | `add` |
| `PATCH /{id}` (not the provider) | `update` |
| `DELETE /{id}` | `delete` |
| `POST /{id}/test` | `test` |

- **Who.** Every route, reads too, needs a person with `tenant_admin`
  (`require_human_admin`). Others get 403. There is no MCP tool. A channel
  of another tenant is a 404.
- **Path.** `main.py` includes this router before the approvals router, so
  `chatops-channels` is never read as a `{request_id}`.
- **The address is never shown.** No answer has the address, its host or a
  part of it. The CLI takes it from `MEHO_CHAT_WEBHOOK_URL`, a hidden prompt
  or stdin, never from a flag. A label that holds an address is refused.
- **How it is stored.** Encrypted with `APPROVAL_HANDOFF_ENCRYPTION_KEY`,
  together with the tenant, channel and provider, so a value copied to
  another row does not open. Without the key an add is a 503. After a
  change of the key the addresses do not open; save each one again. A
  delete removes the row with the address.
- **Audit.** A change and its audit row commit together.

**Test.** The test takes no input. It sends one fixed text and the link to
the approvals page to the saved address, also when the channel is off. The
address check runs again. MEHO commits an audit row (`delivery: started`)
before the send, and one with the result after it (`delivered`, `refused`,
`failed` or `not_sent`, with `delivery_reason`). If the first row cannot be
written, nothing is sent.

A person may send 5 tests in 60 seconds in each tenant, over REST, the CLI
and the console together. Over that the answer is 429 with `Retry-After`,
with one `approval.rate_limited` audit row (kind `channel_test`). When MEHO
cannot count (Valkey is away), it answers 503 and sends nothing.

## Console page

`/ui/approvals/notifications`, the "Chat channels" tab of the approvals, which
only a tenant admin sees. Only a person with `tenant_admin` gets in
(`require_ui_channel_admin`). It shows the label and the provider of each
channel, 100 on a page, and the button **Send test pointer**. It calls the
REST functions for the list and the test, so the checks, the limit and the
audit rows are the same. The route is registered before
`/ui/approvals/{request_id}`. Add, change and delete stay with REST and the
CLI.

## Network

The chart's network policy blocks chat services until
`networkPolicy.extraEgress` opens them. MEHO does not use `HTTPS_PROXY` for
these sends. How to open only what is needed:
[deploying.md, "Chat channels: network and hosts"](../deploying.md#chat-channels-network-and-hosts).

## Who opens a host

A tenant admin picks the channel. The person who runs the install says
which hosts a tenant may use (`webhook_rules`), in environment variables
(Helm `extraEnv`):

| Variable | Entries, comma-separated | For |
|---|---|---|
| `APPROVAL_CHATOPS_HOSTS` | `<tenant-uuid>=<host>[:<port>]`, port 443 when none is given | Teams Workflows, Mattermost |
| `APPROVAL_CHATOPS_PRIVATE_RANGES` | `<tenant-uuid>=<range>` | A Mattermost server with a private address |

Slack has one fixed host, `hooks.slack.com`, and needs no entry. Both are
empty by default, so Teams and Mattermost channels are refused with
`host_not_approved` until the host is listed. A malformed entry stops the
start.

## Entry points

| Function | For | What it does |
|---|---|---|
| `check_webhook(provider, url, rules)` | save, edit | Checks the form, looks the name up, checks every address. Sends nothing |
| `send_webhook(provider, url, rules, payload)` | test, send | Checks the form again, then posts `payload` as JSON. The address check runs when the connection opens, and MEHO dials only the checked addresses |

Both use `parse_webhook_url` (form) and `resolve_webhook_addresses`
(address), so an address that passes the save cannot be judged by other
rules at the send. A caller must not build its own check.

`WebhookRules` holds what one tenant may send to: the approved
`(host, port)` pairs and the private ranges opened for Mattermost. The
caller loads them for its own tenant and passes them on every call. The
module keeps nothing between calls, and each send has its own connection.

## The rules

**Form** (`parse_webhook_url`). `https` only, at most 2048 characters, no
user part, no fragment, a full host name (no IP address, no cluster name).

| Product | Host | Path and query |
|---|---|---|
| Slack | `hooks.slack.com`, port 443 | `/services/T.../B.../<key>` |
| Teams Workflows | `*.environment.api.powerplatform.com`, port 443 | `/powerautomate/automations/direct[/cu/<n>]/workflows/<id>/triggers/manual/paths/invoke` with exactly `api-version`, `sp`, `sv` and `sig` |
| Mattermost | any approved host and port | `[/<path>]/hooks/<key of 26>` |

The retired Teams hosts (`*.webhook.office.com`, `outlook.office.com`,
`outlook.office365.com`, `*.logic.azure.com`) get their own refusal, also
when they are approved. Slack workflow links (`/triggers/...`) are
refused, because the steps of the workflow decide where the message goes.

**Address** (`resolve_webhook_addresses`), in this order:

1. The exact host and port are approved. If not, there is no name lookup.
2. The name resolves, and every answer is an IP address.
3. No answer is loopback, link-local, a cloud metadata address, the
   Kubernetes API address (`KUBERNETES_SERVICE_HOST`), in
   `MEHO_TARGET_SSRF_PROTECTED_RANGES`, or an IPv4 address wrapped in IPv6
   (mapped, 6to4, Teredo). A NAT64 address is judged by the IPv4 address in
   it.
4. The answers are all public or all private, never mixed.
5. Private answers need Mattermost and an opened range that holds each of
   them. An opened range must lie in `10.0.0.0/8`, `172.16.0.0/12`,
   `192.168.0.0/16` or `fc00::/7`.
6. Private answers also need `MEHO_TARGET_SSRF_PROTECTED_RANGES` (Helm
   `config.targetSsrfProtectedRanges`) to be set. It is empty by default,
   and without it MEHO cannot tell its own cluster from the customer's
   network.

**Send.** The normal certificate check (`SSL_CERT_FILE` can add a CA), no
proxy, no redirect, 15 seconds for the whole send. The answer's text is not
read.

## Why not the target address check

`targets/ssrf_guard.py::screen_and_resolve` lets a name that does not
resolve pass, and `pinned_transport.py` then dials the name itself, so the
address is never checked. That is right for a target in a split DNS and
wrong here. This module uses the same transport
(`build_port_pinned_async_transport`), but its resolver always returns
checked addresses or raises. It also ignores `MEHO_TARGET_SSRF_ALLOWLIST`:
an entry there opens a target, not a chat channel.

## Errors

- `WebhookRefusedError` (`reason`): the address is not used. The reasons
  are `provider`, `shape`, `retired_teams_address`, `host_not_approved`,
  `unresolved`, `protected_address`, `mixed_addresses`, `private_address`,
  `cluster_ranges_unknown`, `private_range_invalid` and `redirect`.
- `WebhookSendError` (`status_code`): the service was not reached, its
  certificate was not trusted, or it did not answer with 2xx.

No text holds the webhook address, the resolved address or the text of the
service. An `httpx` error holds the request with the address, so it is
never chained to MEHO's error.

Tests: `tests/test_chatops_webhooks.py` (real TLS handshakes with a local
server), `tests/test_redaction_webhook_secret.py`,
`tests/test_api_v1_approval_chatops_channels.py` (the routes),
`tests/test_chatops_notify.py` and
`tests/test_chatops_notify_teams_mattermost.py` (the notice),
`tests/test_ui_approvals_notifications.py` (the console page) and
`cli/internal/cmd/approvals/notifications_test.go`.
