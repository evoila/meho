# Add your first system in the web console

This page takes you from the first sign-in to the first read of a real
system, in the web console only. It follows the page **Get started**, a
tab under **Home** in the console menu. That page shows for each step if it is
"done", "not done" or "not known". It changes nothing by itself.

You prefer the command line, or have many systems to add?
[Register targets and secrets](targets-and-secrets.md) has that way.

!!! warning "Type the credential only in the web console"

    Never give a password, a key or a kubeconfig to an AI agent, and never
    paste one into a chat. The value would pass through the model. On this
    page you type it in one place only: the **Credential** card of the
    target.

## Who may do what

| Step | Who |
|---|---|
| Open **Get started** | An Admin or an Operator. A Reader cannot open it. |
| Add a target | An Admin. |
| Store its credential | An Admin. An Operator can only do it when your own Vault lets them write to the path of the target. The built-in OpenBao does not. |
| Approve the stored credential | An Admin, also for their own request. An Operator needs the same write right in your own Vault. |
| Test the connection | An Admin. |

So as an Operator, ask an Admin of your tenant to do these steps. The
first login that the install made is an Admin. The roles are in
[Who may approve](approvals-and-break-glass.md#who-may-approve).

## Step 1: Check the install

Sign in to the web console and open **Get started**. Step 1 there checks
the site of MEHO and the secret store.

If it says "not done", read the lines under it and click **Open the
first-start checks**. [The first-start checks](../install/first-start-checks.md)
says how to fix each red line. A test install with its own certificate can
show a red `certificate` line. You can go on with the next steps then.

For an Operator this step is never "done", because only an Admin sees all
the checks.

## Step 2: Pick a product

Open the list **Products this MEHO can connect to** and click **Pick**
next to the product of your system.

- Your product is not in the list? Then no connector for it is installed.
  See [Connectors](../reference/connectors.md).
- The list says "Its credential is set up with the command line for now."?
  You can still add the target here. For Step 4, see
  [A connector without a credential form](#a-connector-without-a-credential-form).

## Step 3: Add a target

A target is one system that MEHO manages.

**First, let MEHO accept the address.** MEHO refuses a system on a private
address until your install allows its network. Most systems are on a
private address, so check this now:

- VMware appliance and Linux server:
  [The target networks](../install/form-2-linux-server.md#the-target-networks).
- Your Kubernetes:
  [Let MEHO accept targets on private addresses](../install/form-3-your-kubernetes.md#let-meho-accept-targets-on-private-addresses).

Then add the target:

1. Click the button **Add a ... target**. It names the product you picked.
   The form **Create target** opens.
2. Fill in **Name** and **Host**. The name is how people and agents call
   the system, and you cannot change it later. **Port** is already filled in
   when the connector has a usual port.
3. Fill in the fields with a star. They depend on the product, and each
   has a short help text.
4. Leave **Secret ref** empty. MEHO then makes the path for the credential
   itself. Only on an install with Google Secret Manager do you fill it in:
   see [Google Secret Manager](#google-secret-manager).
5. Click **Create**.

The target is made at once, with no approval, and its own page opens.

If the form shows an error under a field, fix the field and click
**Create** again. If the target is not made and you see no reason, or only
a message that the request failed, the address is the most likely cause:
check the allowed networks above.

For your next systems, use the page **Targets**, button **Add target**. It
takes you through the same work in three steps: the system, its login, and a
connection test. If the login is in your tenant's Vault folder already, pick
it there from a list. The test then starts by itself.

## Step 4: Store its credential

On the page of the target, find the card **Credential**. It shows where
the credential is stored and asks for exactly the fields that the
connector needs.

1. If the card offers more than one way to sign in, pick one.
2. Type the values, or pick a file for a long value such as a kubeconfig.
3. Click **Store credential**.

The card now says **Waiting for approval**. Nothing is stored yet. MEHO
keeps the value encrypted until a person approves.

**Approve it.** As an Admin you may approve your own request:

1. Click **Approve now** on the card. (An Operator sees **Open the request**
   instead.)
2. Check in the window that the request is yours and is for this target.
   The value itself is not shown.
3. Click **Approve**, then **Confirm approve**. Your normal sign-in is
   enough. If your install asks for a passkey to approve, your device asks
   for it now: see
   [Approving with a passkey touch](approvals-and-break-glass.md#approving-with-a-passkey-touch).

MEHO writes the credential at once. After some seconds the card says
**Credential stored**. MEHO never shows the value again.

To change the credential later, use the same card. The button is then
**Replace credential**. It replaces all the fields, so fill in every field
again.

| The card says | What to do |
|---|---|
| "This connector needs no credential." | Nothing. Go on with Step 5. |
| "Request denied", with `write_capability_denied` | Your login may not write to this path, so MEHO made no request. Ask an Admin to store the credential. On your own Vault, the Vault policy must allow the write. |
| "The request was rejected, so the credential is not stored." | Ask the person who rejected it for the reason, then store it again. |
| "The request ran out of time before the write ran, so the credential is not stored." | Store it again and approve it sooner. |
| "The approved write failed, so the credential is not stored." | Open the request on the page **Approvals** and read the error. On your own Vault, the approver also needs the right to write to this path. |
| "MEHO does not know if the approved write stored the credential" | Read the **Status** line of the card first. Store it again only when it says that no credential is stored. |
| "MEHO cannot tell if a credential is stored." | MEHO could not read the secret store. Read the message under the line. |

### A connector without a credential form

Some connectors have not told MEHO which fields they need. The card then
says "This connector is set up with the command line for now." Store the
credential with the recipe
[Store the credential through MEHO](targets-and-secrets.md#store-the-credential-through-meho).
Then come back to the page of the target and go on with Step 5.

### Google Secret Manager

On an install that keeps credentials in Google Secret Manager, MEHO cannot
store credentials yet. You make the secret yourself:

1. In Step 3, fill in **Secret ref** as `gsm:<project>/<secret>`. If you
   left it empty, click **Edit** on the page of the target and set it. MEHO
   reads only from the Google Cloud projects that your install allows.
2. Make the secret in that project with your Google Cloud tools. The card
   **Credential** names the secret and the project. The format is in
   [Google Secret Manager](targets-and-secrets.md#google-secret-manager-credentialbackend-gsm).
3. Go on with Step 5. No approval in MEHO is needed. "Get started" says
   "not known" for the credential until a first read worked.

## Step 5: Test the connection

On the page of the target, find the card **Test connection** and click
**Test connection**. MEHO does three things, one after the other. It stops
at the first one that fails and marks the rest as "not run". The test
changes nothing on the system.

**1. Credential.** Is a credential stored?

| It says | What to do |
|---|---|
| "No credential is stored at ..." | Do Step 4. If you did, check that the request was approved. |
| "This target has no credential stored: it has no secret path." | Click **Edit** and set **Secret ref**, or store the credential as in Step 4. |
| "The secret store refused MEHO the read of ..." | The login that MEHO uses for the secret store may not read this path. Ask the person who runs your Vault. |
| "MEHO could not read the details of the credential at ..." | Check that the secret store runs, then test again. |

**2. Product and version.** Does the system answer, and what is it? MEHO
stores the product and version on the target.

| It says | What to do |
|---|---|
| "MEHO could not reach the system at this address." | Check the host, the port, and the firewall between MEHO and the system. On your own Kubernetes, also check the network rule for the MEHO pod. |
| "MEHO did not call the address." | The address is not in the networks that MEHO accepts, or MEHO cannot look up the name. See the start of [Step 3](#step-3-add-a-target). |
| "The system refused the login." | The user name or the password is wrong. Store the credential again (Step 4). |
| "The login works, but this account may not read what the probe reads." | Give the account more read rights on the system, or use another account. |
| "MEHO could not trust the certificate of the system." | The console form has no certificate settings. Set them on the command line with `meho targets update`: `--tls-ca-pin` for the certificate authority to trust, and `--tls-server-name` when the certificate has another name than **Host**. That change waits for approval. |
| "MEHO could not read the secret of the target from the secret store." | Check that the secret store runs and that MEHO may read the path. On Google Secret Manager, check that the secret exists. |
| "No connector matches the product ..." | Click **Edit** and check **Product**. |

**3. First read.** MEHO runs one read that needs no approval.

| It says | What to do |
|---|---|
| "Pick one of the reads below. MEHO runs it on this target." | Not a failure. Click **Run** next to one of the reads. |
| "This connector has no read to test with. Steps 1 and 2 still count." | Not a failure. Run any operation on the page **Run operation** to finish. |
| "This read waits for approval, so it did not run." or "MEHO's policy refused this read." | A rule of your tenant holds the read back. Ask the Admin who made the rule, or run another read on the page **Run operation**. |
| "The system did not answer in time." | Check the address and the network, then test again. |
| "The system refused the login." | Store the credential again (Step 4). |

Fix the cause, then click **Test connection** again. You can do this as
often as you like.

## What is next

All three parts say "ok"? Then MEHO can work with your system, and **Get
started** shows Steps 2 to 5 as "done".

- Run more operations on the page **Run operation**:
  [Run your first operations](first-operations.md) explains how they are
  grouped and what the risk levels mean.
- Connect your AI agent: [Connect clients](../clients/index.md).
- Add the next system: click **Add the next target** on **Get started**.
