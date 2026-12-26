# Change the policy with your AI assistant

You are an Admin, and you use an AI assistant that is connected to MEHO
with your own login. The assistant can read the policy of your tenant,
draft a change and ask for it. It cannot put the change in force: an Admin
must approve it with a click in the web console.

## Before you start

- You need the Admin role in the tenant, or you are a platform admin.
- The assistant must use **your own login**, for example over
  [MCP](../clients/index.md). An agent login, a service login and a hosted
  agent run cannot read the policy this way, also when an Admin started
  the run. See [Who is calling](who-is-calling.md).

## 1. Let the assistant read the policy

Ask, for example: "Read our MEHO policy and tell me what runs without a
person."

The assistant calls the operation `policy.read` of the connector
`policy-registry-1.x`. It takes no parameters and changes nothing. The
answer has:

| Field | What it is |
|---|---|
| `policy_file` | the stored policy of your tenant, as a [policy file](policy-file.md) |
| `stored` | `false` when your tenant has no policy of its own |
| `based_on` | the SHA-256 of the stored policy; the assistant sends it back in step 3 |
| `summary` | how far each kind of agent runs without a person for each role, the outer limits, who approves, and how many entries there are |
| `has_hidden_values`, `note` | `true` and a warning when the policy holds something that looks like a secret |

The outer limits come from the policy of the whole install. You can see
them here, but only a platform admin changes them. You never see the
policy of another tenant.

A large policy does not fit in one answer. The assistant then reads the
file in parts with `result_query` and the path `/policy_file`, until
`truncated` is `false`. It must read all of it before it drafts a change.

!!! warning "When `has_hidden_values` is true"

    MEHO hid a value in the text. Do not import that text: the import would
    store the mark in place of the value. A secret does not belong in the
    policy. Get the file with `meho policy export`, remove the secret, and
    import the file first.

## 2. Let it draft the change

Ask for one small change, for example: "Let my own tools run `caution`
operations on the connector `<connector-id>` at once. Change nothing else."

An import replaces the **whole** policy of the tenant. An entry that is not
in the new file is removed. So the assistant must start from the full text
of `policy_file` and keep every entry that you did not ask about.

Read the draft before the next step. Two ways to check it change nothing:

- `meho policy diff policy.yaml` shows the mistakes and what would change.
- The assistant calls `preview_operation` for `policy.apply` with the
  parameters of step 3.

## 3. Let it ask for the import

The assistant calls `policy.apply` with:

| Parameter | Value |
|---|---|
| `scope` | `tenant` |
| `file` | the whole new file |
| `file_sha256` | the SHA-256 of exactly that text |
| `based_on` | the value from step 1 |

If the assistant cannot work out a SHA-256, save the draft as a file and
run `meho policy import policy.yaml` yourself.

The answer is `awaiting_approval`. Nothing has changed yet.

## 4. Approve it in the web console

Open **Approvals** (`/ui/approvals`) and read the card. It shows who asked
and every entry that the import adds, changes and removes. Look at the
removed entries first: a removed entry that you did not ask for means that
the draft was not complete. Then approve or reject.

Any Admin of the tenant may approve, also the one who asked. An assistant
cannot approve.

## When it does not work

| What you see | Why | What to do |
|---|---|---|
| "Only a person can read the policy with this operation" | The assistant uses an agent or service login, or it is a hosted agent. | Connect it with your own login. |
| "policy.read needs the Admin role" | You are a Reader or an Operator in this tenant. | Ask an Admin. |
| "MEHO cannot read the stored policy" | A stored policy file is broken. MEHO shows no part of it. | Ask a platform admin to import a valid file again. |
| `awaiting_approval` for `policy.read` | The policy names `policy.read` as an operation that always waits, or a part of a stored policy cannot be read. | An Admin approves the call. For a broken policy, ask a platform admin. |
| "The policy changed after this import was planned" | Someone changed the policy after step 1. | Start again at step 1. |
| "The policy file has mistakes" | The draft breaks a rule. The message names each one. | Let the assistant fix the draft, then ask again. |
