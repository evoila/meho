## Note
At start, MEHO checks the risk level of every operation against the level its declared facts give. No level and no approval mark changes. Connector kit 1.15 adds the optional keyword `level_reason` to `register_typed_operation` and `register_composite_operation`: one line that says why a level is above what the facts give. A connector package operation that leaves out one of its six facts, or whose level is below what its facts give, keeps its level and its approval mark, and MEHO writes one warning `operation_facts_warning` that names the missing facts or the gap.

## Action
None for MEHO itself. If the server log shows `operation_facts_warning` for a connector package, update that package to a release that declares all six facts. Its level does not change.
