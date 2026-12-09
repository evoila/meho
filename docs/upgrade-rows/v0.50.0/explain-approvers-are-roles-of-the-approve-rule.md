## Note
`meho policy explain` now lists who may approve as roles from the one approve rule: `approvers.roles` (`Operator`, `Admin`, `Platform Admin`, the lowest first), at the level the call counts as. The fields `approvers.groups` and `approvers.floor` are gone, `approvers.rule` now names a rule of the approve rule (for example `approve:operator_up_to_dangerous`), and the new `approvers.reason` says why no role is named. The stored `routing` section no longer makes this list, and a stored routing that is not valid no longer gives a 409 from explain. So the list names Operators for a `dangerous` call, where it named only Admins before.

## Action
A script that reads `approvers.groups` or `approvers.floor` from `POST /api/v1/policy/explain` reads `approvers.roles` instead. Update the `meho` command line together with the server, so `meho policy explain` prints the new list.
