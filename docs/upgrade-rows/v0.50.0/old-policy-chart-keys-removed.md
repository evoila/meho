## Note
The Helm chart no longer has these keys: `config.policy.classification`, `config.policy.engineShadow`, `config.policy.approverRouting`, `config.policy.customPolicy`, `config.approvalAllowSelfApproval`, `sandboxMode`, `config.freshSignInMaxAgeSeconds` and `config.approvalSignInLevel`. The new policy model has no switch, and test mode (`config.yoloMode`) replaces sandbox mode. Helm refuses a values file that still sets one of them ("additional properties ... not allowed"), and the upgrade does not run.

## Action
Remove these chart keys from your values file before the upgrade: `config.policy.classification`, `config.policy.engineShadow`, `config.policy.approverRouting`, `config.policy.customPolicy`, `config.approvalAllowSelfApproval`, `sandboxMode`, `config.freshSignInMaxAgeSeconds`, `config.approvalSignInLevel`.
