## Note
The Helm chart no longer has the keys `config.approvalAllowSelfApproval` and `sandboxMode.deleteGrantsFromApi`. MEHO reads neither setting for a decision, so without them every call gets the same answer and MEHO starts as before. Helm refuses a values file that still sets one of them ("additional properties ... not allowed"), and the upgrade does not run. Every other key stays and works as before, also `config.policy.classification`, `config.policy.engineShadow`, `config.policy.approverRouting`, `config.policy.customPolicy`, `sandboxMode.enabled`, `sandboxMode.confirmHost`, `config.freshSignInMaxAgeSeconds` and `config.approvalSignInLevel`.

## Action
Remove `config.approvalAllowSelfApproval` and `sandboxMode.deleteGrantsFromApi` from your values file before the upgrade. Leave the other keys as they are.
