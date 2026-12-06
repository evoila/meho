# The setup file of an imported connector

> Durable map of the export of a setup file. Update in lock-step with the
> code; a stale entry is a bug.

## Overview

People set up an imported connector after the import: they edit the group
texts, write texts for agents, set a category and labels, make an operation
stricter, switch operations on, and confirm the attributes of each group.
The setup file holds this work, so it can go to another MEHO.

- One read writes the file. It changes nothing.
- The file holds the SHA-256 checksum of each API file, not the API file. On
  the other MEHO, a person uploads the vendor's API file next to the setup
  file. (The import with a setup file is a separate task.)
- The file holds nothing that belongs to one install (see "What is never in
  the file").
- The same stored state gives the same file, byte for byte. Keys are sorted,
  every list is sorted, and the file holds no time of the export. So a
  second export with no change has the same checksum.

Ways in, all with the role Operator (like the review read):

| Way | What |
|---|---|
| REST | `GET /api/v1/connectors/{connector_id}/setup-file[?prefer=tenant\|builtin\|legacy]` (`api/v1/connectors_ingest.py`, `get_setup_file_endpoint`) |
| CLI | `meho connector export <connector_id> [-o file] [--prefer ...]` (`cli/internal/cmd/connector/export.go`). Without `-o` the file goes to stdout. The CLI writes the bytes as the backplane sent them. |
| Console | The button "Export setup file" in the review drawer of a connector (`ui/routes/connectors/setup_file_export.py`, route `GET /ui/connectors/registry/{connector_id}/setup-file`). It shows for an Operator or Admin of the tenant, and only when the connector has an imported operation. |

There is no MCP tool, no setting and no migration.

## Key types

- `operations/ingest/setup_file.py`
  - `build_setup_file(session, *, connector_id, scope, reading_tenant_id)`
    reads the stored rows and returns the file as a sorted dict.
  - `render_setup_file(content)` gives the bytes: JSON with sorted keys, an
    indent of two spaces, UTF-8, one newline at the end.
  - `setup_file_name(connector_id)` is the download name,
    `<connector_id>.meho-setup.json`.
  - `NoImportedOperationsError`: the connector has no imported operation.
    The REST read answers `404`.
- `ReviewService.get_setup_file` (`operations/ingest/service.py`) finds the
  connector the same way as the review read, with the same `409` (the id
  matches a tenant connector and a built-in one) and `404` answers.

## The format (version 1)

```json
{
  "format": "meho-connector-setup",
  "format_version": 1,
  "connector": {
    "connector_id": "example-rest-1.0",
    "product": "example",
    "version": "1.0",
    "auth_scheme": "bearer_token"
  },
  "api_files": [{"sha256": "<64 hex characters>"}],
  "groups": [
    {
      "key": "items",
      "name": "Items",
      "when_to_use": "Use for items.",
      "category": "inventory",
      "labels": {"team": "platform"},
      "confirmed": {"at": "2026-11-29T10:00:00+00:00", "by": "person"}
    }
  ],
  "operations": [
    {
      "method": "GET",
      "path": "/items",
      "parameter_schema_sha256": "<64 hex characters>",
      "group": "items",
      "is_enabled": true,
      "custom_description": "Lists the items.",
      "llm_instructions": {"when_to_call": "To find an item."},
      "category": null,
      "labels": {},
      "risk_level": null,
      "always_needs_approval": false,
      "deletes_at_import": false,
      "attributes": {
        "effect": "read", "credential": null, "changes_rights": false,
        "caller_address": false, "cannot_be_undone": false,
        "runs_caller_code": false, "turns_off_safeguard": false,
        "interrupts_service": false, "deletes": false
      }
    }
  ],
  "notes": [
    {"method": "DELETE", "path": "/items/{id}", "note": "approval_turned_off_at_source"}
  ]
}
```

Field by field, with the source:

| Field | Source |
|---|---|
| `format`, `format_version` | Constants `SETUP_FILE_FORMAT`, `SETUP_FILE_VERSION`. A change that a reader of version 1 cannot read raises the version. |
| `connector.connector_id`, `product`, `version` | The id the caller gave, and the scope MEHO found. |
| `connector.auth_scheme` | `ingested_auth_profile.auth_scheme`: only the name of the sign-in type. Not the secret field names. `null` when the import chose none. |
| `api_files[].sha256` | `spec_provenance.sha256`, one entry per checksum, sorted. Nothing else of that row. |
| `groups[]` | Each `operation_group` row that holds an imported operation of the connector, sorted by `key`: `group_key`, `name`, `when_to_use`. |
| `groups[].category`, `labels` | The policy entries that name exactly this connector and this group (`{connector, group}`, no `op`, no wildcard), from the install's policy document and the caller's tenant's. The tenant's value wins; labels add up. |
| `groups[].confirmed` | `null`, or the time (UTC) and the kind: `person`, or `connector_package` when a connector package confirmed it (`pack:` in `attributes_confirmed_by`). Never the login id. |
| `operations[]` | Each imported row (`source_kind = "ingested"`) of the scope, sorted by path, then method. |
| `parameter_schema_sha256` | SHA-256 of the stored parameter schema as compact JSON with sorted keys. The import on the other MEHO can check that its API file gives the same operation. |
| `group` | The group key, or `null` for an operation in no group. |
| `is_enabled`, `custom_description`, `llm_instructions`, `deletes_at_import` | The row's values. |
| `category`, `labels` | The policy entries that name exactly this operation (`{connector, op}`, no wildcard), then the `category` and `labels` of the overrides of this operation (install, then tenant). Later values win; labels add up. |
| `risk_level` | The highest override level above the row's own level, or `null`. |
| `always_needs_approval` | `true` when an override turns approval on and the row's own flag is off. |
| `attributes` | The nine attributes (`stored_answers` in `group_attributes.py`): seven stored on the row, the credential class and the caller-address mark from the floors. An attribute nobody confirmed is `null`. |
| `notes[]` | One note per operation with an override that turns approval off: `approval_turned_off_at_source`. The reason text of that override is never in the file. |

The overrides and the policy entries read are those of the install
(`tenant_id IS NULL`) and those of the caller's tenant. An override that
lowers nothing and raises nothing (the same level as the row) is not in the
file.

## What is never in the file

A test reads the file and checks each one
(`tests/test_api_v1_connectors_setup_file.py`):

- tenant ids, target names or ids, credentials, secret paths, secret field
  names;
- the address of an API file (`spec_provenance.uri`), and how it was fetched;
- login ids of persons (who imported, who confirmed, who set an override);
- audit rows, approval requests, grants, embeddings;
- the reason text of an override that turned approval off;
- typed operations of a mixed connector, and groups that hold only typed
  operations.

## Dependencies

- `operations/ingest/group_attributes.py` (`stored_answers`).
- `operations/ingest/spec_provenance.py` (`load_spec_provenance`).
- `policy/classification.py` (`RISK_LEVELS`, `has_wildcard`).
- The tables `endpoint_descriptor`, `operation_group`,
  `operation_policy_override`, `tenant_policy`, `spec_provenance`,
  `ingested_auth_profile`.

## References

- Spec ingestion and the review read: `docs/codebase/spec-ingestion.md`.
- Category, labels and the policy document: `docs/codebase/policy-classification.md`.
