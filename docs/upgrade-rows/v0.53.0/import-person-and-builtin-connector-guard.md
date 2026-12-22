## Note
A tenant can no longer import an API file under the name of a connector that has built-in operations (REST returns HTTP `422` and MCP returns `-32602` with `builtin_connector_tenant_import`; a platform admin can still run an install-wide import with no `tenant_id`). An agent login, a service login, and a hosted agent run of a person's login can no longer start an import (REST returns HTTP `403` and MCP returns a permission refusal). Rows from imports stored before the upgrade stay as they are.

## Action
None. Use a connector's built-in operations or import custom specs under a distinct connector name, and run imports with a personal login.
