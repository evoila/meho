## Note
`SEARCH_CLEAR_LEAD`, `SEARCH_PLAIN_SENTENCES`, and `SEARCH_TYPED_FIRST` are retired and always on. `search_operations` and `list_operation_groups` now always prefer typed and multi-step operations by default (use `include_raw: true` for raw vendor API operations), count single-word top hits and single-operation groups as matched for plain sentences, and mark `ambiguous` when a lower-ranked hit is closer in meaning than the top hit.

## Action
Remove `SEARCH_CLEAR_LEAD`, `SEARCH_PLAIN_SENTENCES`, and `SEARCH_TYPED_FIRST` from your backplane environment or Helm values.
