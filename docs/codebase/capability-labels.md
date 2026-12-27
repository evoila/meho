# Capability labels

A capability label is a word such as `infra.vm.list` on an operation. It
helps to find operations of different vendors that do the same job. It is
for search and display only and grants nothing. The reasons are in
[the decision record](../decisions/2026-12-27-discovery-only-capability-labels.md).

## Give an operation a label

Set `capability_labels` on its `TypedOpSpec` row, or pass it to
`register_typed_operation` or `register_composite_operation`:

```python
capability_labels=("infra.vm.list",),
```

- Two to six parts joined by dots: `<area>.<thing>.<action>`. Each part
  starts with a lowercase letter and holds only `a-z`, `0-9` and `_`.
- At most 64 characters for each label and 8 labels for each operation, no
  label twice. A wrong label raises `ValueError` at registration.
- Use the same label as the same job on another connector. Search the code
  for `capability_labels=` before you make up a new one.
- The stored labels follow the code at each start. Imported operations have
  none.

## Where a label shows

- `search_operations`: a query that holds a label puts the operations with
  that label first. One such operation gives `matched`, more give
  `ambiguous`. Capital letters in the query do not matter. The search covers
  one connector, so ask each connector with the same label.
- A ranked hit and the exact-op contract carry `capability_labels` only when
  the operation has some.
- `GET /api/v1/operations/{descriptor_id}`, the connector review (REST and
  web console) and `policy explain` (REST, command line and web console).

`labels` on a search hit is something else: the `key=value` labels of the
policy classification.

Code: `operations/capability_labels.py`, `operations/_search.py`. A new
module that names the labels fails
`backend/tests/cross/test_capability_labels_authorize_nothing.py`. Add it to
the list there only when it searches or shows them.
