# The import wizard

> **Status: a design, waiting for the product owner's yes.** This page says
> how a person brings an API file into MEHO and sets it up. Each part says
> what MEHO does today and what is still to build. When the page and the code
> differ on "today", the code is right.
>
> How the import works inside: [spec-ingestion.md](spec-ingestion.md).
> The policy it serves: section 9 of
> [the policy model](../decisions/2026-11-29-policy-model.md).

## The rule

An API file comes in through one flow, with one order of steps. **Every
operation stays off until a person has set it up.** Nothing in the file, no
language model, no HTTP verb and no other install can switch an operation on
or lower its risk level.

Only OpenAPI 3.0 and 3.1 files are in scope. (The CLI turns a local Swagger
2.0 file into OpenAPI 3 before the upload, as it does today.)

## What exists today

| Part | Where | What it does |
|---|---|---|
| REST import | `POST /api/v1/connectors/ingest` (`api/v1/connectors_ingest.py`) | Takes the file's content, an `https://` address, or the name of a catalog row. Has a dry run. Takes an optional setup file. |
| CLI import | `meho connector ingest` | Reads a local file and uploads its content, or sends an address or `--catalog`. `--setup-file` adds a setup file. |
| Console import | The "Ingest" window (`ui/routes/connectors/ingest_modal.py`) | A catalog row or `https://` addresses. **No file upload.** Has a dry run. |
| MCP import | `meho_connector_ingest` (`mcp/tools/connector_ingest.py`) | The same import. Refused for a service login. It takes no setup file. |
| Review | The console review drawer, `GET /api/v1/connectors/{id}/review` | Groups, operations, warnings. The REST and MCP reads also show proposals; the drawer does not yet. |
| Attributes | "Confirm as suggested", or explicit answers over REST and the CLI (`operations/ingest/group_attributes.py`) | A person confirms the nine attributes of a group. |
| Sign-in type | `operations/ingest/ingest_profile.py`, `ingest_auth_store.py` | Stores how the connector signs in, and the names of its secret fields. |
| Credential | The credential card (`ui/routes/connectors/credential.py`) | Stores a target's credential. |
| Connection test | "Test connection" (`ui/routes/connectors/connection_check.py`) | One harmless call to the target. |

Three facts that were open and are now checked:

- **The review drawer does not show the request or the response** of an
  operation. The review read leaves both out on purpose, to stay small. The
  page of one operation (Operations) shows the request only. So a person who
  sets up an operation today cannot see its response in the console.
- **No setting and no policy file can bring an API file in.** Only the REST
  route and the MCP tool start an import. The CLI and the console use the
  REST route. The catalog comes with the MEHO image and the connector
  packages. It only names files, and a person must still start the import.
- **A connector package can bring declared attributes**
  (`attributes_overlay` of its catalog row). When these name every operation
  of a group and match every stored answer, the group counts as confirmed by
  the package. Its operations are still off.

## The steps

The wizard is one flow on the server. The console is its main face. The CLI
and REST do the same steps in the same order. A person can stop after any
step and go on later: the state is on the stored rows, not in the browser.

| # | Step | What the person does | What MEHO stores | Today |
|---|---|---|---|---|
| 1 | Upload | Chooses the API file. May add a setup file from another MEHO. | Nothing yet. | REST and CLI. The console cannot upload. |
| 2 | Preview | Reads what would come in: new, changed and refused operations, deletes, warnings. | Nothing. The dry run does the full import and takes it back. | Yes |
| 3 | Connector id | Gives product, version and implementation. MEHO refuses the id of a hand-written connector. | The connector, its groups and its operations, all off. | Yes, without this refusal in every case |
| 4 | Sign-in | Chooses how the connector signs in. | The sign-in type and the names of its secret fields. Never a value. | Yes, as part of the import |
| 5 | Credential | Adds a target and its credential. | A path in the secret store. Never a value in MEHO's database. | Yes, on another page |
| 6 | Connection test | Presses "Test connection". | The result of the test. | Yes, on another page |
| 7 | Set up each operation | Reads the request and the response. Gives the answers of "What set up means". | The answers, who gave them, and when. | Per group. Request and response are not shown. |
| 8 | Switch on | Switches on operations that are set up. | The operation is on. | Yes, also before it is set up |

A failed connection test stops nothing. MEHO shows it next to the switch in
step 8, and the person decides.

### The setup file in step 1

A setup file holds the setup work of another MEHO
([connector-setup-file.md](../codebase/connector-setup-file.md)). It goes
next to the API file, never alone.

