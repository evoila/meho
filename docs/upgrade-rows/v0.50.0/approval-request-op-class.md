## Note
A new approval request of a hand-written operation stores the class `read` or `write` (the class of its run), not `other`, so an audit filter on the class finds it under the new class. A connector floor may now set the class `credential_write` or `credential_mint` on an imported operation; no floor that ships with MEHO sets them.

## Action
If you filter approval requests or audit rows by class, add `read` and `write` to the filter for hand-written operations.
