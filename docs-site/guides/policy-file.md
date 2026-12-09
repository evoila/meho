# The policy file

The policy file says which category each connector, operation group and
operation is in, which labels it has, and which operations always wait
for approval. It can also route approvals: for example, only
MEHO-Admins approve network changes.

You keep the policy as one file, `policy: v1`. You can:

- **validate** a file and see every mistake,
- see a **diff**: what an import would change (a dry run),
- **import** a file. An admin approves the import with a click in the web
  console, and may be the person who asked. Only a
  person can ask for an import, never an agent. Only a platform admin can
  ask to import the install's policy,
- **export** the stored policy as a file,
- read the **history**: the last 20 imported files.

!!! note "Off by default"

    The policy file needs the setting `CUSTOM_POLICY` (Helm
    `config.policy.customPolicy`) or the setting `POLICY_CLASSIFICATION`
    (Helm `config.policy.classification`). `CUSTOM_POLICY` turns on all
    three policy parts: the policy file, routing and the policy evaluator.
    Each older switch (`POLICY_CLASSIFICATION`, `POLICY_ENGINE_SHADOW`,
    `POLICY_APPROVER_ROUTING`) still turns on its own part alone. While
    both are off, MEHO refuses an import with one sentence.

The policy file is not part of the [settings file](settings-file.md). It
has its own command, `meho policy`.

## Start from the "small team" file

