## Note
Every built-in operation now declares all nine of its facts in its code, also the credential kind, "changes rights" and "address from the caller". No level and no approval mark changes. The SQL Server operations `mssql.backup.database` and `mssql.backup.restore` mark their `path` as an address from the caller, because it can be a network share: a standing grant does not cover them, and a person approves each call. Connector kit 1.16 adds the optional keywords `credential` (`none`, `read`, `mint`, `write` or `use`) and `caller_address` to `register_typed_operation`; `changes_rights` keeps the default `False`. A connector package operation that leaves `credential` or `caller_address` out keeps its level and its approval mark, and MEHO writes one warning `operation_facts_warning` that names the missing facts.

## Action
Nothing to do. A connector package author can declare the three facts to stop the warning.
