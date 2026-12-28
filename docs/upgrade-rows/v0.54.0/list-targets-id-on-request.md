## Note
**BREAKING (MCP):** the rows of `list_targets` no longer hold the target's UUID (`id`) by default, because models passed it as the `target` of a call, which takes a name. A `target_required` answer of `call_operation` and `preview_operation` now names up to 10 targets the caller can use, from its own tenant only (`extras.available_targets`). The `target` input of both tools has a flat schema and still takes the same values. The REST API and the CLI still show the id.

## Action
An MCP client that reads `id` from `list_targets` (for example for `meho_targets_update` or `targets.remove`) must send `include_id: true`.