- MEHO first compares the SHA-256 checksum of each API file with the ones in
  the setup file. One difference refuses the whole import, and nothing is
  stored.
- The answers of the file come in as **proposals**. A proposal decides
  nothing. In step 7 it fills in the form, and a person still confirms.
- Every operation is off, also one that was on at the other MEHO. "Was on
  there" is only shown.
- An operation that differs from the one at the other MEHO gets no proposal,
  and MEHO names it with the reason.
- A stricter risk level or approval rule holds at once. A looser one is never
  taken: MEHO only lists it.
- It sets up a new connector only. MEHO refuses it when the connector id
  already has operations or groups, so it cannot touch a person's work.

Today the import and the proposals exist, over REST and the CLI, and the
review read shows them. The form in step 7 that shows a proposal, and the
button that confirms it, are still to build.

## The states of one operation

An operation has one state. Only a step of a person moves it forward.

```mermaid
stateDiagram-v2
    [*] --> Imported: steps 1 to 3
    [*] --> Proposed: steps 1 to 3 with a setup file
    Imported --> SetUp: step 7, a person confirms
    Proposed --> SetUp: step 7, a person confirms
    SetUp --> On: step 8, a person switches on
    On --> SetUp: a person switches off
    SetUp --> Imported: a new import changed the operation
    On --> Imported: a new import changed the operation
```

| State | How it is stored | Can it run? |
|---|---|---|
| Imported | `is_enabled` is false. Its group has no confirm mark, or its attributes are empty. | No |
| Proposed | As Imported, plus a row in `operation_setup_proposal`. | No |
| Set up | All required answers are stored, and its group has a confirm mark (`attributes_confirmed_by`, `attributes_confirmed_at`). | No |
| On | As Set up, and `is_enabled` is true. | Yes, as the policy says |

**What takes an operation back.** A new import that changes the method, the
path or the parameters, or that turns the operation into a delete, clears the
confirm mark and removes a proposal. **Still to build:** such an import also
switches the operation off. Today it stays on, and it waits for approval as
long as nobody has confirmed it.

**The gap today.** A person can switch on an operation that is not set up. It
then has the level `destructive`, so every call waits for an Admin. The
wizard closes this gap: the server refuses the switch, on every way in.

## What "set up" means

| Answer | Must a person give it? | Notes |
|---|---|---|
| The nine attributes: effect, credential, changes rights, caller address, cannot be undone, runs caller code, turns off a safeguard, interrupts a service, deletes | **Yes, all nine** | MEHO works out the risk level from them. `credential` and `caller_address` also have a floor from MEHO's own checks. The stricter answer wins. |
| Group | **Yes** | A language model may propose it. |
| Secret fields: which fields of the request or the response can hold a secret | **Yes. "None" is an answer. Empty is not.** | Still to build. Today MEHO finds secret fields by their names and shapes only. |
| Description | **Only when the API file has none** | The search for agents reads it. |
| Text for agents (`llm_instructions`) | No | |
| Category and labels | No | Policy rules can read them. So a proposed category decides nothing until a person confirms it. |
| Stricter risk level, "always needs approval" | No | Can only make the operation stricter. |

For the connector as a whole, a person must give the sign-in type. "No
sign-in" is an answer.

## Who does what

This is the design. **Today** a service login is refused for the import, the
edits, and the switches (`operations/ingest/person_only.py`), a person's
switch runs at once on every way in, and an agent cannot store a draft.

| Action | Person | Agent |
|---|---|---|
| Start an import, give a setup file | Yes. Admin of the tenant, or platform admin for an install-wide connector. | **Never** |
| Choose the sign-in, store a credential | Yes, Admin | **Never** |
| Read the API file's operations and the review | Yes, Operator | Yes, with the same role |
| Draft answers: a group, a text, the attributes, the secret fields | Yes | May **draft** only. A draft is a proposal, stored like one from a setup file, with the agent's name as its source. |
| Confirm answers | Yes, Admin, with a recent sign-in | **Never** |
| Switch an operation on | Yes, Admin. At once in the web console. | May **ask**. The request waits until an Admin approves it. |
| Switch an operation off | Yes, Admin | May **ask**, in the same way |

- A switch over the CLI, REST or MCP also becomes a request that waits for an
  Admin. Only a click in the web console switches at once.
- For an install-wide connector the Admin is a platform admin.
- A draft never replaces an answer that a person confirmed.
- The server checks this, not the console. So a program with a service login
  gets the same refusal on every way in.

