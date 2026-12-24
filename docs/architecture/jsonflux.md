# JSONFlux — the vendored set-shaped-response reducer

The `JsonFluxReducer` is MEHO's production answer to CLAUDE.md postulate 6
and v0.1-spec §4: no agent ever sees a 4 MB raw API response. Any
operation returning a set-shaped payload above threshold is profiled from its
captured JSON rows, summarized, and replaced with a
[`ResultHandle`](operations-substrate.md#jsonflux-integration) carrying a
bounded inline `sample` plus a self-documenting `fetch_more` envelope. The
**full** normalized row set is spilled to a Valkey-backed
`ResultHandleStore` (keyed by `(tenant_id, handle_id)`, server-enforced
TTL, row count capped by `RESULT_HANDLE_MAX_SPILL_ROWS`), and the
`result_query` read surface — the MCP meta-tool and the REST route `POST
/api/v1/operations/result-query`, both wrapping one shared core (#3179) —
pages it back beyond the inline sample. When
the spill succeeds the handle's `fetch_more.drill_in` is `available=true`
and names that surface; when it is skipped or the store is unreachable the
envelope still tells the agent how to act on more than the sample (re-call
with narrower params / native pagination) and the reduce path is
unaffected (fail-open).

The reduction engine is **vendored** — copied into this repo rather than
pulled as a PyPI dependency — because the upstream is a single
unversioned commit and the load-bearing copy is MEHO.X's fork. This doc
records the provenance, the license chain, what diverges from MEHO.X, the
adapter that wires the vendored tree into the dispatcher, and the runbooks
for keeping the copy in step (upstream-sync) or flowing fixes back
(reverse-sync).

## Source provenance

The vendored tree lives at
[`backend/src/meho_backplane/jsonflux/`](../../backend/src/meho_backplane/jsonflux/).
It is a verbatim copy (headers aside — see [License](#license)) of the
MEHO.X fork:

- **Vendor source:** MEHO.X `meho_app/jsonflux/` at commit **`fc82cf93`**
  (`fix(types): remove 65 unused type: ignore comments across 38 files`,
  2026-04-01) — the latest commit touching `meho_app/jsonflux/` and the
  latest mypy-clean state of that tree. Vendored by T2 (#752).
- **Upstream origin:** `github.com/ikaric/jsonflux` at commit **`da85962`**
  (`"Initial commit"`). This is the *only* commit on upstream — no tags, no
  version history. The code declares `__version__ = "1.0.0"` with no
  matching git tag; the MEHO.X fork downgraded its own `__version__` to
  `"0.1.0"` (verifiable at
  [`jsonflux/__init__.py`](../../backend/src/meho_backplane/jsonflux/__init__.py))
  to signal "this is a fork, not the unversioned upstream".

The provenance chain is therefore:

```
ikaric/jsonflux (da85962, MIT)
        │  forked into MEHO.X
        ▼
MEHO.X meho_app/jsonflux/ (fc82cf93, AGPL-3.0-only — 22 fork commits)
        │  vendored into evoila/meho
        ▼
backend/src/meho_backplane/jsonflux/ (Apache-2.0 — this repo)
```

The license-path decision that gates this vendoring is recorded in the T1
ADR: [`docs/decisions/jsonflux-license.md`](../decisions/jsonflux-license.md).

## License

The vendored tree ships under **Apache-2.0**, uniform with the rest of
`evoila/meho`. Every vendored file carries the repo-standard two-line
SPDX header:

```python
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group
```

This is **Option B** of the T1 ADR: @ikaric — who is both the original
`ikaric/jsonflux` (MIT) author *and* the author of the MEHO.X
(`AGPL-3.0-only`) fork — relicensed the MEHO.X-adjusted code to Apache-2.0
for vendoring here. The signoff of record and the full option analysis
(why not re-import MIT upstream, why not an MIT carve-out) live in the
ADR: [`docs/decisions/jsonflux-license.md`](../decisions/jsonflux-license.md).
The signoff is **not** re-pasted here — the ADR is the single source of
truth for it.

Attribution is recorded in the repo-root [`NOTICE`](../../NOTICE) file,
which credits @ikaric / `ikaric/jsonflux` as the upstream origin and names
the `fc82cf93` vendor pin.

### Why the SPDX header differs from MEHO.X

MEHO.X ships `# SPDX-License-Identifier: AGPL-3.0-only` on every jsonflux
file (added in MEHO.X commits `84-01` / `100-01`). Apache-2.0 **cannot
ship AGPL-3.0 code** — the copyleft would contaminate the whole
backplane. So T2 replaced the `AGPL-3.0-only` header with `Apache-2.0` on
every vendored file. Only the SPDX line changed; the
`# Copyright (c) 2026 evoila Group` line was already present on the MEHO.X
files and was kept. This relicensing is what required @ikaric's signoff —
see the ADR. **Do not "fix" these headers back to AGPL or MIT on a future
sync** — the AGPL-header gotcha is exactly what the ADR exists to prevent
recurring.

## MEHO.X divergence catalog

The vendored tree is **not** upstream `ikaric/jsonflux`. MEHO.X shipped 22
jsonflux-touching commits since the fork, diverging across six categories.
Five are quality-bar hygiene that `evoila/meho` would regress on if it
re-imported from the MIT upstream; only one is functional. Restating the
catalog from Initiative #750 §"Why the import policy needs a ticket":

| # | Category | Kind | MEHO.X commit(s) |
|---|---|---|---|
| 1 | Smart `register()` with `unwrap='auto'\|True\|False` + `append=True` shape detection | 🟢 functional | `8f48c141 feat(68.1-01)` |
| 2 | mypy zero-error pass (36 jsonflux + 22 core errors) | 🟡 hygiene | `106-04`, `108-01`, `fc82cf93` |
| 3 | ruff zero-error pass (188 fixes + per-file ignore policy) | 🟡 hygiene | `105-01` |
| 4 | SonarQube cognitive-complexity suppressions (~10 hot funcs) | 🟡 hygiene | `107-03`, `107-07` |
| 5 | Module-level string-constant extraction (S1192) | 🟡 hygiene | `107-03` |
| 6 | SPDX headers `AGPL-3.0-only` on every file | 🔴 relicensed | `84-01`, `100-01` |

Category 6 is the one T2 *reversed* (AGPL → Apache-2.0); see
[License](#license). Categories 2–5 are why the policy is "vendor the fork
verbatim", not "re-import upstream and re-apply" — re-applying ~500 net
line-changes across 22 commits by hand is the path most likely to silently
drop a fix.

### The functional divergence: smart `register()`

Category 1 is the only behaviorally-different code. The smart `register()`
on
[`QueryEngine`](../../backend/src/meho_backplane/jsonflux/query/engine.py)
adds two parameters over upstream and detects the response *shape* before
materializing it — load-bearing for vendor APIs that wrap their
collections in envelopes (vCenter REST, NSX, SDDC Manager, K8s, Vault all
do).

The verbatim signature:

```python
def register(
    self,
    name: str,
    source: str | Path | dict | list,
    path: str | None = None,
    description: str | None = None,
    unwrap: bool | str = "auto",   # 'auto' | True | False
    append: bool = False,          # concatenate vs. replace same-named table
) -> QueryEngine: ...
```

With `unwrap="auto"` (the default the reducer uses), `register()`
classifies a dict source into one of **four shape-detection paths** —
exercised by the four shapes vendor list ops actually emit:

```python
from meho_backplane.jsonflux.query.engine import QueryEngine

eng = QueryEngine()

# Path 1 — flat array: [{...}, ...]  ->  one multi-row table.
eng.register("vms", [{"id": "vm-1"}, {"id": "vm-2"}])
# table "vms": 2 rows

# Path 2 — wrapped collection: {"results": [...], "total": N}  ->
#   the list becomes the main table; scalars/nested objects spill into a
#   "{name}_meta" companion table (latest page wins on append).
eng.register("nsx", {"results": [{"id": "seg-1"}], "result_count": 1})
# table "nsx": 1 row;  table "nsx_meta": 1 row (result_count=1)

# Path 3 — single flat object: {"k": "v"}  ->  1-row table,
#   tier_hint="inline" (it is metadata, not a collection).
eng.register("vm", {"power_state": "POWERED_ON", "cpu_count": 4})
# table "vm": 1 row, inline

# Path 4 — multi-collection: {"pods": [...], "svcs": [...]}  ->
#   split into "{name}_pods" and "{name}_svcs" tables.
eng.register("k8s", {"pods": [{"name": "a"}], "svcs": [{"name": "b"}]})
# table "k8s_pods": 1 row;  table "k8s_svcs": 1 row
```

`unwrap=True` forces the first-list-of-dicts-value path regardless of
shape; `unwrap=False` forces a 1-row table. The detection itself lives in
`QueryEngine._detect_and_split(...)`; the four-path contract is documented
verbatim on the `register()` docstring.

> **Note on list-of-scalars.** `register(unwrap="auto")` classifies a
> *list of scalars* (Vault's `{"keys": ["a", "b", ...]}`) as metadata and
> collapses it to a 1-row table — not one row per key. MEHO's own code
> does not call `register()`: the [reducer adapter](#reducer-adapter)
> detects the collection itself and normalizes list-of-scalars to
> `[{"value": "a"}, ...]` rows (`_normalize_rows` in
> `jsonflux_reducer.py`), so the row count (the threshold input) is
> correct for every vendor shape. The `result_query` core hands DuckDB an
> Arrow table directly (`engine.conn.register` in
> `operations/result_query.py`).

### Connection sandbox

Data only ever enters the engine via in-memory Arrow tables
(`conn.register`); DuckDB is never asked to read a file or URL itself —
sources are decoded in Python (`msgspec`) and handed over as Arrow. The
`QueryEngine` constructor opens the `:memory:` connection with
`config={"threads": 1}`, plus `"async_threads": 1` on duckdb 2.0 or newer.
duckdb 2.0 starts its own pool of I/O threads for each connection, sized by
the CPU count, and a later `SET threads` does not limit that pool. duckdb
1.5 does not know the `async_threads` option and rejects it, so the engine
passes it only on 2.0 or newer. The constructor then enforces the
data contract via `_harden_connection()`:

```python
self.conn.execute("SET enable_external_access=false")
self.conn.execute("SET allow_community_extensions=false")
self.conn.execute("SET autoinstall_known_extensions=false")
self.conn.execute("SET autoload_known_extensions=false")
self.conn.execute("SET max_memory='256MB'")
self.conn.execute("SET threads=1")
self.conn.execute("SET lock_configuration=true")  # must be last
```

`enable_external_access=false` denies `ATTACH`, `COPY`, and
`read_csv`/`read_json`/`read_parquet`; `allow_community_extensions=false`
plus the `autoinstall`/`autoload_known_extensions=false` pair block both
third-party and built-in extension installs/loads; `max_memory` and
`threads` bound the engine's resources; `lock_configuration=true` freezes
all further configuration and so must be applied **last** — every `SET`
above must precede it, because a post-lock `SET` raises
`InvalidInputException`. This is
defense-in-depth against the latent arbitrary-file-read / SSRF /
untrusted-extension surface that arbitrary SQL (e.g. the `result_query`
query surface, #3366) would expose. See the
[DuckDB securing guide](https://duckdb.org/docs/current/operations_manual/securing_duckdb/overview.html)
and the [configuration reference](https://duckdb.org/docs/current/configuration/overview.html).

## Reducer adapter

The dispatcher does not call the vendored package directly. The bridge is
[`meho_backplane.operations.jsonflux_reducer.JsonFluxReducer`](../../backend/src/meho_backplane/operations/jsonflux_reducer.py),
shipped by T3 (#753). It structurally satisfies the
[`Reducer` Protocol](operations-substrate.md#jsonflux-integration) (the
Protocol is `@runtime_checkable`, so no explicit inheritance) and is
installed as the production default at app startup via
`set_default_reducer(JsonFluxReducer())` in
[`main.py`](../../backend/src/meho_backplane/main.py). The module-level
fallback in the dispatcher remains `PassThroughReducer()`; the running app
overwrites it with `JsonFluxReducer`.

The adapter derives its handle artifacts without constructing an engine.
Per `reduce(payload, schema, context)`: it detects the primary collection
(envelope key or bare list), admits the complete captured payload against
bounded work limits, normalizes list-of-scalars to row dicts, checks the
threshold, and — when over — builds an all-row field catalog from captured
JSON. The catalog drives the JSON Schema (Draft 2020-12), markdown summary,
and raw preview before the reducer returns
`(summary_dict, ResultHandle)`. Small / scalar payloads return
`(payload, None)` unchanged.

The catalog records which scalar families are safe for a relational
query. `result_query` builds the same catalog again from the stored rows
and uses it to check every field a query names (#3635, see
*"Query surface"* below). DuckDB only sees the result at query time, and
only the queryable fields.

### Result field catalog (#3631)

The captured JSON is the source of truth. The catalog
([`jsonflux/query/result_catalog.py`](../../backend/src/meho_backplane/jsonflux/query/result_catalog.py),
`build_catalog`) has one entry per exact top-level key seen in **any**
row: its JSON kinds, whether it is nullable (null or missing in some
row), and whether it is queryable, with a `reason` when it is not. A
queryable field has one scalar kind (or whole and decimal numbers that a
64-bit float holds exactly), no integer past 64 bits, and no non-finite
number. Entries are sorted by key, so neither the catalog nor `schema_`
depends on row order. `schema_` lists one property per entry in that
order; a field seen with several kinds gets a `type` array. The preview
rows are raw captured rows, so the first row can lack a field the schema
lists. `tests/test_result_reduction_properties.py` checks these rules
with seeded row permutations; the full rules are in
[`docs/codebase/result-spill.md`](../codebase/result-spill.md#result-field-catalog-3631).

Collection detection distinguishes a *paginable list* from a
*dict-of-arrays detail object* (#2113). A dict with no recognized
envelope key is only treated as a collection when it carries **exactly
one** *real* list-valued field (a single collection next to scalar
siblings — `k8s.logs`'s `lines` next to `pod` / `namespace` /
`truncated`). A dict with **more than one** *real* list-valued field is a
single detail object whose arrays are coordinate fields, not pages of one
set (`k8s.pod.info`'s `containers` / `container_statuses` / `volumes` /
`conditions`); it passes through verbatim (`(None, None)` from detection)
rather than materializing whichever sub-array happens to be longest and
discarding the siblings. Before #2113 the largest-list fallback picked
`conditions` (5 all-`True` rows) for a real application pod and silently
dropped `container_statuses` — the image / ready / restart-count / state
data an operator actually reads.

The single-vs-multi count excludes pagination / HATEOAS metadata keys —
`links`, `_links`, `pageInfo`, `page_info` (`_METADATA_LIST_KEYS`) —
before deciding (#2184). Those siblings are transport metadata, not the
payload's rows, so vROps / VCF-operations'
`{resourceList: [...], pageInfo: {...}, links: [{...}]}` counts **one**
real list field (`resourceList`) and still reduces as a collection. The
first iteration of the #2113 fix omitted the carve-out: the HATEOAS
`links` array made it a two-list payload, tipped it into the detail-object
exemption, and shipped a genuine large collection (hundreds–thousands of
monitored objects) unreduced with `handle=None`. The pod-info detail
object is unaffected — none of its arrays are metadata keys, so it still
counts more than one real list field and stays exempt.

### Constructor defaults

Read off the shipped adapter
([`jsonflux_reducer.py`](../../backend/src/meho_backplane/operations/jsonflux_reducer.py)):

| Param | Default | Meaning |
|---|---|---|
| `row_threshold` | `50` | Materialize when the detected collection has **more than** this many rows. `0` forces materialization for every non-empty set (force / test mode). |
| `byte_threshold` | `4096` | Materialize when the serialized payload exceeds this many bytes, even if under `row_threshold`. |
| `sample_size` | `5` | Rows surfaced inline on the `ResultHandle.sample_rows` preview. The Markdown summary lists catalogued fields. `0` returns no sample. |
| `ttl_seconds` | `3600` | Lifetime stamped onto `ResultHandle.ttl_seconds` for the backing store. |
| `sample_byte_budget` | settings `jsonflux_sample_byte_budget` (default `4096`) | Upper bound, in serialized JSON bytes, on the inline sample (#134). A head preview drops tail rows; a tail preview drops its oldest selected rows. If the selected single row still exceeds the budget, the preview is omitted without changing any captured value. Resolved lazily from settings when the constructor arg is `None`. |

All are keyword-only. The threshold defaults match v0.1-spec §4 (50 rows /
4 KB). Empty collections never materialize — a 0-row handle carries no
information a pass-through doesn't.

### Captured-result admission bounds

Before threshold serialization, a detected collection causes the reducer to
walk the complete captured payload with bounded work:
`RESULT_REDUCTION_MAX_DECODED_BYTES` (default `67108864`), `RESULT_REDUCTION_MAX_DEPTH` (default
`64`), and `RESULT_REDUCTION_MAX_NODES` (default `2000000`). The accounting
is for catalog work (UTF-8 keys and strings plus JSON scalar/container work),
not a claim about transport or heap limits. Cycles, non-JSON values, invalid
UTF-8 strings, and any breached bound return an unprofiled handle with empty
schema properties and `drill_in.reason=admission_limit_exceeded`; rejected
graphs are neither serialized nor spilled. The `64` depth limit intentionally
does not inherit the vendored analyzer's `32`-level limit, because the catalog
does not use that analyzer. For integers, the guard also rejects a conservative
decimal-digit estimate over Python's active integer-to-string conversion cap,
before an encoder can raise while measuring the payload.

### The inline sample is serialized once (#134)

The reducer carries the bounded preview in **exactly one** place:
`ResultHandle.sample_rows`. The compact `summary` dict it returns
alongside the handle (mapped to `OperationResult.result`) reports the
preview count (`sample_rows_returned`) and its serialized size
(`sample_bytes`) but does **not** duplicate the rows. Previously the same
`sample_rows` list was placed into *both* the handle and the summary's
`sample` key, so a reduced `call_operation` envelope shipped two
byte-identical copies of a large preview — measured at 91.7 % of a
277 KB envelope for a 23-row object-heavy list op — overflowing the MCP
result token ceiling even though the `result_query` handle worked.

The preview is bounded by serialized bytes (`sample_byte_budget`), not
only by `sample_size` rows: a head preview drops tail rows, while a
chronological tail preview drops its oldest selected rows to retain the
newest lines. An oversized selected row is omitted with a summary note rather
than clipped. The `handle.sample_rows` audit hoist
(`sample_rows_returned`) and the connector e2e assertions that read
`handle.sample_rows` are unchanged; the full set is untouched and stays
reachable via the spill + `result_query`.

### `fetch_more` envelope (G0.15-T8, #1219)

Every `ResultHandle` the adapter mints carries a `fetch_more` envelope
so an agent reading the response can answer *"how do I get the next
slice"* from the response itself — without a discovery dance across
MCP tools / resource URIs / REST routes / CLI verbs. The shape is
documentation-as-data, matching the established precedents:
`ConnectorRegistration.next_step` (G0.13-T3 #1153),
`/ready.features` (G0.14-T7 #1186),
`/retrieve/usage.counted_surfaces` — every reduced response teaches
the agent how to act on it next.

`FetchMore` (defined in
[`connectors/schemas.py`](../../backend/src/meho_backplane/connectors/schemas.py))
has two independent branches; both are always present so consumers
parse one shape regardless of source.

**`drill_in: FetchMoreDrillIn`** — *"can the agent fetch more rows
from the handle directly?"* `available=True` when the reducer spilled
the full materialized set to the `ResultHandleStore` (G0.20-T7 #1507):
the branch then names the `result_query` MCP tool (`mcp_tool`), a
ready-to-adapt `example_call` carrying the handle id + a first-page
`{offset, limit}`, and the handle's `expires_at` (the spill TTL). When
the spill was skipped — the reduce ran outside a tenant-scoped dispatch
— or the store was unreachable, `available=False` and `rationale`
points at the narrower-params / native-pagination workaround; since
#1629 the branch additionally carries a machine-readable `reason`
naming which no-spill branch fired — `no_tenant_context` (no usable
`tenant_id` / `operator_sub` pair in the reducer context, so the spill
could not be keyed) or `result_store_unavailable` (the Valkey-backed
store did not persist the rows: unreachable, write rejected, or
disabled). `admission_limit_exceeded` names a separate early bounded
no-spill result. `reason` is `None` on the `available=True` branch. The
tenant-context and store-unavailable spill skips log a structured
`jsonflux_spill_skipped` warning carrying the same reason plus `op_id` /
`handle_id`, so those responses are diagnosable from logs as well as from
the envelope (see
[`docs/codebase/result-spill.md`](../codebase/result-spill.md) for the
triage runbook). The spill
+ read-back are described under *"Read-back: the `ResultHandleStore`"*
below; the `mcp_resource_uri` field stays `None` in the current
tool-only surface. `rationale` always carries the operator/agent-facing
prose explaining the current state — on the `available=True` branch it
names both the `result_query` MCP tool and the `POST /api/v1/operations/
result-query` REST route (#3179), so a consumer that received the handle
over either transport learns how to page it; the structured `mcp_tool`
field stays MCP-only (the REST route lives in the prose, not a new field).

**`native_pagination: FetchMoreNativePagination`** — *"what params
let the underlying op return the next slice?"* When the op
registered a `PaginationHint` (next paragraph), `available=True`
and `params` / `example_next_call` are populated verbatim from the
hint. When no hint exists, `available=False` with the rationale
*"the underlying op did not register a `pagination_hint` in its
`llm_instructions`"* and a curated pointer to the registration
slot — useful for connector authors reading the response during
development.

The `pagination_hint` slot under `llm_instructions`. Connector
authors that ship pagination-aware ops attach a `PaginationHint`
to the op's registration `llm_instructions` payload under the
`pagination_hint` key:

```python
register_typed_operation(
    op_id="vault.kv.list.bulk",
    ...,
    llm_instructions={
        "pagination_hint": {
            "params": {"path": "directory prefix to list"},
            "example_next_call": {
                "op_id": "vault.kv.list.bulk",
                "params": {"path": "/secret/team-a/"},
            },
        },
        # ...other llm_instructions slots...
    },
)
```

Reading from `llm_instructions` (rather than adding a new
`endpoint_descriptor` column) keeps the contract additive — no DB
migration, no `EndpointDescriptor` schema change.

`_dispatch.descriptor_hints._pagination_hint_from_descriptor(descriptor)` extracts
the raw dict from `descriptor.llm_instructions["pagination_hint"]`
and threads it through `reducer_context["pagination_hint"]` (see
`_dispatch.reduce_answer._reduce_or_error`). The reducer's
`_resolve_pagination_hint` coerces the context value to a
`PaginationHint` instance (accepting both already-validated
`PaginationHint` instances and plain dicts the dispatcher reads
from JSON-deserialised descriptors); a `ValidationError` on a
malformed dict is **caught**, a warning is logged, and the reducer
falls back to `native_pagination.available=False` with the same
"no hint" rationale — so a connector author shipping a broken
hint doesn't break the operator's read at runtime. Returning a
plain dict from the dispatcher helper keeps the dispatcher layer
free of a Pydantic-import dependency on the connectors schema;
the reducer owns the validation boundary.

### Read-back: the `ResultHandleStore` (G0.20-T7, #1507)

The inline `sample` is a bounded preview; the **full** normalized set is
spilled so an agent that needs rows beyond the sample can read it back. The
reducer admits the complete detected payload before it serializes or profiles
it, then persists the full normalized row list to
[`ResultHandleStore`](../../backend/src/meho_backplane/connectors/result_handle_store.py),
a thin wrapper over the broadcast Valkey client:

```
KEY:   meho:reshandle:{tenant_id}:{handle_id}
       (meho:reshandle:v2:{tenant_id}:{handle_id} on the dedicated store, #3639)
VALUE: JSON {operator_sub, op_id, rows, total_rows, stored_rows, created_at,
             captured_rows, storage_coverage, source_coverage, metadata,
             record_kind, document}
TTL:   the handle's ttl_seconds (server-enforced)
```

`record_kind` is `rows` or `document` (#3633). On a rows record,
`document` holds the top-level fields kept with the rows, or is null.
One record is also capped at `RESULT_HANDLE_MAX_RECORD_BYTES`
(default 16 MiB): the store keeps the longest run of rows from the start
that fits, never a gap, and sets `storage_coverage` to `complete` or
`partial`.

The store is bounded on both axes by construction: Valkey enforces the
TTL server-side (no sweeper, a crashed process leaves no orphaned key),
and the row count is capped at `RESULT_HANDLE_MAX_SPILL_ROWS` (default
10000) so one pathological op cannot blow the per-key value size — the
handle records both `stored_rows` and the true `total_rows` so a reader
learns when the tail was capped. The dispatcher threads `tenant_id` +
`operator_sub` into `reducer_context`; a reduce with neither (a
non-dispatch call) skips the spill, and a Valkey error is swallowed
(`spill` returns `False`) — a read never fails because the spill backend
is unreachable. The two spill-path skip shapes surface in the response as
`drill_in.available=false` with the matching `reason`
(`no_tenant_context` / `result_store_unavailable`) and log a
`jsonflux_spill_skipped` warning. `admission_limit_exceeded` instead names
the separate early bounded no-spill result; the store-level failure additionally
logs `result_handle_spill_failed` with the underlying error.

The read surface is dual — MCP and REST share one windowed-read core
([`operations/result_query.py`](../../backend/src/meho_backplane/operations/result_query.py),
`read_result_window`), so the two transports cannot drift on scoping or
not-found semantics (#3179). The `result_query` MCP meta-tool
([`mcp/tools/result_query.py`](../../backend/src/meho_backplane/mcp/tools/result_query.py))
and the REST route `POST /api/v1/operations/result-query`
([`api/v1/operations.py`](../../backend/src/meho_backplane/api/v1/operations.py))
both wrap it: `result_query(handle_id, offset, limit)` returns the
requested window plus `total_rows` / `stored_rows` / `truncated`. The
tenant comes from the operator's JWT (never the arguments) and the
spilling operator's `sub` is checked, so a cross-tenant or cross-operator
read is an indistinguishable `handle_not_found` miss — surfaced as the
recoverable `-32602` taxonomy over MCP and as a `404` with
`reason=handle_not_found` over REST. Before #3179 the read-back was
MCP-only: a REST consumer that received a handle off `POST /api/v1/
operations/call` was at a dead end. This is the design first drafted as
the `HandleStore` in G3.1-T4 (#304, closed-superseded), revived and
narrowed to the reduce-time spill case.

### Query surface (#3366)

Paging alone forces an agent that needs "the one CVE row" or "counts by
project" to pull the whole set into context and filter client-side — the
opposite of what the handle exists for. `result_query` therefore has a
second mode alongside paging: `run_result_query` reads the **full**
authorized set back (`ResultHandleStore.fetch_rows`), registers it in a
fresh hardened `QueryEngine` under the table name `result`, and runs one
**bounded, compiled `SELECT`** shaped by a structured `query` argument —
filter predicates (≤10; `=, !=, <, <=, >, >=, IN, IS NULL`), `select`
projection, `group_by` (≤4), aggregates (`COUNT/SUM/MIN/MAX/AVG`),
`order_by` (≤4), and `limit`. The MCP `inputSchema` and the REST
`ResultQueryBody` gain the same optional `query` object in lockstep;
paging (`handle_id`/`offset`/`limit`) is unchanged and backward-compatible.

**Why a compiled contract, not raw SQL.** The contract compiler
([`jsonflux/query/contract.py`](../../backend/src/meho_backplane/jsonflux/query/contract.py))
turns the typed grammar into exactly one parameterized read-only `SELECT`
over the single registered table. Every referenced field is checked
against the handle's result field catalog, built from every stored row
(unknown field → rejected, Kubernetes field-selector style; a field the
catalog cannot query is rejected in predicates but can still be returned
with `select`). Caller field names never reach the SQL: each resolves to
a generated column name, and flat results are copied from the raw stored
rows (see [`docs/codebase/result-spill.md`](../codebase/result-spill.md));
operators and aggregate functions are fixed
allow-lists; caller values bind as DuckDB prepared-statement parameters,
never string-interpolated. The unsafe forms are simply **not
expressible** — there is no `sql=` argument on any transport. This is a
stronger property than sanitizing a caller SQL string, because of how
DuckDB behaves: a `:memory:` database
cannot be opened `read_only` (raises `CatalogException`); with
`enable_external_access=false` an in-memory `CREATE TABLE … AS SELECT`
still succeeds; and `execute("A; B")` silently runs both statements — so
a raw-SQL contract would force MEHO to build and maintain a SQL parser to
close holes that compiling from a fixed template avoids by construction
(the negative anchor is MotherDuck's
[`mcp-server-motherduck`](https://github.com/motherduckdb/mcp-server-motherduck):
read-only alone is not sufficient).

**Bounds.** Output rows are capped at `RESULT_QUERY_MAX_OUTPUT_ROWS`
(default 500) with an explicit `truncated` flag (grouped results capped
identically); the serialized output is capped at
`RESULT_QUERY_MAX_OUTPUT_BYTES` (default 256 KB) **after** the row cap
with an actionable over-budget error; and the whole read (store fetch,
decode, compile, `SELECT`, encode) runs under a
`RESULT_QUERY_TIMEOUT_SECONDS` (default 10) wall-time budget — the same
budget bounds paging and `path` reads. DuckDB exposes no native Python
query timeout, so the core runs the decode and the query as one job on a
dedicated worker pool and calls `conn.interrupt()` on
expiry (raising `InterruptException`; see the
[DuckDB Python API](https://duckdb.org/docs/current/clients/python/reference/index.html)).
The engine's `max_memory` / `threads` ceilings (set in the sandbox above)
bound it further.

**Coverage.** Because the spill is capped at
`RESULT_HANDLE_MAX_SPILL_ROWS`, a query may run over a subset. Every
result carries `coverage`: `complete` when `stored_rows == total_rows`,
else `partial` plus a `coverage_note` — so a `COUNT` over a capped spill
is labelled as covering the stored subset only, never presented as a
whole-inventory total.

### Document records and `path` reads (#3633)

A large payload with no single list (a detail object with several lists,
a dict of scalars, or a scalar root) is kept **whole** as a document
record. The inline summary is only an outline: `result_record:
"document"`, `root_type`, `document_bytes`, and the top-level field names
and kinds. The caller reads parts of it with `result_query` and
`query={"path": "<JSON Pointer>"}`, resolved by
[`jsonflux/query/json_pointer.py`](../../backend/src/meho_backplane/jsonflux/query/json_pointer.py)
under RFC 6901 rules: `""` is the whole document, `~1` means `/` and
`~0` means `~`, an array index has no leading zero, and `-` never
resolves. A `path` read never touches SQL, so it cannot be combined with
`filter`, `select`, or the other query fields. An array value pages with
`offset` / `limit`; any other value comes back whole. A rows handle also
answers `path` reads for the top-level fields the store kept with the
rows: the scalars its summary left out, the objects a `result_objects`
hint names, and every object or list beside the rows (#5139). The store
drops these fields only when they leave no room for the first row; the
drill-in rationale says which case applies. The full rules are in
[`docs/codebase/result-spill.md`](../codebase/result-spill.md#document-records-and-path-reads-3633).

### Completed-operation receipt (`audit_id`, #3636)

`OperationResult.audit_id` is set only after the dispatch audit row
commits; null means no receipt. When the handler finished but the
reducer failed, the result stays `status="ok"` with no `result`, no
`handle`, `delivery="unavailable"`, `extras.retry=false`, and a
remediation that says not to run the operation again. The reducer's
failure never turns a completed operation into `connector_error`. If the
audit row itself does not commit, the call is not `ok`: it returns
`audit_commit_failed` with `extras.execution_outcome="uncertain"`,
`extras.retry=false`, and no `audit_id`. This holds for reads and writes. A reduced result carries both the
`handle` (how to read the rows) and the `audit_id` (proof the call ran).
See [`docs/codebase/mcp.md`](../codebase/mcp.md#response-wire-ceiling-3641)
for `delivery`.

### Sample ordering — head vs tail (G0.19-T1, #1479)

The inline `sample` is the first `sample_size` captured rows **by default**.
That is correct for
order-agnostic sets — a Vault key list, a topology row set — where
neither end is more salient.

It is *wrong* for a chronologically-ordered collection. `k8s.logs`
returns its `lines` oldest-first (kubectl/k8s API order), so a head preview
surfaces the **oldest** five lines — typically health-probe noise — when a
log-triage reader wants the **most-recent** five.

Connectors whose op returns an oldest-first collection declare a
`result_ordering` hint under `llm_instructions`:

```python
register_typed_operation(
    op_id="k8s.logs",
    ...,
    llm_instructions={
        "result_ordering": {"sample": "tail"},
        # ...other llm_instructions slots...
    },
)
```

`_dispatch.descriptor_hints._result_ordering_from_descriptor(descriptor)` lifts the raw
dict from `descriptor.llm_instructions["result_ordering"]` and threads it
through `reducer_context["result_ordering"]` — the exact sibling of the
`pagination_hint` path. The module function `_sample_from_tail` in
`jsonflux_reducer.py` reads it; on
`{"sample": "tail"}` the reducer takes the raw chronological tail slice,
which reads like the bottom of a `kubectl logs` window. A
missing / malformed / any-other value keeps the head-first default —
the hint is purely additive, so an op without it is unchanged. A
non-dict value is logged once (actionable for the connector author) and
treated as "no tail ordering" rather than raised, matching the
never-raise discipline the pagination-hint path follows.

### Preserved scalar siblings — `result_scalars` (#3084)

The reduced summary replaces the **whole** payload. For a bare list that
is lossless, but many vendor objects carry poll-relevant scalars *next
to* the collection that reduces — the VCF Installer's `Validation` is
`{id, description, executionStatus, resultStatus, validationChecks: […]}`,
and its `SddcTask` is `{id, name, status, …, sddcSubTasks: […]}`. Before
#3084 an over-threshold `validationChecks` reduction swallowed the
top-level scalars, so a governed `installer.sddc.spec.validate` returned
a summary without the validation `id` — the submit → poll loop could not
be driven through the governed surface alone. (The VCF Installer
connector ships in evoila's enterprise pack, not in this repository; the
hint works the same for every connector.)

Connectors whose op returns such a shape declare a `result_scalars`
hint under `llm_instructions`:

```python
register_typed_operation(
    op_id="installer.sddc.spec.validate",
    ...,
    llm_instructions={
        "result_scalars": {
            "keys": ["id", "description", "executionStatus", "resultStatus"],
        },
        # ...other llm_instructions slots...
    },
)
```

`_dispatch.descriptor_hints._result_scalars_from_descriptor(descriptor)` lifts the raw
dict from `descriptor.llm_instructions["result_scalars"]` and threads it
through `reducer_context["result_scalars"]` — the exact sibling of the
`pagination_hint` / `result_ordering` paths. The reducer's
`_preserved_scalars` copies each listed key's value from the dict payload
onto the inline summary *before* the reduction bookkeeping is written, so
the reduced result reads
`{id, executionStatus, …, row_count, total, sample_rows_returned,
sample_bytes, source_key}` — identity first, bookkeeping after. The
collection itself still reduces with the full handle + drill-in contract.

Skips (never raises, matching the sibling hints' discipline): a malformed
hint (non-dict, or `keys` not a list of strings) is logged and ignored
wholesale; a non-dict payload has no scalar siblings; the collection key
itself is skipped (already represented as `source_key`); a key absent
from the payload is skipped silently; a reserved bookkeeping key
(`row_count` / `total` / `sample_rows_returned` / `sample_bytes` /
`source_key`) is skipped with a warning — the reduction contract can
never be shadowed by a vendor field; and a non-scalar value (nested
dict / list) is skipped with a warning — copying an unbounded vendor
object inline would defeat the reduction the hint rides on. `None`
values are preserved (shape stability across poll states).

A connector can also name fields that every summary of its product keeps
whole, for a list, a document and an answer over the admission limit
(`operations/required_fields.py`). The dispatcher passes the names to the
reducer under `required_fields`. They are not in `llm_instructions`, so the
operation detail does not show them and an admin's edit does not remove
them. Keycloak uses it for `managed_realm` while `KEYCLOAK_ANSWER_REALM` is
on.

Since #3633 the hint is no longer the only way. Without a hint, a
non-credential op keeps its scalar siblings by default (bounded to 32
keys and 1 KB of JSON text in total, and no single value over 512 bytes;
anything that does not fit is counted under `omitted_scalar_count`). The
budget stays well under the 4 KB reduction threshold, so the inline
summary is always smaller than the response it replaces. A value that did
not fit is stored with the rows, and `result_query` reads it back with
`query={"path": "/<field name>"}`; the handle's drill-in rationale names
that read when the count is above zero and the store kept the value. A
value that leaves no room for the rows under the per-record cap is
dropped, the rows are still stored, and the rationale says the value is
not retrievable. With a hint, the listed keys are kept on top of
the default copy, outside that budget, but inside the 4,096-byte limit
of the whole inline summary (#5139, next sections): a hinted value that
would push the summary over moves out like any other, is counted under
`omitted_scalar_count`, and is stored with the rows. Credential-class ops
(`credential_read` / `credential_mint` / `credential_write` /
`credential_use`) get no
default copy: for them the hint is still the only path, so a secret-shaped
scalar is never copied by accident. The registry sweep in
`tests/cross/test_operations_jsonflux_conformance.py` fails the build when a
typed "one list + scalars" op would drop a scalar on reduction.

### Bounded object identity — `result_objects` (#3425)

Some set-shaped responses carry one useful nested identity object beside the
collection. `net.tls_inspect`, for example, returns a leaf alias beside its
presented `chain[]`: a multi-certificate response can exceed the 4 KiB JSONFlux
threshold because of public PEM material even though it contains only a few
certificates. Reducing the chain must keep the operator's handshake verdict
and enough leaf identity to decide whether to retrieve the PEM, without
silently inlining the PEM again.

An operation can opt into a direct, bounded projection:

```python
llm_instructions={
    "result_objects": {
        "objects": {
            "leaf": ["subject", "san", "fingerprint_sha256"],
        },
    },
}
```

The dispatcher forwards the raw hint to the reducer. The reducer copies only
the named direct fields from named top-level objects; scalar values and short
scalar lists are eligible, nested objects are not. It accepts at most eight
objects with eight fields each and a 4096-byte aggregate projection budget.
Each string (including a list item) is bounded to 1024 bytes. A normal
identity value within that bound stays verbatim; an exceptional value is
returned as its bounded prefix and named in `result_object_truncations`, so a
caller knows to retrieve the complete value from the handle spill when that
object is an alias of the spilled collection (as the TLS leaf is). This is an
additive generic facility: the hint only chooses which inline fields of the
named objects ride in the summary, and the full collection remains
retrievable through `result_query`.

### Parts next to the rows are kept by default (#5139)

An answer often carries objects and lists next to its rows: `assumptions`,
`inputs`, `totals`, `unknowns`, a task's `errors`. Without them the rows can be
read wrongly. So, with no hint, the reducer stores every top-level object or
list next to the rows (a "part") whole with the rows. `result_query` with
`query={"path": "/<part>"}` returns it, and a list part pages with `offset` /
`limit`. Whole parts are also copied into the inline summary, in answer order,
while the summary stays under 4,096 bytes. A part is never cut. The parts left
out are named in `parts_not_inline` (with `parts_not_inline_count` when the
names list itself is cut), and `parts_note` names the `path` read. When the
store must drop the parts to keep the rows (its per-record size cap), the note
says they cannot be read. The 4,096 bytes are one budget for the whole summary:
the reducer's own keys, the scalars (hinted or not), the `result_objects`
projection, the digest, the parts, the names and the notes. The fit runs before
the spill (`_plan_inline` → `_fit_inline`): the notes get room for their longer
text, and when the names and the note still leave no room, the largest value
moves out, is stored with the rows, and the parts are placed again in the room
it left. A scalar that moves out is counted under `omitted_scalar_count`. An
object or list that moves out (a digest list such as `failed`, or the projection
of a `result_objects` object) is named in `parts_not_inline`, and the `path`
read returns it whole; a moved projection also drops its
`result_object_truncations` entry, since nothing of it is cut any more. Only the
reducer's own keys never move. Credential-class ops keep the old rule: no part is
copied or stored without their own hint. The registry sweep in
`tests/cross/test_operations_jsonflux_conformance.py` reduces a large sample for every
typed and multi-step op whose declared answer has rows plus parts and fails
when a part is lost.

For typed descriptors with an explicit response schema, a top-level array plus
one recognised Boolean outcome field (`handshake`, `reachable`, `success`, `ok`,
or `healthy`) or two or more named outcome fields (`handshake`, `reachable`, `reason`,
`success`, `ok`, `healthy`, `status`, `state`, `resultStatus`, or
`executionStatus`) is a verdict-plus-collection result. Every such outcome
field must appear in `result_scalars.keys`; the registry conformance test runs
the complete typed registrar set and rejects omissions. A lone `status` does
not qualify because it can describe an opaque vendor state rather than an
outcome. `result_objects` does not persist arbitrary sibling objects: a full
bounded value is available through `result_query` only if that object aliases
the collection that was spilled, as `leaf` aliases `chain[0]` for TLS.

For the wire shape of `fetch_more` on a serialized `ResultHandle`,
see [`operations-substrate.md` § `ResultHandle` shape](operations-substrate.md#resulthandle-shape-future-facing).

For how the dispatcher invokes the reducer (the `try/except` wrap that
keeps a completed operation `ok` when the reducer fails, with
`delivery="unavailable"` and the audit row still written, and the
`ResultHandle` shape), see
[`operations-substrate.md` §JSONFlux integration](operations-substrate.md#jsonflux-integration).

## Upstream-sync runbook

How to pull future MEHO.X jsonflux changes into the vendored copy. The
pin this runbook syncs *from* is recorded in
[Source provenance](#source-provenance): **`fc82cf93`**.

1. **Find new commits since the pin.** In the attached MEHO.X checkout:

   ```bash
   git -C /path/to/MEHO.X fetch origin
   git -C /path/to/MEHO.X \
     log --oneline fc82cf93..origin/main -- meho_app/jsonflux/
   ```

   Empty output → nothing to sync; stop here. Otherwise each line is a
   commit to apply, oldest first.

2. **List the full file-level history** (sanity-check which files moved,
   and catch any *new* files MEHO.X added that need a fresh SPDX header):

   ```bash
   git -C /path/to/MEHO.X \
     log --oneline --stat fc82cf93..origin/main -- meho_app/jsonflux/
   ```

3. **Apply each new commit** to `backend/src/meho_backplane/jsonflux/`.
   Cherry-pick is rarely clean across the two repos (different roots,
   different SPDX headers), so the reliable path is per-file diff-and-apply:

   ```bash
   # For each changed file, diff the MEHO.X range and apply by hand or
   # via `git apply --3way` after rewriting the path prefix:
   git -C /path/to/MEHO.X \
     diff fc82cf93..origin/main -- meho_app/jsonflux/query/engine.py
   ```

   **Re-apply the Apache-2.0 SPDX header to any new file** MEHO.X added
   (MEHO.X ships `AGPL-3.0-only`; this repo must carry — see
   [License](#license)):

   ```python
   # SPDX-License-Identifier: Apache-2.0
   # Copyright (c) 2026 evoila Group
   ```

   Never copy a MEHO.X `AGPL-3.0-only` header through unchanged.

4. **Re-run the type + lint gates** against the vendored tree:

   ```bash
   cd backend
   uv run mypy src/meho_backplane/jsonflux/
   uv run ruff check src/meho_backplane/jsonflux/
   uv run ruff format --check src/meho_backplane/jsonflux/
   ```

   New lint exceptions → update the per-file ignore blocks in
   [`backend/pyproject.toml`](../../backend/pyproject.toml) (the
   `[tool.ruff.lint.per-file-ignores]` block keyed under
   `src/meho_backplane/jsonflux/*`, and the
   `[[tool.mypy.overrides]]` block for `meho_backplane.jsonflux.*`). The
   existing carveouts document *why* each rule is suppressed; extend, do
   not blanket-ignore.

5. **Run the test suite** — both the adapter tests and any force-mode
   handle tests that assert real materialization shape:

   ```bash
   cd backend
   uv run pytest tests/
   ```

   The reducer adapter
   ([`jsonflux_reducer.py`](../../backend/src/meho_backplane/operations/jsonflux_reducer.py))
   does its own collection detection and does not call `register()`. A
   change to the engine's hardening (`_harden_connection`) or to how
   `result_query` uses `engine.conn` does matter: re-run the result-query
   tests.

6. **Update the pin and commit.** Bump the `fc82cf93` SHA to the new
   MEHO.X SHA in **three** places, then commit:

   - the [Source provenance](#source-provenance) section of this doc,
   - the [`NOTICE`](../../NOTICE) attribution entry,
   - the comment in
     [`backend/pyproject.toml`](../../backend/pyproject.toml) per-file
     ignore block (`# Vendored JSONFlux tree (#752, ... at fc82cf93)`).

   The Initiative #750 body carries the canonical source-pin field — note
   the new SHA there too if the Initiative is still open.

### Validation against current MEHO.X HEAD

Steps 1–2 were run against MEHO.X `main` HEAD at vendor time. As of this
doc, `git log fc82cf93..origin/main -- meho_app/jsonflux/` returns **no
commits** — `fc82cf93` is still the latest commit touching the jsonflux
tree, so there is nothing to sync. The vendored copy is current.

## Reverse-sync runbook

When a fix lands in `evoila/meho`'s vendored tree that should also flow
back to MEHO.X (and possibly upstream `ikaric/jsonflux`), the policy is
**document the chain, don't enforce it** — this is in-scope to write down,
out-of-scope to automate.

1. **Extract the diff** for the fix, scoped to the vendored tree:

   ```bash
   git -C /path/to/evoila/meho \
     format-patch -1 <fix-sha> -- backend/src/meho_backplane/jsonflux/
   ```

2. **Rewrite the path prefix** from
   `backend/src/meho_backplane/jsonflux/` to MEHO.X's
   `meho_app/jsonflux/`, and **swap the SPDX header back** to MEHO.X's
   license (`AGPL-3.0-only`) on any new file — the inverse of the
   upstream-sync header rewrite. Do **not** carry the Apache-2.0 header
   into MEHO.X.

3. **Open the fix as a PR on MEHO.X** (the MEHO.X repository), crediting
   the chain on the commit so authorship survives the round-trip:

   ```
   Co-Authored-By: <original MEHO.X / ikaric author> <email>
   Co-Authored-By: <evoila/meho fix author> <email>
   ```

   The original MEHO.X author (resolve via
   `git -C /path/to/MEHO.X log -- meho_app/jsonflux/<file>`) is credited
   so the fork→upstream→fork loop keeps a continuous attribution chain. If
   the fix is also relevant to `ikaric/jsonflux` upstream, the same
   `Co-Authored-By` chain applies to that PR.

4. **Note the back-port in this repo.** Once the MEHO.X PR merges, the
   vendored copy and MEHO.X are back in step — a subsequent upstream-sync
   (above) will see the back-ported commit as already-applied; skip it to
   avoid a no-op double-apply.

## References

- T1 ADR (license decision): [`docs/decisions/jsonflux-license.md`](../decisions/jsonflux-license.md)
- Dispatcher integration + `Reducer` Protocol + `ResultHandle` shape:
  [`operations-substrate.md` §JSONFlux integration](operations-substrate.md#jsonflux-integration)
- Reducer adapter: [`backend/src/meho_backplane/operations/jsonflux_reducer.py`](../../backend/src/meho_backplane/operations/jsonflux_reducer.py)
- Vendored tree: [`backend/src/meho_backplane/jsonflux/`](../../backend/src/meho_backplane/jsonflux/)
- Attribution: repo-root [`NOTICE`](../../NOTICE)
- Parent Initiative [#750](https://github.com/evoila/meho/issues/750) —
  §"Why the import policy needs a ticket" (the divergence catalog source).
- Upstream origin (provenance only): `github.com/ikaric/jsonflux`
  (single commit `da85962`, MIT).
- v0.1-spec §"JSONFlux / result handles" L294-311 (the original
  design spec; internal).
