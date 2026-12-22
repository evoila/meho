## Note
`SEARCH_HIT_CALL_HINTS`, `OPERATION_CONTRACT_GUIDANCE`, and `GROUP_LISTING_OPERATIONS` are retired and always on. `search_operations` ranked hits now always include `required_params` and `target_required`, exact-op contracts always include bounded `guidance` when present, and `list_operation_groups` always includes each group's typed/multi-step `operations` and supports the `group` filter.

## Action
Remove `SEARCH_HIT_CALL_HINTS`, `OPERATION_CONTRACT_GUIDANCE`, and `GROUP_LISTING_OPERATIONS` from your backplane environment or Helm values.
