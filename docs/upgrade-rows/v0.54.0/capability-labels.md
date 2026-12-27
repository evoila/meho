## Note
An operation can carry capability labels, such as `infra.vm.list`. A search for a label finds the operations that do the same job on each connector. `meho policy explain` and the connector review show the labels. A label grants no access and changes no decision. The database step adds one column, `capability_labels`, to `endpoint_descriptor`.

## Action
Nothing to do.
