## Note
`meho policy explain` now asks the same approve rule as the approve itself. So the part "may I approve my own request?" of explain can say yes where it said no before, for example an Operator's own `dangerous` request or the request of the Operator's own agent. Explain keeps the two parts callers read: the answer and the approvers.

## Action
No action. A script that read explain's old approval answer reads the new one.
