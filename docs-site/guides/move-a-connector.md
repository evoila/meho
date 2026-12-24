# Move an imported connector to another MEHO

You imported a vendor's API file and set the connector up: groups, texts,
levels and the attributes of each operation. A **setup file** carries this
work to another MEHO, so nobody does it twice.

- The setup file does not hold the vendor's API file. You need the same API
  file on both sides.
- On the other MEHO, the answers arrive as **proposals**. A proposal decides
  nothing. Every operation is off until a person there sets it up.
- Only a person can import. An agent or service login is refused.

This guide uses the [command line](../clients/cli.md) and `jq`. In the
commands, `example-rest-1.0` is the connector id and `items` is a group.

## 1. Export on the first MEHO

Sign in as an Admin of the tenant. An Operator can export too, but then the
texts for agents are left out.

```bash
meho connector export example-rest-1.0 -o example.meho-setup.json
```

Read the file before you share it. MEHO refuses an export that holds a value
it knows from this install, such as a login id, a secret path or the name of
a target in a text. It cannot find everything, for example a password
written as plain text. When MEHO refuses the export, the answer names the
text to correct.

## 2. Import on the second MEHO

You need the role Admin of the tenant. Pass your own tenant id with
`--tenant-id`. Use the same product and version as on the first MEHO, and
choose the sign-in type with `--auth-scheme`. MEHO does not take the sign-in
type from the setup file.

```bash
meho connector ingest \
  --product example --version 1.0 --impl example-rest \
  --spec file:///path/to/example-api.yaml \
  --setup-file example.meho-setup.json \
  --auth-scheme basic \
  --tenant-id <your-tenant-id>
```

Add `--dry-run` to see the result first. Nothing is stored then.

MEHO refuses the whole import, and stores nothing, when:

- the API file is not exactly the one the setup file was made for (MEHO
  compares the SHA-256 checksums),
- the setup file is for another product or version,
- the connector already has operations or groups here. A setup file is only
  for a new connector.

The answer lists what you must look at yourself:

| Line in the answer | What to do |
|---|---|
| `no proposal` | The operation is not the same on both sides, so it got no answers and no group. Set it up by hand. |
| approval that was turned off at the source | MEHO does not take this over. The operation still waits for approval. |

A stricter risk level from the file holds at once.

## 3. Read the proposals

```bash
meho connector review example-rest-1.0 --json > review.json
jq '.groups[] | {group_key, ops: [.ops[] | {op_id, proposal}]}' review.json
```

The web console does not show proposals yet.

## 4. Confirm each group

The proposals of one group become the answers you confirm. Write them to a
file and **read it**: you confirm these answers for your install.

```bash
jq '[.groups[] | select(.group_key == "items") | .ops[]
     | {op_id} + .proposal.attributes]' review.json > answers.json
meho connector confirm-group example-rest-1.0 items --file answers.json
```

The browser may open for a new sign-in. MEHO refuses the file and stores
nothing when an answer is missing, for example because an operation of the
group has no proposal. Add the missing answers to the file yourself.

## 5. Take over the texts

The confirmation stores the attributes only. Take over the other parts by
hand:

| Part | How |
|---|---|
| Group name and "when to use" | Already there. |
| Description of an operation | `meho connector edit-op example-rest-1.0 "GET:/items" --custom-description "..."` |
| Category and labels of an operation | `meho connector edit-op example-rest-1.0 "GET:/items" --category inventory --label team=storage`. The change waits until an Admin approves it in the web console. |
| Category and labels of a group | `meho connector classify --connector example-rest-1.0 --group items --category inventory --apply`. It waits for an Admin too. |
| Text for agents (`llm_instructions`) | Not possible yet. The proposal keeps it. |

## 6. Switch operations on

This lists the operations that were on at the first MEHO:

```bash
jq -r '(.groups[].ops[], .ungrouped_ops[]?)
       | select(.proposal.enabled_at_source) | .op_id' review.json
```

Switch on the ones you want, one at a time:

```bash
meho connector edit-op example-rest-1.0 "GET:/items" --enable
```

Do not use `meho connector enable` for this. It switches on every operation
of the connector, also the ones that were off at the first MEHO.

## 7. Compare both sides

Export on the second MEHO too, as an Admin of the tenant, and compare the
files. The order in a setup file is always the same, so `diff` is enough:

```bash
meho connector export example-rest-1.0 -o second.meho-setup.json
diff example.meho-setup.json second.meho-setup.json
```

These differences are normal: the time of each confirmation, the texts for
agents, and a note about approval that was turned off at the first MEHO.
