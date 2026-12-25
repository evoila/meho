# Hand-written and imported connectors are kept apart

> **Status: proposed, waiting for the product owner's yes.** This page is the
> decision and its design. No code changes with it. Each part says what MEHO
> does today and what is still to build. When the page and the code differ on
> "today", the code is right.
>
> The steps a person takes for an import: [import-wizard.md](import-wizard.md).
> How an imported operation is stored and run:
> [spec-ingestion.md](../codebase/spec-ingestion.md).

## The decision

1. A **hand-written** connector holds only operations written in code (`typed`
   and `composite` rows). An **imported** connector holds only operations from
   an API file (`ingested` rows). They never share a connector id.
2. A multi-step operation declares each step in code, with the nine
   attributes. Its risk level and its approval card need no imported row.
3. MEHO refuses an import under the id of a hand-written connector, on every
   way in.
4. An install that mixes the two today gets one release of warning and one
   action that moves its rows. No risk level goes down in the move.

Both kinds stay first-class. They use the same table, the same calls, the same
policy and the same audit. Only the shared id goes.

**Why.** The code of a hand-written connector was reviewed and tested. An
imported operation runs none of the checks of that code, but it uses the same
sign-in. When both share an id, nobody can see which promise holds for an
operation. A multi-step operation also gets a different risk level on two
installs, because one of them imported a file and the other did not.

## What is true today

| Fact | Where |
|---|---|
| A connector class says whether imported operations may run on it. The default is no. | `Connector.accepts_ingested_operations` (`connectors/base.py`) |
| Four hand-written classes of the public image say yes: Argo CD, GitHub, Harbor and Hetzner Robot. A connector package can say yes for its own classes. | the `connector.py` of each |
| An import under a class that says no is refused before any row is written. | `assert_ingest_target_accepts` (`operations/_ingested_owner.py`) |
| A call of an imported operation is refused when its target resolves to a class that says no (`ingested_ops_not_accepted`). | the same file |
| An operation written in code never runs through an imported row. | [composite-ingested-dispatch-invariant.md](../codebase/composite-ingested-dispatch-invariant.md) |
| A multi-step operation declares its steps as a list of operation ids, with no attributes. | `register_governed_subops` (`operations/governed_subops.py`) |
| Before a call runs, the stored row of a step gives its level. A step with no row counts as `destructive`, and in a connector package as at least `dangerous` (`step_row_missing_in_package`). | `_step_answer` (`policy/level.py`) |

So the refusals exist. What is missing is the declaration of the steps, the
rule for the classes that say yes, and the move.

## 1. A step declares its attributes in code

The step list takes one record per step in place of a bare operation id:

```python
Step(
    op_id="POST:/items/{id}/restart",
    safety_level="dangerous",
    facts=OperationFacts(effect="change", interrupts_service=True, ...),  # all nine
)
```

- **One record, four readers.** These read the same record, never the stored
  row: the level in force (`policy/level.py`), the step check of the preview
  (`operations/_preview_steps.py`), the check whether a Reader may call the
  operation (`operations/role_floors.py`), and the step gate at run time
  (`enforce_subop_policy`).
- **The level.** `lowest_level(facts)` gives the lowest level the attributes
  allow. A step declared below it stops the start of MEHO, as for a typed
  operation. An Admin's stricter level for the step's operation id still counts.
- **Nothing declared.** A step that leaves out one attribute counts as
  `destructive`. The softer rule for packages goes when every package declares
  its steps.
- **The step gate compares.** When the handler asks the gate for a step that
  is not on the list, or with another level, the stricter one counts and MEHO
  logs the difference. A test in the package fails on it.
- **Secret hiding moves to the multi-step operation.** Today a mark such as
  "writes a credential" hangs on the operation id of the imported row, and it
  also hides the params in the stored approval request. With the new record,
  the `credential` attribute of the step gives the mark. The parent takes the
  strictest `credential` of its steps, so its own approval request hides the
  same params. This needs a test with a made-up secret in the request, the
  audit row and the log.

## 2. The refusal

The rule changes from "the class says no" to **"the class is hand-written"**:
every class that is not one of MEHO's two carriers for imported operations
(`shim_kind(cls)` is `none`). The flag is then no longer asked.

All ways in run `IngestionPipelineService.ingest`, so one check covers them:

| Way in | How it reaches the check |
|---|---|
| Console, CLI, REST | `POST /api/v1/connectors/ingest` |
| MCP | `meho_connector_ingest`, also with another tenant's id |
| Whole install | the same calls, with no tenant |
| Dry run and setup file | the same call; the check runs first |

A new import of a file whose rows are already mixed is refused too. The rows
stay as they are.

The text of the refusal:

> `ingested_ops_not_accepted`: connector `<id>` is hand-written, and MEHO does
> not import an API file under its id. Import the file as a connector of its
> own: open the import wizard and choose another implementation name, for
> example `<impl>-imported`.

The code and the shape of the answer (REST 422, MCP `-32602`) do not change.

## 3. How MEHO finds mixed rows

A row is mixed when its `source_kind` is `ingested` and the class registered
for its product, version and implementation is hand-written. One read answers
this for the whole install, and four places show it:

| Place | What it says | Who sees it |
|---|---|---|
| Start log | one warning per connector id, with the number of rows | the installer |
| Console banner | "These connectors mix hand-written and imported operations", with a link to the move | Admin; for install-wide rows, a platform admin |
| Connector list | a mark on the connector, in the console, CLI, REST and MCP | everyone who sees the connector |
| Upgrade row | what stops in the next release, and how to look before the upgrade | the installer |

