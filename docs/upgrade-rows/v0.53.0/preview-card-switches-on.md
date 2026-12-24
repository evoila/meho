## Note
Three switches are gone and their behaviour is now always on: `PREVIEW_TYPED_WRITES` (`preview_operation` always previews typed/composite writes that are not `safe`, including credential writes with their own safe preview and `targets.register`, and always shows effect sentences and `targets.update` change diffs), `KEYCLOAK_RIGHTS_CHANGE_CARDS` (`preview_operation`, `meho_approvals_get`, and `meho_approvals_list` always include the Keycloak rights-change cards, current-state blocks, and `grant` facts), and `SECRET_MOVE_LINUX_TARGET_CARD` (`preview_operation` and approval reads always show the `linux:` side target, host, and SSH port fields on `secret.move` and `secret.handoff.export`).

## Action
Remove `PREVIEW_TYPED_WRITES`, `KEYCLOAK_RIGHTS_CHANGE_CARDS`, and `SECRET_MOVE_LINUX_TARGET_CARD` from `extraEnv`.
