## Note
`APPROVAL_ALLOW_DELEGATED_DECISION` is gone. A delegated decision (an approve or reject whose reason ends with an `Instructed-by:` block) is allowed only while test mode `YOLO_MODE` is on. The chart key `config.approvalAllowDelegatedDecision` is refused by Helm. `features.approval_queue.delegated_decision_posture` on `GET /ready` is gone; `features.approval_queue.yolo_mode` shows test mode instead. See https://github.com/evoila/meho/blob/main/docs/codebase/test-mode.md.

## Action
Remove `config.approvalAllowDelegatedDecision` from your Helm values before the upgrade, else `helm upgrade` fails. An install that needs delegated decisions must be a test install with test mode on.