MEHO ships a default policy file, "small team":
[`deploy/policy-profiles/small-team.yaml`](https://github.com/evoila/meho/blob/main/deploy/policy-profiles/small-team.yaml).
It describes what MEHO does when no policy file is imported:

- it lists the six built-in categories (`network`, `storage`, `compute`,
  `identity`, `secrets`, `other`),
- every operation has the category `other`,
- it has no entries, so every operation keeps the risk level and the
  approval rule it has in MEHO's code.

Until you import a file for the whole install, MEHO uses this file. So
importing it changes nothing:

```bash
meho policy validate --scope install small-team.yaml # no mistakes
meho policy diff --scope install small-team.yaml     # answers "No change."
```

Check this file with `--scope install`. Without it, `validate` checks the
file as a tenant's file and reports `taxonomy.default` as a mistake.

On a fresh install, the diff of an install file with no `taxonomy` block
shows the six built-in categories as removed, but they still apply. An
install file with no entries and no `taxonomy` block is not the same as the
"small team" file, so its import waits for an admin to approve it.

On a fresh install, `meho policy export --scope install` writes the same
policy, without the comments. To start your own policy:

1. Export the install's policy, or copy `small-team.yaml`.
2. Add your entries under `classifications`, and your own categories under
   `taxonomy.categories`.
3. Run `meho policy validate --scope install` to check it, and
   `meho policy diff --scope install` to see what changes.
4. Import it. An admin approves the import in the web console.

An import replaces the whole stored policy of its scope. When your install
already has a policy, importing `small-team.yaml` removes every entry of
that policy, also an entry that made an operation stricter. So export the
install's policy first and add your entries to that file. An admin must
approve every import that changes something, and the changes made to
single operations (`meho connector edit-op`) stay.

The "small team" file is for the whole install (`--scope install`). A
tenant's own file cannot set `taxonomy.default`.

## A small example

```yaml
policy: v1
description: "Rules for the network team"
taxonomy:
  categories: ["firewall"]        # adds a category for your tenant
classifications:
  - match: {connector: "<connector-id>"}
    category: network
  - match: {connector: "<connector-id>", group: "<group-key>"}
    labels: {team: "<team-name>"}
  - match: {op: "<op-id-pattern>"}
    always_wait: true
```

- `match` says what the entry is for: a connector, an operation group, an
  operation, or a mix. `*` is any text, `?` is one character.
- An entry sets one or more of: `category`, `labels`, `risk`
  (`safe`, `caution`, `dangerous`, `destructive`) and `always_wait`.
- Since release 0.50, `risk` and `always_wait` no longer decide whether a
  call runs or waits. One kind of operation is the exception: see
  [What a category is](#what-a-category-is). The decision reads only the
  parts `agents`, `limits` and `approvals`. To raise the level of an
  operation, make a raise for it (`meho connector edit-op`). To make it
  wait on every direct call, name it under `approvals.operations`.
- `labels` follow the same rules as a single label change: at most 32
  labels, a key of 1 to 63 characters, a value of 1 to 255 characters.

## What a category is

A category is a name for the area of work of an operation, for example
`network` or `storage`. An operation that no entry gives a category has
the default category. The install's file can set it with
`taxonomy.default`. The built-in value is `other`.

MEHO uses a category for three things:

- **Who may approve.** A `routing` entry can match on a category. So the
  category helps to decide who may approve a change that waits (see
  [Who approves: routing](#who-approves-routing)). The install's routing
  is checked with the category that the install's file alone gives the
  operation.
- **What an agent sees.** An agent sees the category and the labels in a
  `search_operations` hit and in the call contract of an operation.
- **What a person sees.** A person sees the category on an approval
  request.

A category never does these two things:

- It never raises or lowers a risk level.
- It never decides by itself whether a call runs or waits.

Since release 0.50, the risk level of a call starts from two things: the
level of the operation in MEHO's code, and the stored raises
(`meho connector edit-op`). Two more things can raise it further:

- the target, for example a target marked high risk;
- the steps of a multi-step operation.

MEHO skips the `risk` key of a classification entry when it works out
this level. So a `risk` in an entry is no sure way to make a call wait.
To make every direct call of an operation wait, name the operation under
`approvals.operations`. A direct call is a call of the operation itself,
not a step of a multi-step operation.
[Stricter approvals](#stricter-approvals) says what holds for a step.

For one kind of operation, an entry can still make a call wait: an
operation that leaves out a fact. Its code does not state one of the
nine safety facts of an operation, for example whether it deletes
something. An entry with `risk: destructive` or `always_wait: true`
gives such an operation the approval mark. MEHO then counts each call of
it at least as `dangerous`. So the call waits like a `dangerous` call.

A `bindings` entry also has `categories` (see
[Which login group is which team](#which-login-group-is-which-team)).
MEHO stores them, but it does not read them yet.

## Who approves: routing

The `routing` section says which login groups may approve a change that
waits. It needs the setting `CUSTOM_POLICY` or `POLICY_APPROVER_ROUTING`
(Helm `config.policy.approverRouting`), both off by default.
Either setting turns on both parts: the bindings at sign-in (next section) and the routing at the
click.

```yaml
routing:
  - match: {category: network}
    approvers: [Operators, Admins]
  - match: {connector: "<connector-id-pattern>", risk: destructive}
    approvers: [Admins]
```

- `match` names a `category`, a `connector` (`*` is any text) and a
  `risk` level, or some of them. All that it names must fit.
- `approvers` lists login group kinds: `Readers`, `Operators`, `Admins`.
  A file may still use the old kinds `SA-Operators` and `Approvers`. Such
  a kind matches only the people whose login token names that old group,
  never every Operator or Reader. `SA-Operators` may approve only what an
  Operator may approve. `Approvers` lets nobody approve: MEHO reads its
  members as Readers.
- In each file, the first entry that fits wins. When no entry fits, the
  same people as today may approve.
- **The install's routing is a floor.** A tenant can make it narrower,
  never wider (see below).
- Routing only makes the list shorter. A group never approves more than it
  may today: for example, Operators never approve another
  person's `dangerous` or `destructive` change.
- MEHO refuses an entry that asks a group that may approve none of its
  changes, and an entry that leaves a risk level that nobody may approve.
- Only Admins approve an operation that needs the admin role, for example
  registering a target. MEHO refuses an entry that fits such an operation
  and does not ask Admins.
- A change of rights (for example a policy import) is not routed. Another
  admin approves it, as today.

When a change starts to wait, MEHO stores the groups that may approve it.
The approvals page shows "Who can approve", and the **For you** tab lists
the changes you may approve. A person outside the stored groups gets one
sentence that names who may approve. A change that started to wait before
the setting was on keeps today's rule.

### The install's routing is a floor

When the install's file says "changes of category X are approved by group
A", a tenant can only narrow that. The people who may approve in the
tenant are always some of the people the install allows. For a category
that the install does not route, the tenant is free.

Example. The install's file says:

```yaml
routing:
  - match: {category: network}
    approvers: [Operators, Admins]
```

A tenant's file may then say `approvers: [Admins]` for network changes.
MEHO refuses the tenant's file when an entry:

- adds a group, for example `[Readers, Operators, Admins]`;
- names another group, for example `[Readers]`;
- takes the network changes away from the install's entry, for example
  `match: {risk: caution}` with every group.

The refusal names the category and the install's groups.

A tenant may give an operation another category for its own rules, also
a category of its own. The install's routing for the operation still
applies: MEHO uses the category that the install's file alone gives the
operation for the install's entries, and the tenant's category for the
tenant's entries. So the people who may approve are always some of the
people the install allows, whatever category the tenant chooses.

How MEHO decides: an entry is narrower when every group it names is also
in the install's entry. A tenant entry is checked against every install
entry that can fit the same change. Two entries cannot fit the same change
when both name a `category` (or a `risk`) and the values differ, or when
their `connector` patterns cannot fit the same connector. When both
connector patterns have `*`, `?` or `[` and differ, MEHO counts them as
fitting the same change.

Two cases are only a warning, not a refusal. MEHO still accepts the file:

- An earlier entry of the same tenant fits each of these changes first.
  For example, `routing[0]` sends network changes to `[Admins]`, and
  `routing[1]` sends every `caution` change to every group. A network
  change always meets `routing[0]` first, so `routing[1]` does not count
  for it.
- Both connector patterns have `*`, `?` or `[` and differ. MEHO cannot
  tell whether they fit the same connector.

The floor works per group kind, not per login group. A login group,
matched by its full path or its group attribute, counts as the group kind
its binding gives it. So the tenant's `bindings` decide who is in a kind:
when the tenant binds one more login group to `Admins`, its people count
as Admins for the install's routing too.

When a change waits, the install's entry counts first, then the tenant's.
A person must be in both. At the approve click MEHO checks the install's
file as it is then, with the install's category of the operation. So a tenant entry stored before this rule, or an
install file that changed later, cannot widen anything. The approval
card, the "may approve" sign and the push messages use the install's file
as it is then too, so they show what the click decides. The audit row of
the approval names the install entry that counted (`approver_floor`). A
step of a multi-step operation waits for the same people as a direct call
of the same operation. When the install's
file changes, `meho policy diff --scope install` lists the tenants whose
routing no longer fits. Their entries stay, but where they are wider they
do not count. `meho policy export` of a tenant writes a
`# Has no effect where wider:` comment above each such entry.

When the install's own file gives an operation two categories, nobody may
approve a change of it if an install entry that matches on a category
could fit it. This holds also when no entry names either category. Give
the operation one category in the install's file, reject the waiting
request, and start the call again.

MEHO also does not know the install's category of a waiting change that
started to wait while `CUSTOM_POLICY` and `POLICY_CLASSIFICATION` were
off, once you turn one of them on. The same rule holds: nobody may approve it if an install entry
that matches on a category could fit it. Reject it and start the call
again. While both stay off, an entry that matches on a category
fits no change, so the other install entries decide.

MEHO ships a starting file, "separated duties"
(`deploy/policy-profiles/separated-duties.yaml`): identity and secret
changes only Admins approve, network and storage changes only
Admins.

## Which login group is which team

A tenant's file can say which login group is which team, in `bindings`.
A binding gives a group one of the three group kinds (`Readers`,
`Operators`, `Admins`) and a set of categories. A file may still use the
old kinds `SA-Operators` and `Approvers`: MEHO reads them as `Operators`
and `Readers`.

```yaml
bindings:
  - match: {group: /MEHO-Operators/Network}   # the full path of the group
    kind: Operators
    categories: [network]
  - match: {attribute: "<tenant>-storage"}    # the group attribute meho_group
    kind: Operators
    categories: [storage]
```

- MEHO matches the group by its **full path** or by its **group
  attribute** `meho_group`, never by its short name. A short name can
  belong to more than one group. The login setup must send full paths or
  the attribute: see [Keycloak realm setup](../install/keycloak-realm.md).
- `categories: ["*"]` means every category.
- A binding never changes a person's base level (read-only, operator or
  admin). Each base level has one kind: `Readers`, `Operators` or
  `Admins`.
- A person whose groups match two kinds in one tenant cannot log in. Fix
  the bindings or the groups.
- A person whose groups match no binding keeps the kind they have today.
- `principal: agent` or `principal: service` binds a machine login. It can
  only get `Readers`: only a person approves. A runner gets no binding.
- A token whose `groups` claim is not a list of texts matches no binding.
- When your file has no bindings, MEHO uses the shipped bindings: the
  groups of the settings `JWT_ROLE_GROUPS` and `JWT_SELF_APPROVER_GROUP`,
  by their full path. They count only for a person whose token has no
  tenant list (`meho_tenants`, the older login setup). With a tenant list,
  the person's entry for the tenant decides, as without bindings.
  `meho policy export` shows them as a comment (see below).
- A shipped binding counts only when it agrees with the login. MEHO does
  not read an `approver` claim, and no shipped group gives that right.
  So a shipped binding on its own gives or takes no right to approve.
  Approver routing by category can still make the list of people who may
  approve a change shorter.
- The self-approval group (the setting `JWT_SELF_APPROVER_GROUP`) can be
  a group that is not in `JWT_ROLE_GROUPS`. Then a person can be in it
  and in one role group. The old self-approval group counts as `Operators`.
  Next to any other group, that group's kind stays.
- With the default settings the self-approval group is a role group. A
  person in it and in a second role group cannot log in
  (`multiple_role_groups`), with the setting on or off.
- A binding in your file (a stored binding) is your own choice. There the
  group alone gives the flags of the kind: a group bound to `Readers`
  or `Operators` gives no right to approve, whatever the token says.
- What `meho policy export` writes for the bindings:
    - Your tenant has stored bindings: the `bindings` part, as stored.
    - Your tenant has no stored bindings and the setting is on: a comment
      that lists the shipped bindings in force. The file has no `bindings`
      part. An import reads no comment, so the import keeps the shipped
      bindings.
    - Your tenant has no stored bindings and the setting is off: nothing
      about bindings.

    When import is turned on, the exported file imports again with
    "No change." in each case. A binding stored with an old kind
    (`SA-Operators`, `Approvers`) is written as stored, and the import
    reads it as the new kind, so it is no change. When the comment would
    make the file larger than the import accepts (1 MiB), the comment is
    a short list that names the shipped groups and their kinds.
- To make the shipped bindings your own, remove the `# ` in front of the
  listed lines and import the file. They are then stored bindings, and
  they count for every person, also for a person with a tenant list,
  whose groups may belong to another tenant. In a setup with tenant lists,
  do not do this.
- A shipped binding takes its kind from the **end** of the group name:
  `Corp-Operators` gives `Operators`. If your site renamed the groups,
  check that each name ends with its kind. Run `meho policy export` and
  read the comment about the shipped bindings. A group whose name ends
  with no kind (for example `Corp-Read-Only`) is not there: write its
  binding yourself.
- `meho policy diff` and the import compare your file with the **stored**
  bindings, not the shipped ones. So a file with the shipped bindings
  written out lists them as added. A file without `bindings` removes the
  stored ones, and the shipped bindings count again.
- A binding can name any group of the login setup, also a group of
  another tenant. Who is in that group is then decided by whoever manages
  it. Bind only groups that your tenant manages. An admin of the tenant
  decides the bindings: an import with a token waits until an admin
  approves it in the web console, and an admin's import in the web console
  runs at once through the Run window, after a fresh sign-in.

!!! note "Off by default"

    Bindings count only while the setting `CUSTOM_POLICY` or
    `POLICY_APPROVER_ROUTING` (Helm `config.policy.approverRouting`) is on. You can
    import a file with `bindings` while both are off: the bindings take
    effect when one of them goes on. The policy commands, and so
    the import of bindings, also need the setting `CUSTOM_POLICY` or
    `POLICY_CLASSIFICATION` (Helm `config.policy.classification`).

## The outer limit for agents

The install's policy file can say how far a tenant's rule for agents may
go, for the whole install. This is the outer limit, one for each kind of
agent:

```yaml
policy: v1
limits:
  personal_agent: caution   # safe, caution or dangerous
  service_agent: safe       # safe, caution or dangerous
```

- `personal_agent` is the highest risk level that a tenant's rule for
  personal agents may let run at once, and `service_agent` the same for
  service agents. A `destructive` operation always waits, so
  `destructive` is not a value.
- The old key `personal_agent_up_to` still works and means
  `personal_agent`. A file with both keys is refused.
- Without a key, the limit for that kind of agent is `safe`. An empty
  part (`limits: {}`) means the same.
- Only the install's file holds `limits`. A tenant's file with `limits`
  is refused: "`limits` belongs to the install's policy file. Only a
  platform admin sets the outer limit; a tenant's file stays inside it."
- Only a platform admin imports the install's file:
  `meho policy import FILE --scope install`. The import is a change of the
  policy. It waits until a platform admin approves it in the web console,
  also when a platform admin asked for it there.
  An agent, a service login or a hosted agent run cannot ask for it.
- `meho policy export --scope install` writes the `limits` part. An
  exported file imports again with "No change.".
- If MEHO cannot read a stored limit, it uses `safe`, the strictest
  limit, and logs one warning that names the place. Import the install's
  file again to fix it.
- Since release 0.50, the decision of every call reads the limit: an
  agent rule counts only up to it.

The `limits` part is accepted with the setting `CUSTOM_POLICY` on or off.

## Rules for agents

A tenant's policy file can hold rules for personal agents and for service
agents. A personal agent is your own login used by a tool: the command
line, REST or MCP. A call from the web console is not a personal agent. A
service agent is an agent login, a service login or a hosted agent run.

```yaml
policy: v1
agents:
  - name: admins-assistant
    caller: personal_agent
    roles: [Admin]                  # Reader, Operator, Admin
    up_to: dangerous                # safe, caution or dangerous
    connectors: [vmware-rest-9.0]   # optional
    rights_changes: allow           # optional, only with connectors
```

- `name` names the rule. Each rule has its own name. MEHO names the rule
  as `tenant_rule:<name>`.
- `caller` is `personal_agent` or `service_agent`. `person` is refused: a
  person in the web console has no rules.
- `roles` names the roles the rule is for (Reader, Operator, Admin), for
  the kind of agent that `caller` names. A platform admin counts as
  `Admin`.
- `up_to` is the highest risk level the rule may let run at once. A
  `destructive` operation always waits for a person, so `up_to:
  destructive` is refused: "`agents[0].up_to` is destructive. A
  destructive operation always waits for a person, and no rule lets it
  run; use caution or dangerous."
- `up_to` can never be above the outer limit of the install for its kind
  of agent (see the part before). Such a rule is refused, and the message
  names the rule.
- A personal agent never gets more than its person. A Reader's agent
  counts up to `safe`, an Operator's up to `caution`, an Admin's up to
  `dangerous`. What counts is the lowest of the rule, the outer limit and
  this limit by role.
- A rule with `connectors` counts only for those connectors, and wins
  over a rule without `connectors`. Between two rules that fit equally,
  the stricter one wins.
- The key `rights_changes` has no effect any more (since release 0.50).
  A stored file with it stays valid. A change of rights is `dangerous` on
  a normal target, and `destructive` on a target marked high risk and
  inside MEHO. So a rule that lets `dangerous` run can let it run on a
  normal target.
- When MEHO decides a call, a rule counts for a risk level only when the
  rules let every role that can reach that level run it, on every
  connector. A rule with `connectors` can only make that stricter.
- The part holds at most 200 rules. A file with more is refused.
- The import plan of a tenant's file (the preview and the approval card)
  shows, for each role, with the setting `CUSTOM_POLICY` on or off, the operations that a personal
  agent would start to run at once (`runs_at_once`). MEHO builds the list
  by asking the gate, the same check a call goes through, for each
  operation and each role: once with the file and once with the stored
  policy.
  The list holds each operation that waits under the tenant's stored
  policy and runs at once under the file. MEHO reads the stored rules with
  the stored classifications, and the file's rules with the file's
  classifications. So a file that drops an "always wait" lists the
  operation, also when the rules stay the same. A file that changes
  neither the rules nor what waits lists no operation.
- The list uses the same values as a call by a login of the tenant: the
  operations the tenant turned on or off for itself, an admin's edit of
  one operation (its risk level, or approval for each call), and the
  tenant's own copy of a connector in place of the built-in one.
- Operations that always wait are never in the list: a `destructive`
  operation, a delete, an operation that is hard to undo, a credential
  call, a call to an address the caller gives, a change of rights in
  MEHO, a change of the policy, an operation that must be approved call
  by call, an operation that a classification sets to "always wait", and
  a root shell. An operation that waits only
  because its code asks for approval counts as `dangerous`: it is in the
  list only under a rule that allows `dangerous`.
- A multi-step operation is in the list when the policy lets it run. Its
  risk level is at least the level of its highest step. It still waits,
  and is not in the list, when one of its steps always waits.
- A person reads each role's whole list over REST, in the history and in
  the web console. Every MCP answer (`meho_approvals_get`,
  `meho_approvals_list` and `preview_operation` of `policy.apply`), also
  for a person, gives for each role the count, the first 50 operations,
  and "N more" when there are more. So does every answer to a caller that
  is not a person: the REST approvals answers and `meho policy history`.
- With the setting `CUSTOM_POLICY` on, when a tenant's import waits for
  approval, its card records the install's outer limit and
  classifications. At the run, MEHO compares
  the recorded value with the install's stored policy and refuses the run
  when they differ: "The install's policy changed since this request was
  planned. Ask again." Nothing is stored.
- Setting the rules is a change of the policy. The import waits until an
  Admin approves it in the web console, also when the Admin asked for it
  in the Run window there. An agent, a service login or a hosted
  agent run cannot ask for it.
- `meho policy export` writes the `agents` part. An exported file imports
  again with "No change.", with or without stored bindings.
- `meho policy diff` prints each rule the file adds, changes or removes,
  by name, and for each role the operations that start to run at once.
- A Keycloak write in the list has a note, in the plan (`note`) and as a
  second line in `meho policy diff`: it can start to run in an ordinary
  realm when the target's risk level allows it. In a protected realm
  (MEHO's own login realm, `master`, the admin realm of the target) it
  waits for a person.
- MEHO works the list out with no target. A high-risk target raises the
  level of a call, so a call from the list can wait for a person there. A
  plan that lists an operation says so next to the list
  (`runs_at_once_note`), and `meho policy diff` prints the sentence after
  the list: "The list is worked out with no target, so on a high-risk
  target a listed call can wait for a person."
- The install's file never holds `agents`. When a platform admin lowers
  the outer limit, the install's import plan lists each tenant with a rule
  above the new limit (`agents_above_limit`). Only a platform admin who
  reads as a person sees that list and its warnings; every other reader
  gets the card without them. Such a tenant's file is then
  refused on its next import, also when it did not change: lower the rule
  first.
- If MEHO cannot read the stored rules, no rule counts, and MEHO logs one
  warning. Import the tenant's file again to fix it: the plan shows each
  stored rule it cannot read as removed.
- Since release 0.50, the decision of every call reads the rules. With
  no rule, an agent runs only `safe` operations at once. An operation
  whose code leaves out one of its facts reads no rule: it runs as with
  no rule.

The `agents` part is accepted, shown in the plan with the list of what
runs at once, and exported with the setting `CUSTOM_POLICY` on or off. A
click on a request asked with the setting in the other
state stores nothing: ask again.

## Stricter approvals

The install's file and a tenant's file can make approval stricter, by
risk level or for one operation:

```yaml
policy: v1
approvals:
  levels:
    dangerous: Admin            # a dangerous request needs an Admin
  operations:
    - op_id: kb.create          # this operation always waits
      approver: Admin           # an Admin or a Platform Admin approves
      preview: true             # the approval card must show a preview
```

- In the new approve rule (`policy/approve_rule.py`), which no decision
  uses in this version, an Operator may approve `safe`, `caution` and
  `dangerous` by default, and an Admin or a Platform Admin every level. A
  Reader approves nothing. A request with nobody known behind it needs the
  higher of two roles: the role for its own level and the role for
  `destructive`.
- `levels` names, for a risk level, the lowest role that may approve it:
  `Operator`, `Admin` or `Platform Admin`. A role lower than the default
  is refused.
- `operations` lists operations that always wait, for every caller. The
  named role or a higher one approves. `op_id` is a registered operation
  or one of MEHO's own named actions: `kb.create`, `kb.delete`,
  `kb.ingest` and `kb.import` (the knowledge writes). Any other id is
  refused, and the message names it.
- A tenant's entry can only be stricter than the install's entry: a lower
  role, or no preview where the install asks for one, is refused.
- `meho policy diff` prints each entry the file adds, changes or removes,
  and `meho policy export` writes the part.
- The part is accepted with the setting `CUSTOM_POLICY` on or off.
- Since release 0.50, the decision of every call reads `operations`: a
  direct call of a named operation waits for every caller, and no rule,
  standing grant or run approval lets it run. A direct call is a call of
  the operation itself.
- A named operation can also run as a step of a multi-step operation.
  Then MEHO decides in this way:
    - No person has approved the multi-step operation: the step waits
      for its own approval.
    - A person approved the multi-step operation, or an earlier step of
      the same run: the step goes ahead under that approval when the
      entry under `operations` is its only reason to wait. MEHO asks for
      no second approval.
    - Some steps keep their own approval. That approval never covers a
      step at the level `destructive`. A step that reads, writes or
      makes a credential always waits for its own approval.

## Risk-level edits in the file

An admin can raise the risk level of one operation, or make it ask for
approval, in the web console or with `meho connector edit-op`. Each such
change is a risk-level edit. Since release 0.50 an edit stores only a risk
level: "approval on" is stored as a raise to `destructive` (every call
needs a person, and a call must send the hash of its preview), and
"approval off" stores nothing and ends that raise. To make one operation
wait for a person at its own level, name it under `approvals.operations`. With the setting `CUSTOM_POLICY` on,
`meho policy export` also writes these edits, in the part `risk_levels`.
So you keep them in the file, next to the rest of the policy.

```yaml
risk_levels:
- rule: override:3c1f6a2e-5b7d-4e9a-8f10-2b3c4d5e6f70
  operation:
    product: inslim
    version: 1.x
    impl_id: inslim
    op_id: inslim.vm.restart
  scope: tenant
  level: dangerous
  reason: Restarts drop users.
  set_by: admin-a
  set_at: '2026-11-28T10:00:00+00:00'
```

- Each item is one edit: its rule id (`override:<id>`), the operation, the
  scope, the risk level (`level`) or the approval flag
  (`requires_approval`), the reason, who set it (`set_by`) and when
  (`set_at`).
- A tenant's file holds only the edits of that tenant. It holds no edit
  for the whole install and no edit of another tenant.
- The install's file (`--scope install`) holds only the edits for the
  whole install. This includes a platform admin's "approval off"
  (`requires_approval: false`).
- An edit that sets only a category or labels is not in the part.
- The file has no `risk_levels` part when there is no edit.
- The export only reads. It changes no stored edit.

The import does not change the edits in this version of MEHO:

- A `risk_levels` part that is exactly what the export wrote changes
  nothing. Export, then import of the same file, answers "No change.".
- A part that differs is refused, with the line named, for example:
  "Line 12: `risk_levels[1]` is not a stored risk-level edit. Changing
  risk-level edits with a policy file is not in this version of MEHO. Keep
  the part as `meho policy export` wrote it, or remove it." Nothing waits
  and nothing is stored.
- A file without the part leaves the edits as they are.
- The reason must be the stored text, every character. The export writes
  a reason in double quotes when it holds a character that YAML would
  read back changed.
- `requires_approval` must be `true` or `false`. A number or a text is
  refused.
- When the policy would make a file larger than 1024 KiB, the most the
  import reads, the export writes no file and says so. Remove the edits
  you no longer need, or shorten their reasons, then export again.

!!! note "Off by default"

    The part needs the setting `CUSTOM_POLICY` (Helm
    `config.policy.customPolicy`). While it is off, the export has no
    `risk_levels` part, and a file with the part is refused: "This version
    of MEHO does not read `risk_levels` in a policy file; remove it."

## Rules that no file can loosen

MEHO checks each file against these rules. A file that breaks one is
refused, and the message names the entry and the operation.

- An operation that shows a secret stays at least `caution` and always
  waits for approval.
- An operation that connects to an address the caller gives stays at least
  `caution` and always waits.
- A file can raise a risk level, but never lower it below the level in
  MEHO's code.
- **The stricter of install and tenant counts.** What the install's file
  sets is a floor for every tenant. A tenant's file can raise a risk level
  and make more operations wait. It cannot set a lower risk level than
  the install, and cannot end an install-wide wait: such an entry is
  refused. The message names the install entry and the operation. The
  install cannot end a wait that a tenant's own entry adds either.
- A wide tenant entry, for example `{match: {connector: X}, risk: caution}`,
  is refused when the install sets one operation of `X` higher. The level
  does not count for that operation, but it still counts for the other
  operations of `X`. So do not remove the level. Add a more specific
  tenant entry for that operation with the install's level or higher, or
  leave the operation out of the match. With such an entry, the file is
  accepted. The message names the operation and its connector. Put both
  in the new entry, for example
  `{match: {connector: X, op: <op-id>}, risk: <level>}`. The same
  operation id can exist on another connector, for example on another
  version of the product. An entry without the connector sets that
  operation's level too. When the refused entry names a group, the
  message names the group as well. Put it in the new entry too, for
  example `{match: {connector: X, group: <group>, op: <op-id>}, risk: <level>}`.
  Without the group, the new entry is less specific than the refused
  one, and the file is refused again.
- Since release 0.50, `always_wait: true` and `risk: destructive` in an
  install entry are no sure way to make **every** call wait (see
  [What a category is](#what-a-category-is)). To make every direct call
  of an operation wait, name the operation under `approvals.operations`
  in the install's file (see [Stricter approvals](#stricter-approvals)).
  Then a direct call of the operation waits for every caller in every
  tenant. No rule, standing grant or run approval lets it run. As a step
  of a multi-step operation that a person approved, the operation can go
  ahead under that approval. "Stricter approvals" says when.
- An install entry matches connectors by their id, not by product. A
  connector that a tenant registers itself, under its own id, is matched
  only by an install entry with a wildcard connector, for example
  `{connector: "*"}` for every operation of every connector, or
  `{connector: "*", op: "<op-id-pattern>"}` for some operations.

## Commands

```bash
meho policy validate policy.yaml     # list every mistake
meho policy diff policy.yaml         # what an import would change
meho policy import policy.yaml       # ask to import; an admin approves in the web console
meho policy export -o policy.yaml    # the stored policy as a file
meho policy history                  # the last 20 imported files
```

Add `--scope install` to work on the policy of the whole install. Only a
platform admin may do that.

## Why does a call run, wait or fail? `meho policy explain`

`meho policy explain` says what MEHO does with one call: it **runs**,
**waits** for approval, or is **denied**. It also says why, and who may
approve it. Nothing runs and nothing is written.

```bash
meho policy explain <connector-id> <op-id> --me
meho policy explain <connector-id> <op-id> --groups Operators --target <target-name>
meho policy explain <connector-id> <op-id> --groups Operators --principal agent
meho policy explain <connector-id> <op-id> --groups Operators --file policy.yaml
meho policy explain --request <request-id>
```

- `--me` asks for yourself. You need the operator role, as for a call.
- `--groups` asks for a login in these groups, with no grants of its own.
  `--principal` says if it is a `person` (the default), an `agent` or a
  `service` login. `--via web` asks for a person in the web interface.
  For a person, `--via` is `token` by default with `--groups`, and as you
  call with `--me`. Only a tenant admin or a platform admin may ask for
  other groups.
- `--file` asks with a policy file that is not imported. The file takes
  the place of your stored policy. It needs `CUSTOM_POLICY` or `POLICY_CLASSIFICATION`.
- `--request` shows the rule stored on an approval request, and the
  groups that may approve it. The groups stored on the request count only
  while `CUSTOM_POLICY` or `POLICY_APPROVER_ROUTING` is on. With routing
  on, the install's routing as it is now narrows them, as at the approve
  click. With both off, explain
  shows today's groups, the same groups the approve check uses.
- With routing on, "Who may approve" names the routing entries that fit,
  the install's first. "Install's floor" names the install's entry: a
  tenant's routing can only narrow it.

Good to know:

- explain asks about a call **with no parameters**. For an operation
  whose answer depends on its parameters, the answer is the one of a call
  without parameters.
- explain also asks two checks that come after the policy rules, as the
  call does. When one of them refuses the call, the answer is **deny**
  with its reason:
  - the announce rule of your tenant: an agent or a service login must
    announce a write of risk level `caution` or higher before it runs
    (asked only when the call would run at once);
  - an operation ingested from an API file, on a target whose connector
    runs only its own hand-written operations.
- Some checks after the policy rules need the call's parameters, the
  vendor, or a later step of the call. explain does **not** ask them. The
  last line of the answer names each one that can still refuse the call
  (`Not checked: ...`). When there is no such line, nothing after the
  policy rules can refuse the call. The names:
  - `connector_resolution`: MEHO finds the connector of the target, and
    only one.
  - `operation_param_check`: the operation's own check of its parameters
    before the call waits (for example, a user write that names two
    different users).
  - `destructive_preview_binding`: a call of an operation registered as
    `destructive` waits only with the hash of a matching preview.
  - `permission_preflight`: the operation asks the vendor whether its
    login may do the write.
  - `idempotency_key`: another waiting call holds the same idempotency
    key.
- Who may approve is a list of **MEHO group kinds** (`MEHO-Operators`,
  `MEHO-Admins`, ...). These are not the names of the login groups of
  your install. Each login group is bound to one of these kinds.
- explain works with `CUSTOM_POLICY` and `POLICY_ENGINE_SHADOW` off. It
  then shows today's
  answer only.
- Only a tenant admin or a platform admin sees the entries of the policy
  and their places in it. Everyone else gets the answer, the reason, the
  risk level and who may approve.

An example answer, for a person with a token who asks for a `caution`
operation that a file makes always wait:

```text
Answer: wait (today's checks decide)
Who may approve: MEHO-Operators, MEHO-Admins (rule: default)
Today: needs-approval: <today's reason>
Policy evaluator (shadow): wait, same as today
Decided by: floor token_runs_only_safe: wait (<rule text>)
Floor: floor token_runs_only_safe: wait (<rule text>)
Rules in order:
  1. default person.token.caution: wait (risk level caution waits)
  2. default always_wait: wait (the operation always waits) at file:classifications[1]
  3. floor token_runs_only_safe: wait (<rule text>)
Risk level: caution, always waits: yes, category: compute
  matched file:classifications[0]
  matched file:classifications[1]
Not checked: idempotency_key, connector_resolution
```

!!! note "The policy evaluator is off by default"

    The lines about the policy evaluator need the setting `CUSTOM_POLICY`
    or `POLICY_ENGINE_SHADOW` (Helm `config.policy.engineShadow`). With either on, the evaluator works out its own answer next to today's checks, and
    explain lists every rule it matched, in order. Only the `always_wait`
    step carries a place in the policy file (for example
    `file:classifications[1]`). The other classification entries that
    match are listed under the classification (the `matched` lines).
    Today's checks still decide. With the setting off, explain shows
    today's answer only.

## Before "always wait" becomes `destructive`: `meho policy carry-over --dry-run`

"Always wait" makes an operation wait for approval on every call. It is
saved in two places: an admin's override with approval on, or a policy
file entry with `always_wait: true`.

Since release 0.50, an edit of one operation (in the web console or with
`meho connector edit-op`) stores only a risk level: "approval on" is
stored as a raise to `destructive`, and "approval off" stores nothing. So
such an edit adds no "always wait" for the dry run to list. The upgrade to
release 0.50 stores the edits of earlier releases the same way (database
step 0206).

The dry run lists every saved "always wait" and what changes for each
setting if MEHO reads it as `destructive`. It only reads: it changes no
setting and no answer, and it reads no setting switch. It writes only its
audit row.

```bash
meho policy carry-over --dry-run                   # your tenant's settings
meho policy carry-over --dry-run --scope install   # the install's (platform admin)
```

For each setting it shows:

- where it comes from: `override` or `policy_file`, the scope, and the
  place (for example `tenant:classifications[2]`);
- the operations it matches. A policy file entry is matched against the
  operations a call of the tenant can use, and against every step of a
  multi-step operation, with the group the step check finds for it, also
  a step with no row a call can use. A policy file entry makes an
  operation wait only with `POLICY_CLASSIFICATION` or `CUSTOM_POLICY` on;
  the dry run lists its matches with every switch;
- a warning when the setting makes a step of a multi-step operation
  wait, with every multi-step operation that runs it, at every level. A
  setting of the install counts when it makes the step wait for at least
  one run, also the run of a tenant whose own row of the step is in
  another group. A
  policy file entry that makes only the direct call wait gives no such
  warning. As
  `destructive`, a step is refused, not held for approval, so such a run
  stops at that step;
- a warning when the install is in sandbox mode. Before release 0.50, a
  delete grant of a service login could cover some `destructive`
  operations there; MEHO makes no delete grant any more;
- that, as `destructive`, a call needs a matching preview first. A call
  without one is refused.

Who may run it: the same callers who may export the policy, except an
agent login, which gets 403. There is no MCP tool for it.

## What an import does

1. MEHO checks the file and works out the diff.
2. If the file changes nothing, MEHO answers "No change." Nothing waits.
3. Otherwise the import waits for approval. **Nothing changes yet.** A
   tenant admin approves it with a click in the web console, and may be
   the person who asked. The command line and REST do not approve an
   import.
4. When it is approved, MEHO checks again. If the stored policy changed in
   the meantime, the import does not run: run the diff again and import
   again. An approved import that failed runs again only for an admin in
   the web console. Or import the file again, and an admin approves the new
   request.
5. The import **replaces the whole policy**. An entry that is not in the
   file is removed.

!!! note "Install-wide always wait and risk level"

    An install file can make operations always wait and raise their risk
    level. This holds for every tenant: a tenant cannot set it back. A
    stored tenant entry that sets it back has no effect for that part.
    `meho policy export` writes a `# Has no effect:` comment above such an
    entry, one for each part. The comment names the operation where the
    part does not count, and says how to fix the entry. Fix it before you
    import the file again.

## REST

| Route | What it does |
|---|---|
| `POST /api/v1/policy/validate` | mistakes and warnings |
| `POST /api/v1/policy/import?preview=true` | mistakes and the diff |
| `POST /api/v1/policy/import` | asks to import; waits for approval |
| `GET /api/v1/policy/export` | the stored policy as a file |
| `GET /api/v1/policy/history` | the imported files |
| `POST /api/v1/policy/explain` | why a call runs, waits or is denied; runs nothing |
| `GET /api/v1/policy/carry-over/dry-run` | every saved "always wait" and what changes if MEHO reads it as `destructive`; writes only its audit row |

Send the file as the request body with `Content-Type: application/yaml`.
Every file route takes `?scope=tenant` (the default) or `?scope=install`.
`explain` takes a JSON body with the same questions as the command.
