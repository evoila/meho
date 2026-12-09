## Note
The policy parts that needed `CUSTOM_POLICY` or `POLICY_CLASSIFICATION` are now on every install. The console menu has the Policy page. `search_operations` shows `category` and `labels`, and lists the policy operations under the connector `policy-registry-1.x`. `meho_connector_edit_op` and `meho_connector_edit_group` take `category` and `labels`, and `meho_connector_review` answers with them. A change of `safety_level` or `requires_approval` of one operation over REST, with `meho connector edit-op` or with `meho_connector_edit_op`, and `meho connector remove-override`, now waits until an admin approves it in the web console (REST answers `202`). `preview_operation` has no `policy_rule` and no `approvers` field.

## Action
A script that edits the risk level or approval of an operation must expect `202` and an approval request id, and a person must approve the request in the web console. Use `meho policy explain` to see the rule of a call and who may approve it.
