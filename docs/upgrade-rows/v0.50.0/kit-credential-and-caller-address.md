## Note
Every built-in operation now declares all nine of its facts in its code, also the credential kind, "changes rights" and "address from the caller". No level and no approval mark changes. Connector kit 1.16 adds the optional keywords `credential` (`none`, `read`, `mint`, `write` or `use`) and `caller_address` to `register_typed_operation`, and `changes_rights` is "not declared" when a package leaves it out. A connector package operation that leaves one of the three out keeps its level and its approval mark, and MEHO writes one warning `operation_facts_warning` that names the missing facts.

## Action
Nothing to do. A connector package author can declare the three facts to stop the warning.
