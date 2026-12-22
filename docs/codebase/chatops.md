# Chat channel notices (`chatops/`)

MEHO can tell a shared chat channel that an approval waits. What the
notice may say is decided in
[the decision record](../decisions/2026-12-22-chat-channel-disclosure.md):
"An approval waits" and a link to the approvals page, nothing else.

**What is built so far.** Only the check of the webhook address and the
sender (`chatops/webhooks.py`), and the text rule that hides the address
(`redaction/webhook_secret.py`). There is no setting, table, API, console
page or CLI command yet, and nothing in MEHO calls the sender.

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
server), `tests/test_redaction_webhook_secret.py`.
