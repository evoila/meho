## Note
Four switches and one chart key are gone and their behaviour is now always on: `K8S_NODE_LIST_RESOURCES` (`k8s.node.list` always includes `capacity`, `allocatable`, `requested`, and `requests_error`), `KEYCLOAK_ANSWER_REALM` (Keycloak answers always include `managed_realm`, probes include `realm_name_differs` on mismatch, and approval reads show `target_realm` and realm delete `id`), `FILE_REF_PARAMS` and Helm key `config.fileRefParams` (file-reference parameters marked with `x-meho-switch: "file_ref_params"` are always visible and accepted), and `EMBEDDING_MODEL_HEALTH_CHECK` (startup always registers the advisory `embedding_model` readiness check when stored vectors come from another model).

## Action
Remove `config.fileRefParams` from your values file and remove `K8S_NODE_LIST_RESOURCES`, `KEYCLOAK_ANSWER_REALM`, `FILE_REF_PARAMS`, and `EMBEDDING_MODEL_HEALTH_CHECK` from `extraEnv`.
