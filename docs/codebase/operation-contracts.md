# The operation contract check

The rules that every hand-written operation of a connector must meet, how
its guidance reaches an agent, and how a changed group text reaches a
running install. For a connector package, see also
[connector-packages.md](connector-packages.md).

## Operation contract check

An AI picks an operation from its summary, description, group text and
safety level. It fills in the parameters from the field descriptions. So
these texts are part of what a connector ships.

[`backend/tests/cross/test_operation_contracts.py`](../../backend/tests/cross/test_operation_contracts.py)
checks every hand-written (typed and multi-step) operation of every
connector. It reads what MEHO registers at start-up and calls no vendor
system. It runs in the normal unit test sweep. A new connector is covered
as soon as its registrar runs; nothing needs to be added to the test.

The fourteen rules (the rule name is in brackets):

1. A one-line summary of at most 120 characters, and a description of at
   most 300 characters. Longer guidance goes into `llm_instructions`
   (see "How the guidance reaches an agent" below). (`summary`)
2. Every parameter field, top level and nested, has a description.
   (`field_descriptions`)
3. The response schema names its fields: `properties`, or `items` with
   `properties`. (`response_schema`)
4. `llm_instructions` has `when_to_call`, `output_shape` and `next_step`.
   A change (any operation that is not `safe`) also has `preconditions`.
   (`llm_instructions`)
5. The parameter schema has at least one entry under `examples`, and each
   example passes the same schema check a real call gets. (`examples`)
6. No ticket number (`#` and three or more digits) in the summary, the
   description or the guidance. (`no_ticket_numbers`)
7. Every operation that is not `safe` has `requires_approval: true`.
   (`requires_approval`)
8. The operation's group exists and has a text. (`group`)
9. Every `destructive` operation has a preview builder
   (`register_preview_builder`). Without one it can never wait for
   approval. (`preview_builder`)
10. A `safe` operation is no write. It passes only when its row has the
    effect `read` and its id has no write word. The write words
    (`create`, `delete`, `set`, `start`, `power`, `save`, ...) are
    `WRITE_WORDS` in `backend/tests/_write_words.py`. Only tests read
    this list: no code of MEHO reads a name to decide what an operation
    does. The test
    `backend/tests/test_delete_names.py` proves that every delete sign
    (`backend/src/meho_backplane/delete_names.py`) is also a write word. The rule matches whole words between `.`, `_` and
    `-`, so "set" inside "settings" does not count. A real read whose id
    holds a write word (for example `mssql.ha.sync-health`) goes into
    `READS_WITH_A_WRITE_WORD` at the top of the test, with a one-line
    reason. The rule has no exception for a write: the test reads the
    row and nothing else. A `safe` row with another effect than `read`
    fails and is named, also when its connector marked the operation with
    `declare_safe_writes`. (`write_name`)
11. No example value looks real, because agents copy example values into
    real calls. A value fails when it holds an IPv4 or IPv6 address outside
    the documentation ranges (192.0.2.0/24, 198.51.100.0/24,
    203.0.113.0/24, 2001:db8::/32), a host name with a real top-level
    domain, a vendor-shaped id (`vm-42`, `host-12`, `domain-c8`,
    `datastore-15`, `resgroup-8`, `group-v3`, ...) or a UUID other than
    the all-zero one. A real top-level domain is any public one (the
    official list, kept in `backend/tests/data/top_level_domains.txt`) or
    a private-network ending such as `.local` or `.lan`. Nested values
    count too. A placeholder in angle brackets, such as `<vm-id>`, always
    passes. `example.com`, `example.org`, `example.net`, `.test`,
    `.example` and `.invalid` names are fine. Fixed vendor names that are
    the same on every system and end like a domain (for example
    `vsphere.local`, `cluster.local` or the Azure provider
    `Microsoft.Storage`) are in `VENDOR_NAMES`, each with a reason. A
    field whose name holds `version` may hold a value such as `9.0.2.0`.
    A field whose name holds `path` or `file` may hold a file name such as
    `release-notes.md`; there only the host parts are checked: the host of
    a URL, of a network share (`\\host\share`) or of an NFS export
    (`host:/export`). The checks are in
    `backend/tests/_operation_contract_placeholders.py`.
    (`example_placeholders`)
12. Every operation id that `llm_instructions` names in backticks is a
    registered operation, of any connector. A backticked word counts as an
    operation id when it has the shape of one (lowercase parts with dots,
    such as `k8s.pod.list`), whatever its first part. So a wrong first
    part (`kubernetes.node.list` for `k8s.node.list`) is caught. A word
    that only looks like an operation id (a file name such as
    `config.yaml`, a field path, an API group, or the Linux setting
    `net.ipv4.ip_forward`) goes into `NOT_OPERATION_IDS` at the top of the
    test, with a reason. The live check fails on an entry that no guidance
    names any more. This rule needs the list of all registered
    operations. So a test that checks one operation alone
    (`check_operation(op)`) skips it; the live check runs it.
    (`named_operations_exist`)
13. A parameter field that looks like an address carries
    `x-meho-caller-address: true`. A field looks like an address by its
    name (`url`, `uri`, `host`, `hostname`, `fqdn`, `address`, `server`,
    `remote`, `peer`, `endpoint`, `resolver`, or a name that ends in
    `_url`, `_host` or `_address`) or by its schema `format` (`uri`,
    `url`, `hostname`, `ipv4`, `ipv6`). A field that only looks like an
    address goes into `NOT_CALLER_ADDRESSES` in
    `backend/tests/_operation_contract_addresses.py`, with a reason.
    (`caller_address`)