## One answer for many operations

A large API file has thousands of operations, so a person can give one answer
for many. Three rules keep this honest:

1. **The person says the answer.** For example: "These 40 operations: effect
   `read`, everything else no." MEHO does not fill the answer in from the
   verb.
2. **The person sees the list.** The page shows each operation it covers, and
   the request carries a check value of that list. When an import changed the
   list since, MEHO stores nothing and asks the person to load it again.
3. **The same operations, by name.** MEHO stores the answer on each named
   operation. An operation that comes later is not covered.

**Why "Confirm as suggested" goes for changes.** The suggestion comes from
the HTTP verb and the name. For a `POST`, `PUT` or `PATCH` it says "a change
that deletes nothing", with every other risk answered "no". The verb cannot
know whether the call restarts a server, changes rights or runs code. One
click would then store "no" for a question that nobody read. For a `GET` a
wrong suggestion is less likely, so the button stays for operations that are
suggested as `read`, with the list in view. For every other operation a
person gives the answers.

A proposal from a setup file is different: a person at the other MEHO gave
those answers for the same file. "Confirm as proposed" is allowed, with the
list in view and a tick box that says the person read it. A proposal with an
empty attribute cannot be confirmed that way.

## The old ways that go

Each one stays as a refusal with a text that names the new way.

| Old way | Refusal text |
|---|---|
| `meho connector ingest --catalog`, and a catalog row in the REST body | "MEHO no longer imports a catalog row by name. Download the API file from the vendor and upload it in the import wizard, or with `meho connector ingest --spec file://<path>`." |
| An `https://` address that MEHO downloads (REST, CLI, console) | "MEHO no longer downloads an API file from an address. Download the file yourself and upload it in the import wizard, or with `meho connector ingest --spec file://<path>`." |
| Starting an import over MCP (`meho_connector_ingest`) | "Only a person starts an import. Open the import wizard in the web console, or run `meho connector ingest`." |
| "Switch on all reads" (`enable-reads`) | Already refused: "MEHO no longer decides by the HTTP verb. Confirm the attributes of the group first." |

The library of API files, when it exists, is the only place MEHO itself reads
an API file from.

## Proposed text for the policy record

This is for the product owner to accept. The record is not changed yet. In
section 9 of the policy model, the list under "The connector wizard" would
become:

> - A connector whose code is in a connector package comes with declared
>   attributes. The wizard shows them read-only, and nobody confirms them.
> - An API file that a person uploads comes with no answers. A person gives
>   them for each operation, also when one answer covers many operations.
> - A setup file from another MEHO, and an agent, may propose answers. A
>   proposal decides nothing until a person confirms it.
> - An operation that is not set up cannot be switched on, on any way in.
>   Every imported operation comes in switched off.

## Open points

The design builds on the recommended answer of each. A different answer
changes the part in brackets.

| Point | Recommended answer |
|---|---|
| Is the wizard one flow on the server, or a console feature? | One flow on the server. The console is the main face, and the CLI and REST do the same steps. (All steps) |
| May MEHO still download an API file? | No, except from the library of API files. (Step 1) |
| Does the rule hold for the imported connectors in the public image too? | Yes. (Step 7) |
| May an import use the id of a hand-written connector? | No. (Step 3, and [connector-separation.md](connector-separation.md)) |
| Does a package that declares every attribute still confirm a group? | Yes, when all nine answers of every operation match what the package declares. Its operations still come in off. (Step 7) |
| Should a proposed category reach the policy before a person confirms it? | No. A rule can read it, so it could loosen the policy. (Step 7) |

## The work that follows

Sizes: small is one pull request, medium is two or three, large is four or
more. One pull request has about 300 to 400 changed lines.

| Task | Size | Needs |
|---|---|---|
| 2. Upload of an API file and a setup file in the console | Medium | – |
| 3. The sign-in, credential and test steps in the flow | Medium | 2 |
| 4. The setup page of one operation: request, response, answers, "Confirm as proposed" | Large | 2 |
| 5. The server refuses to switch on what is not set up, on every way in, and switches off what an import changed | Medium | 4, so nobody is stuck without a page |
| 6. Secret fields: the answer, its storage, and its use when MEHO hides values | Large | 4 |
| 7. Drafts of an agent, stored as proposals | Medium | 4 |
| 8. The old ways refuse | Small | 2 and 5 |

Task 5 changes a running install: an operation that is on and not set up must
not stop without notice. The upgrade note names a read that lists such
operations, and the check applies to the switch, not to operations that are
on already.
