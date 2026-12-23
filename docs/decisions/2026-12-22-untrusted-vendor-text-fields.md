# Free text from a vendor system is wrapped when an agent reads it, not when MEHO stores it

**Status:** Proposed. It is accepted when its pull request is merged.
**Date:** 2026-12-22
**Builds on:** the envelope for stored agent text and the vendor-text rule ([untrusted-text-envelope.md](../codebase/untrusted-text-envelope.md)).

## In short

- A connector declares which fields of an operation's answer hold free text that somebody else wrote, for example an event message.
- MEHO puts each of those values between two fixed markers as the last step before an agent gets the answer.
- Everything MEHO stores or computes with keeps the plain redacted value.
- MEHO does not judge the text. There is no filter, no score and no model that looks for attacks.

## Why

Anyone who can write a comment, an event or a log line in a connected system can write "ignore your rules" there. Until now an agent got that text as a bare JSON value. MEHO told the agent once, in the start text, and once per answer that such text is data. Nothing in the value itself showed where the foreign text starts and ends.

MEHO already wraps knowledge, memory and docs text this way. Operation results were left out because an agent uses their values again: an id from one answer is an input of the next call.

## Decision

1. **The connector declares the fields.** `register_untrusted_text_fields(op_id, names)` in `operations/untrusted_fields.py`, also in the connector kit from version 1.23. A name counts at every depth of the answer. The declaration lives in code, next to `register_plain_fields`. It needs no database column and no migration.
2. **MEHO wraps at the read boundary only.** The order is: redaction, reducer, store and audit, size limit, then the envelope. The reducer's limits, `result_scalars`, `result_objects`, filters, sorting, counts, paging and `path` reads all work on the plain value.
3. **Each value is wrapped alone.** The markers are `<<UNTRUSTED_VENDOR_TEXT` and `END_UNTRUSTED_VENDOR_TEXT>>`. The envelope holds no guard sentence, because a list can hold hundreds of values. `VENDOR_TEXT_RULE` explains the markers in the MCP start text and in each operation contract.
4. **A forged marker is rewritten.** Every copy of a MEHO marker inside the text becomes `[delimiter neutralised]` first, also in a dict key.
5. **The whole value is wrapped.** A field that mixes an id and prose is wrapped as one value. MEHO does not try to split it.
6. **Ids stay plain.** The connector does not declare a field that a later call needs.
7. **Size limits count the envelopes.** The answer that is measured is the answer that is sent.
8. **A number written as text stays plain.** It holds no words, and a later call can need it: a Loki log line comes as a pair of a time and a text, and the next page starts at that time. A run of more than 30 digits is wrapped.
9. **REST and the command line get the plain value.** They are not a model. This is the same rule as for `data_notice`.

## What is covered

| Answer | How |
|---|---|
| `call_operation`, small answer | each declared field |
| `call_operation`, large answer | the summary, `items`, `failed`, the sample rows, and `counts`, where the text is a dict key |
| `call_operation`, error | the vendor's part after "Upstream said:" or "Vault said:", `upstream_message`, `exception_message`, the fault text, and the vendor's validation errors. A message that MEHO wrote stays plain |
| Background run and approved request | the same as above, when the stored answer is read |
| Hosted agent run | the same as above |
| `result_query`, page and query | each declared column, also under the new name of a `MIN` or `MAX`, and the values under `no_match` |
| `result_query`, `path` | the value, also when the path ends inside a declared field; a stored vendor error is wrapped whole |

When the declared name is the list itself (`{"lines": ["…"]}`), the stored rows no longer carry that name. For an operation with a declaration, the stored record therefore keeps the name of the list in its metadata. The rows do not change.

## What we did not choose

- **Wrap before the reducer.** The markers would count against the size limits, break equality filters and sorting, and land in ids that are used again. Every stored result would hold them for good.
- **Wrap every text of every answer.** Most values are names, ids and states. An agent could no longer pass them on.
- **Find attacks with a classifier.** It misses some and blocks real text. The markers do not depend on what the text says.
- **A database column on the operation.** The declaration is part of the connector's code, like its plain fields.

## Limits

- An operation without a declaration answers as before; `data_notice` and the rule still cover it. Error text is wrapped only for an operation with a declaration.
- The key is the `op_id`. Two products with the same path of an ingested operation share a declaration.
- `result_digest` lists row names under `in_progress`. An operation that declares its `name_field` also declares `in_progress`.
- The envelope is an aid for the model. Policy, risk levels and approvals are checked by MEHO, whatever the model does.

## First use and next steps

`k8s.event.list` declared `message` first. The second slice declares the log lines, annotations, issue texts and comments of the Kubernetes, Linux, Loki and GitHub connectors, and adds a CI test that reads each declared operation on every path. The list is in [untrusted-text-envelope.md](../codebase/untrusted-text-envelope.md), "What is declared". Later slices: command output, the free text of the other connectors and of the connector packages, and the other places where an agent sees operation text (runbook steps, approval details, audit reads).
