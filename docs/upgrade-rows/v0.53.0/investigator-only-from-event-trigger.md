## Note

The checks investigator now runs only from an event trigger. MEHO starts no agent by its name after a Dashboard change; `CHECKS_INVESTIGATOR_AGENT` and `CHECKS_INVESTIGATION_POLL_TIMEOUT_SECONDS` are gone.

## Action

If an enabled agent named `checks-investigator` (or the name in `CHECKS_INVESTIGATOR_AGENT`) runs today without an event trigger, create the trigger from https://github.com/evoila/meho/tree/main/examples/checks-investigator before the update; then remove both variables from `extraEnv`.
