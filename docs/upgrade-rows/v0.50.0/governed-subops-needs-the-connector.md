## Note
`GET /api/v1/operations/governed-subops` needs the query parameter `connector_id`: the connector of the call, as `meho_connector_list` shows it (for example `vmware-rest-9.0`, or the product name for a connector with no version). Without it the answer is 422, with a plain sentence that says what to send. `meho operation subops` needs `--connector` in the same way. Two connectors can publish the same multi-step operation id, each with its own step list: the answer is the list of the connector you name. The approval card, the preview, the check before an agent's call and the role check of a Reader also read the step list of the connector of the call.

## Action
A script or client that asks for the steps of an operation sends `connector_id` (CLI: `--connector`) on every request, for example `meho operation subops vmware.composite.tag.create --connector vmware-rest-9.0`.
