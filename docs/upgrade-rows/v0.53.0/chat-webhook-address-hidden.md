## Note
The key in a Slack, Teams or Mattermost webhook address is now hidden as `[REDACTED:url_secret]` in answers, approval cards, traces and audit rows. A call that waits for approval and whose inputs hold such an address keeps its inputs only in the encrypted one-time store. Without `APPROVAL_HANDOFF_ENCRYPTION_KEY` MEHO refuses such a call instead of letting it wait. See https://github.com/evoila/meho/blob/main/docs/codebase/redaction.md.

## Action
Set `APPROVAL_HANDOFF_ENCRYPTION_KEY` (Helm chart: `approvalHandoff`) if it is not set and you send webhook addresses through MEHO.
