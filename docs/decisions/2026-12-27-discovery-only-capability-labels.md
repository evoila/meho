# Capability labels help to find an operation and never allow one

**Status:** Proposed. It is accepted when its pull request is merged.
**Date:** 2026-12-27
**Fits into:** [the policy model](2026-11-29-policy-model.md). It changes nothing in that record.

## In short

- An operation can carry capability labels, for example `infra.vm.list` or `network.firewall.rule.read`. Operations of different vendors that do the same job carry the same label.
- Labels are for finding and showing operations only.
- **A label never grants anything.** No decision, no standing grant, no run approval, no approval rule and no role check reads a label.

## Why labels never authorize

- **The connector author writes the label.** If a grant or a policy rule matched labels, a newly installed connector could give itself rights: it would declare a label that somebody allowed before. Nobody would have looked at the new operation.
- **There is one source for the risk.** The policy model decides from the risk level and the caller. The level comes from declared facts that MEHO checks. A label is a free word that nobody checks for truth.
- **A person must see what they allow.** A grant names one operation of one connector. A grant for a label would grow each time a connector is installed or updated.

## What we built

- `endpoint_descriptor.capability_labels` is a column of its own. We did not use `tags`: MEHO reads `tags` to decide how it treats secrets.
- A label has two to six lowercase words joined by dots, and at most 64 characters. An operation has at most 8 labels. A wrong label stops the registration. The error does not repeat the refused text.
- `search_operations` puts the operations with a label of the query first. The tenant, "is on" and "is installed" rules stay the same. A search still covers one connector: to compare vendors, ask each connector with the same label.
- `meho policy explain` and the connector review show the labels, with the note that they grant no access.

## What holds it in place

`backend/tests/cross/test_capability_labels_authorize_nothing.py`:

- fails when a module outside a short list of search and display modules names the labels;
- compares the answer of the policy gate with and without labels, for each risk level and kind of caller;
- shows that an operation with the same label as a granted one still waits.

## What it costs

- An author can put a wrong label on an operation. A search then shows the wrong operation first. The call still gets the normal decision.
- Imported operations have no labels for now.

## Other options we did not choose

- **Grants or policy rules that match labels.** See "Why labels never authorize".
- **A fixed list of allowed labels.** It would be one shared list that every connector edits. We can add one later when the words drift apart.

## When to look at this again

If somebody asks for rules that match labels, that needs a new decision record and the owner's word. A person would then have to confirm each label first.