14. An operation that takes a reference to a stored secret (a field named
    `secret_ref`, or one that ends in `_secret_ref`, `password_ref` or
    `credential_ref`) and an address the caller gives is `caution` or
    higher and has `requires_approval: true`. MEHO reads the secret, and
    the call sends it to that address. The secret field counts at any
    depth, also inside a schema definition (`$defs`, `definitions`). A
    field in `NOT_CALLER_ADDRESSES` does not count as an address here.
    (`stored_secret_address`)

Ingested (generic) operations are not checked here. Their safety level
comes from the HTTP method and the safety floors in
`operations/ingest/safety_floors.py`: a connector's own floor (for
example `connectors/hetzner_robot/ingest_safety.py`), the catalog row's
safety overlay, the op class and the caller-address marker.

The gaps that exist today are listed in
[`backend/tests/data/operation_contract_gaps.yaml`](../../backend/tests/data/operation_contract_gaps.yaml),
as connector id, then operation id, then the rules it does not meet yet.
The list may only get shorter:

- A gap that is not in the list fails the test. Fix the operation. Do not
  add the gap to the list.
- A listed gap that is gone also fails the test. The message names the
  entry. Delete that rule line (and the operation, or the connector, when
  nothing is left under it).
- The list never holds a `stored_secret_address` entry, and never a
  `caller_address` entry for an operation that takes a stored secret and
  an address the caller gives. The test refuses such an entry: fix the
  operation instead.
- A `requires_approval` or `write_name` entry is a safety gap. Each one
  has a comment with the reason it is still open. Fixing one changes who
  must approve the operation, so the pull request that fixes it names the
  operation.

To shrink the list: fix the operation's texts or schemas, run
`cd backend && uv run pytest tests/cross/test_operation_contracts.py`,
and delete the entries the test reports as fixed.

A new connector should meet all fourteen rules from the start, so it adds
nothing to the gap list. Every operation states `safety_level` and
`requires_approval` in its own spec; no connector keeps a default for
them in its spec class or registrar.

Group texts are not checked for safety claims here; that is a separate
test.

### How the guidance reaches an agent

The texts in `llm_instructions` do not reach every agent yet.

- **Summary and description** reach every agent: in each
  `search_operations` hit and in the exact-op contract.
- **The prose keys of `llm_instructions`** (`when_to_call` /
  `when_to_use`, `preconditions`, `parameter_hints`, `output_shape`,
  `next_step`) reach an agent only in the exact-op contract
  (`search_operations` with `op_id`), in its `guidance` block. They are
  cut to a size limit. Details: `docs/codebase/mcp.md`, exact-op mode.
- **Machine keys** (`pagination_hint`, `result_ordering`,
  `result_scalars`, `result_objects`, `result_digest`) are read by MEHO
  itself to shape the result. `pagination_hint` is also in the contract.
- Search does not rank on `llm_instructions`, and ranked hits never
  carry it.
- A tenant admin can read the full `llm_instructions` in the console and
  through `GET /api/v1/operations/{descriptor_id}`.

## How group texts reach running installs

A group text (`when_to_use`) of a hand-written connector lives in the
connector's code. MEHO writes it into the `operation_group` row at
start-up. Since #4332, a text change in the code reaches installs that
already have the row, unless an operator changed the text.

How it works
([`_resolve_or_create_group`](../../backend/src/meho_backplane/operations/typed_register.py)):

- When MEHO writes a code text, it also stores the SHA-256 of that text
  in `operation_group.code_text_hash`.
- At start-up, for each group:
  - The row has a hash, and the hash does not match the row's text: an
    operator wrote this text with `meho connector edit-group`. MEHO keeps
    the row as it is. This also holds when a later code text happens to
    be the same as the operator's text. MEHO does not store that hash,
    because the row would then look like a text MEHO wrote, and the next
    code text would overwrite the operator's choice.
  - The row already holds the code text: MEHO only stores its hash.
  - The row's text still matches its stored hash: no one changed it, so
    MEHO writes the new code text and its hash.
  - Otherwise MEHO keeps the row as it is. This is a text MEHO cannot
    prove it wrote (no hash).
- The write only lands when the row still holds the text and hash MEHO
  read a moment before. During a rolling update, an operator can save an
  edit through another instance in between. That edit is kept, and the
  start-up logs `operation_group_text_refresh_skipped`.
- Some connectors give one group different texts from different
  operations. Only the first text of a start-up counts, the same text a
  fresh install writes. So the row does not change back and forth.
- Groups from spec ingestion have no hash. Their texts never change at
  start-up.

Migration
[`0123`](../../backend/alembic/versions/0123_add_operation_group_code_text_hash.py)
adds the column. It also stores the hash for rows that still hold a text
MEHO shipped in an earlier version (every release from v0.2.0, including
the texts of migration `0011`). Those rows then refresh like any other.

What this means for a connector author: change the text in the code. No
data migration is needed. A test for this is in
[`backend/tests/test_operations_group_text_refresh.py`](../../backend/tests/test_operations_group_text_refresh.py).