An Admin sees only the rows of their own tenant and the install-wide ones. The
start log names connector ids and counts, never a tenant's name.

**Is there a check before an upgrade?** No. Nothing in MEHO lists rows for the
installer before a new version starts. So the warning must ship in the release
before the one that stops the rows.

## 4. "Move to its own connector"

One action of an Admin. It makes a new imported connector from the mixed rows
of one connector id, in the same scope (one tenant, or the whole install).

**It copies, then switches over.** The new rows are written in one
transaction, with one audit row. The old rows stay, switched off, until the
Admin deletes them. So the way back is to switch them on again.

| Part | What happens |
|---|---|
| Risk level | The new row gets the **level in force** of the old one, as its stored level. It never goes down, also when a rule of the hand-written connector had raised it. |
| Attributes | Copied. An empty one stays empty. |
| Overrides ("always needs approval", stricter level) | Copied to the new id. An override that turned approval **off** is not copied. The answer lists it. |
| Groups, texts, category, labels | Copied. |
| Confirm mark of a group | Copied only when a person gave it. A mark that came from a package is not. |
| On or off | A row stays on only when a person had confirmed its group. Every other row comes out off. |
| Marks and safety rules from the package's code | Not copied. They belong to the old id. What they decided is kept in the level. Fields they hid are listed for the Admin. |
| Sign-in | Not copied. The Admin chooses it, as in step 4 of the wizard. Until then no moved operation can run. |

**The setup file is not the way.** It carries groups and answers between two
installs, but every answer arrives as a proposal and every operation comes in
off ([connector-setup-file.md](../codebase/connector-setup-file.md)). Inside
one install that would lose the work of the person who confirmed it.

**Targets need a choice.** MEHO picks the connector from the target, by product
and version. After the move, a target of the product still resolves to the
hand-written connector, and a moved operation on it is refused
(`ingested_ops_not_accepted`). `preferred_impl_id` picks one implementation for
all calls on a target, so it cannot serve both. The recommended answer is **a
second target** for the imported connector: same address, its own
`preferred_impl_id`, its own credential. The move makes no target by itself,
because a target holds a credential. It lists the targets that need one.

**What names the old rows is listed, not rewritten.**

| What | How it names an operation | What the Admin gets |
|---|---|---|
| Standing grants | connector id, operation id, target id | Listed. A person makes a new grant. A grant is a person's yes for one exact operation and target, and MEHO does not transfer it. |
| Agent permissions and run approvals | operation id | Listed, same reason. |
| Waiting approval requests | connector id, operation id, target | They block the move. The Admin decides or withdraws them first. |
| Sensors | connector id, operation id, target | Listed, with a button that changes the sensor after the Admin has seen it. |
| Runbooks | operation id in a step | Listed. A runbook gets a new version. |
| Schedules | through the hosted agent and its connector list | Listed with the agent. |

`find_connector_users` (`operations/ingest/connector_users.py`) finds sensors,
runbooks, hosted agents, schedules, open approval requests and running
operations today. The grant tables are to be added. When one of these reads
fails, the move stops and changes nothing.

## 5. What goes in the release after the warning

- `accepts_ingested_operations` on the connector class. The four classes of the
  public image lose it too. Their rows are found and moved like any others.
- The kit name `register_connector_catalog`, and with it the catalog rows,
  profiles, safety rules and `attributes_overlay` that a package brings for
  imported rows.
- The marks a package declares for the id of an imported operation.
- The softer level of a package step with no stored row.

The connector kit is at 1.23. Taking a name away needs **2.0**. A package
author then must:

1. declare every step with its nine attributes (a new kit name; the kit has
   none for steps today);
2. delete the catalog file and the `register_connector_catalog` call;
3. write each imported operation the package still needs as a typed one;
4. widen the kit range of the package to 2.

A row that was not moved is then refused at the call. The text names the move.

## What this costs

- Between the two releases, MEHO supports both ways.
- A system that needs both connectors has two targets with two credentials.
- The safety rules of a package do not follow a moved row. Only the level and
  the person's answers do. A later correction of the package does not reach it.
- An install that jumps over the warning release sees the warning late: its
  mixed rows are refused at once. The upgrade row of the second release must
  say so.

## Open points

The design builds on the recommended answer of each.

| Point | Recommended answer |
|---|---|
| May a package ship rules for rows that a user imports? | No. An imported connector is always its own connector. |
| Do mixed rows get one release of warning? | Yes. |
| Does a moved row stay on? | Only when a person had confirmed its group. |
| A second target for the imported connector, or a call that names its connector? | A second target. The other way changes how every call finds its connector. |
| Do the four classes of the public image follow the same rule? | Yes, in the same release. Otherwise "hand-written" has two meanings. |

## The work that follows

Small is one pull request, medium is two or three, large is four or more. One
pull request has about 300 to 400 changed lines.

| Task | Size | Needs |
|---|---|---|
| 2. Steps declare their nine attributes; all four readers use them; secret hiding from the step | Medium | – |
| 3. The refusal for every hand-written class | Small | 5, so nobody who mixes today is stuck |
| 4. Find mixed rows and show them in the four places | Medium | – |
| 5. "Move to its own connector", with the list of what names the rows | Large | 4 |
| 6. The removal, and kit 2.0 | Medium | 2, 3 and 5, one release later; every package declares its steps first |

Task 2 comes first. A package that drops its imported rows before it would get
a higher level on almost every multi-step operation.
