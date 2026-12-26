## Note
A policy file with a new agent rule for a connector that the tenant does not have is now refused, with the closest known name as a hint. Before, such a rule was stored and never counted. A stored rule with such a name gives a warning only. The import form of the Policy page now asks only for the file you previewed: when the policy, a standing grant or the file changed after the preview, look at the changes again.

## Action
Nothing for stored policies. If you import policy files from a script for a new tenant, add the connector first and import the file after it.
