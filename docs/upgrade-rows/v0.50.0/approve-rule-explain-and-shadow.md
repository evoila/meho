## Note
`meho policy explain` and the shadow check of approvals (`POLICY_ENGINE_SHADOW`) now ask the same approve rule as the approve itself. So the part "may I approve my own request?" of explain, and the evaluator's approval answer, can say yes where they said no before, for example an Operator's own `dangerous` request or the request of the Operator's own agent. Explain keeps the two parts callers read: the answer and the approvers.

## Action
No action. A script that read explain's old approval answer reads the new one.
