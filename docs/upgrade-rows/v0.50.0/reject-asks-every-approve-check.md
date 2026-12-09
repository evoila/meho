## Note
A reject of a waiting request asks every check that an approve asks. A person who may not approve a request may not reject it. So a change of rights is rejected only by an admin, in the web console, and a request for an operation that needs the Admin role is rejected only by an Admin. The request window of the web console shows no Deny button to a person who may not reject, and says who may decide. `POST /api/v1/approvals/{id}/reject` answers 403 with the reason: `rights_change_required`, or `role_floor_required` with the role that is needed. An Operator turns down a pending run approval list with a change of rights no more: an admin does.

## Action
A person who must reject such a request needs the role that approves it. To take back your own request, use `meho approvals withdraw <id>`. A script that matched `insufficient_role` on a refused reject reads the new reason.
