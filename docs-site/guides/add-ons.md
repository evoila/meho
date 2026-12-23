# Add-ons

An **add-on** is a separate product that runs alongside the backplane and
shares its policy, approvals, and audit. The backplane is complete on its
own; an add-on extends what a team can hand to an agent without changing
the rules an agent works under. This page explains the mechanism — how an
add-on joins the backplane and stays governed — and names the two add-ons
that exist today. It is not a setup guide for either product.

!!! note "Maturity"

    Both mechanisms on this page are **experimental** — they sit outside
    the 1.0 stability promise and may change. See the feature-maturity
    index for the pairing contract
    ([`addon_pairing`](../reference/maturity.md#addon_pairing)) and the
    attached-collection search capability
    ([`doc_collections`](../reference/maturity.md#doc_collections)).

## What an add-on is (and is not)

A paired add-on is **not** a connector. A connector is a managed vendor
system *below* the narrow waist — the agent reaches it through
`call_operation`. An add-on is a peer control plane *beside* the
backplane, integrated through the governance planes themselves. Pairing
keeps the agent surface narrow: a paired add-on's own entity identifiers
— blueprint names, workflow names, vendor object names — are **data** in
results, never tool names, so pairing never adds a per-blueprint or
per-vendor tool. A tenant that has paired no add-on sees the working
surface a build that never carried one would; a paired, contract-healthy
add-on reveals at most a single family-level meta-tool for its family
(detailed below).

## The pairing contract

An add-on becomes a governed peer over a **versioned pairing contract**.
Four things follow from a successful pairing:

- **Identity.** The add-on gets its own scoped service principal from
  Keycloak. Everything it does is authorized as that identity, and every
  plane below attributes work back to the one pairing. See
  [Operations access](#operations-access) for what the login may do.
- **A negotiated version.** Contract versions are monotonic integers. At
  pair time both directions are pinned — the backplane refuses an add-on
  too old for it, and an add-on refuses a backplane too old for it — and
  the negotiated version is recorded. Compatibility is then re-checked
  **live**: a pairing that drifts incompatible after an upgrade or
  downgrade fails safe (its advertised surfaces deactivate until the
  versions realign) rather than half-activating silently.
- **Advertised surfaces, activated by health.** An add-on declares its
  surfaces — a meta-tool family, a CLI verb family, a console panel, an
  event kind — as data. A compatible, healthy pairing activates them, and
  they disappear cleanly on unpair. The agent's working surface is the
  conservative case: a tenant with no add-on paired sees it byte-identical
  to a build that never carried the family, and a paired, contract-healthy
  add-on reveals **exactly one** family-level meta-tool — a discovery tool
  for its family, gated on live pairing state. Advertising a family never
  adds a per-blueprint or per-vendor tool.
- **Shared governance.** The add-on's own approval outcomes and dispatch
  completions are pushed to a durable, resumable log scoped to its
  lineage, and an out-of-process orchestration's per-step dispatches
  collapse into **one** audit-replay subtree keyed to a shared work
  reference. A multi-step add-on run therefore reads as a single lineage
  in the [audit ledger](audit-forensics.md), under the same
  [approvals](approvals-and-break-glass.md) every operation obeys.

Pairing and unpairing are reversible and audited, and a paired add-on's
health shows in the `pairings` field of `GET /api/v1/health` and of
`meho_status`.

## Operations access

When you pair an add-on, you choose whether it may use operations. You can
change the choice later.

- **No operations** (the default):
  `meho addon pair <name> --contract-version <v> --min-backplane-version <v>`.
  The add-on login has the Reader role. The add-on can send its heartbeat,
  declare what it offers, read its own events and call
  `GET /api/v1/health/live`. Nothing else.
- **Operations**:
  `meho addon pair <name> --operations --contract-version <v> --min-backplane-version <v>`.
  The add-on login has the Operator role. The add-on can also search,
  preview and call operations, read stored results, read targets and
  topology, call `GET /api/v1/health`, and ask for a run approval. A read
  runs inside its read scope. Every change waits for a person unless a
  standing grant or a run approval covers it. The add-on can never approve,
  reject or make a grant.

A paired add-on reaches only a short list of routes. Every other route
answers 403, also with operations access. `meho addon show <name>` and
`meho addon list` show the choice and the sub of the add-on's login. Read
limits and standing grants are set for that sub. MEHO knows a paired add-on by the login id (sub) of its current
pairing: a login with an add-on client id (`addon:<name>`) that is not the
login of a current pairing reaches no route. This also holds for the old
login after the same name is paired anew.

### Change the choice

One command changes the choice of a paired add-on:

- Turn operations on: `meho addon set-operations <name> --on`.
- Turn operations off: `meho addon set-operations <name> --off`.

You need the Admin role to ask. The command prints the id of an approval
request, and nothing changes yet. An Admin approves the request in the web
console. The approval card names the add-on and says what it reaches after
the change.

The add-on keeps its login and its client secret. Its read limits, its
standing grants and its open requests stay as they are. When you turn
operations on, standing grants that the login already has count again, so
look at them first:
`meho service-principals grants list --principal <login-sub> --limit 100 --offset 0`
(repeat with `--offset 100`, `200`, and so on until a page returns fewer than
100 grants).

- **On:** the add-on can use operations with the next token it gets. Both a
  Reader token issued before approval and an older Operator token issued before
  an off/on change are refused on operations routes until the add-on fetches a
  new token.
- **Off:** the operations routes are closed at once, also for the token the
  add-on has now.

If Keycloak cannot be reached while turning operations on, nothing is changed
(an add-on without operations stays closed, and one that already had them keeps
them). While turning operations off, the operations routes are closed at once,
and the result of the request says how to finish the role change in Keycloak.

To go back to v0.49.0 or an older MEHO release, first confirm every paired
add-on's Keycloak login holds the `read_only` role — including any pairing MEHO
already lists as off whose previous `--off` failed in Keycloak (re-run and
approve `meho addon set-operations <name> --off` until it succeeds, or verify
the login's `tenant_role` mapper in Keycloak) — and wait for all previously
issued Operator tokens to expire before downgrading. An older release does not
know the short list: it gives an add-on login with the Operator role every
route of that role.

## The two add-ons

### Automation add-on

The backplane governs one operation at a time. The **automation add-on**
runs whole sequences of them — stand up an environment, retire one, build
a workload — as a single durable job. It runs as its own service beside
the backplane, under the scoped identity the pairing establishes, and
every mutating step it takes goes through the backplane's policy,
approval, and audit path like any other operation. It is a separate
product; this page documents only how it attaches, not how to operate it.

### MEHO Knowledge

**MEHO Knowledge** is a separate retrieval service that answers questions
over a team's own documents with a citation for every claim. The
backplane does not ingest or store any of those documents — it **attaches
to and searches** a MEHO Knowledge instance registered as a *doc
collection*. The backplane calls it with a deployment-configured service
credential (the caller's own token is never forwarded to it), and records
every query in its own audit log under the calling operator.

When the capability is granted, an agent gets four meta-tools:

| Tool | What it returns |
|---|---|
| `search_docs` | ranked passages from an attached collection, each cited |
| `ask_docs` | one composed answer with its sources |
| `read_docs` | the text around a passage, its whole page or its section |
| `list_doc_collections` | the collections the caller is entitled to search |

Two properties make this safe to expose to an agent:

- **The tenant capability gate.** A docs query without a collection is
  rejected — fail-closed — and a tenant may search only the collections
  it holds the matching `meho-docs:<collection>` capability for. No caller
  can run an unscoped query or reach a collection it is not entitled to,
  and every query lands one audit row (the raw query is hashed, never
  stored).
- **Fail-closed grounding.** The grounding contract is enforced in code,
  not just in a prompt: no claim survives without a citation that resolves
  to a retrieved passage, and an empty retrieval returns a deterministic
  *"no grounded answer"* rather than a guess.

**Where `ask_docs` answers come from.** By default the backplane composes
the answer itself: it retrieves passages from the collection and has its
own model write an answer over them. A collection can instead be
configured to take the answer from the attached service's own
grounded-answer endpoint. The backplane then makes one call to that
endpoint and returns its answer and sources in the same shape, with the
same citation check, and with the answer itself marked as untrusted text
for agents. The choice is per collection, off unless an administrator
turns it on, and reversible with one collection update. With it on, the
answer is written by the service's answer model, not the backplane's.

`meho docs ask` shows where an answer came from (the service's own answer
or the backplane's), so you can check a collection right after you switch it.

**Reading around a passage.** A passage is one part of a page. When a
collection is configured to allow it, each passage and each source of an
answer carries a short-lived read handle. `read_docs` (and `meho docs read`,
and a button on the passage in the console) uses it to return the text
before and after the passage, the whole page, or its section. Some files
allow only their link; then the link is returned and no text. In the tool,
the API and the CLI, every refusal gives the same "not found" answer, so a
caller cannot use reads to learn which collections exist. The console's
source page still answers "not found" or "not allowed" for a collection, as
it always has. Reads are limited per person; a caller that reads too much
is told how long to wait. Like `ask_docs` from the service, this is off
unless an administrator turns it on for a collection.

The [Memory and knowledge](memory-and-knowledge.md) guide covers how this
attached-document search differs from MEHO's own memory and knowledge
base, which live inside the backplane.

**Next:** back to the [Do real work](index.md) index.
