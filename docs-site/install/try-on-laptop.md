# Try MEHO on your laptop

This page is for MEHO 0.50.0 and newer. With release v0.49.0, all steps
work too, with two differences: Step 5 reads the certificate from
another place (the step says how), and the `--ca-file` way in Step 6 is
missing. Releases before v0.49.0 were not tested with this page.

This page starts MEHO on your laptop in a small Kubernetes cluster made
with [kind](https://kind.sigs.k8s.io/). At the end you are logged in
with the `meho` command line tool, and `meho status` is green. Run the
commands in order, in one terminal.

The Helm chart brings its own PostgreSQL (the database), Keycloak (the
login server) and OpenBao (the password safe). You need nothing outside
your laptop.

This setup is for trying MEHO only. It has a self-signed certificate
and a name that only your laptop knows. For a real install, see
[Which install form is right for you?](which-form.md).

## What you need

- **An authenticator app on your phone**, for example Google
  Authenticator, Microsoft Authenticator or FreeOTP. The first login
  asks you to set it up. MEHO then asks for a code from it at every
  login.
- **macOS or Linux**, on x86-64 or ARM (for example Apple silicon).
- **Docker**, running. Give it at least 4 CPUs, 8 GB of memory and
  25 GB of free disk. On Docker Desktop, set this under Settings,
  Resources. Docker may show a bit less than you set, for example
  7.75 GiB for 8 GB. That is enough: an install test of v0.50.0 ran
  with 7.75 GiB.
- **The ports 80 and 443 of your laptop are free.** kind passes them to
  the cluster. Stop any local web server that uses them.
- These tools on your `PATH`:
    - [kind](https://kind.sigs.k8s.io/docs/user/quick-start/#installation)
    - [kubectl](https://kubernetes.io/docs/tasks/tools/)
    - [Helm](https://helm.sh/docs/intro/install/) 3.8 or newer
    - `curl` and `uuidgen` (both come with macOS and most Linux systems)
- **A user that may run `sudo`**, to install the CLI, and maybe for one
  line in your hosts file (Step 3).
- **About 30 minutes.** The first start of MEHO takes up to 15 minutes.

## Step 1: Make the cluster

The cluster passes the ports 80 and 443 of your laptop (only on
`127.0.0.1`) to the cluster's node:

```bash
cat > kind-meho.yaml <<'EOF'
kind: Cluster
apiVersion: kind.x-k8s.io/v1alpha4
nodes:
  - role: control-plane
    extraPortMappings:
      - containerPort: 80
        hostPort: 80
        listenAddress: "127.0.0.1"
      - containerPort: 443
        hostPort: 443
        listenAddress: "127.0.0.1"
EOF
kind create cluster --name meho --config kind-meho.yaml
```

kind also sets `kubectl` to use the new cluster. The node is `NotReady`
for some seconds after that. Wait until it is `Ready`:

```bash
kubectl wait --for=condition=Ready node --all --timeout=120s
```

It prints `condition met`.

## Step 2: Install the ingress controller

The ingress controller takes the web traffic that comes in and sends it
to MEHO and to the login server. This page uses
[ingress-nginx](https://kubernetes.github.io/ingress-nginx/), because
the MEHO chart is set up for it by default. It listens on the ports 80
and 443 of the node:

```bash
helm upgrade --install ingress-nginx ingress-nginx \
  --repo https://kubernetes.github.io/ingress-nginx \
  --version 4.15.1 \
  --namespace ingress-nginx --create-namespace \
  --set controller.hostPort.enabled=true \
  --set controller.service.type=ClusterIP \
  --wait --timeout 5m
```

## Step 3: Give MEHO a name

MEHO answers at `https://meho.localhost`. On macOS and on most new
Linux systems, a name that ends in `.localhost` already points to your
laptop. Check it first:

```bash
ping -c 1 meho.localhost
```

If the first line shows `127.0.0.1`, skip the rest of this step. Step 1
opens the ports only on `127.0.0.1`, so the name must point to exactly
this address. If the first line shows another address (for example
`::1`), or `ping` says that it does not know the name, point the name at
`127.0.0.1` with one line in your hosts file:

```bash
echo "127.0.0.1 meho.localhost" | sudo tee -a /etc/hosts
```

## Step 4: Install MEHO

Find the newest release, and make an id for your first tenant (the
group of people and systems MEHO keeps apart from others). Keep the
id: an upgrade of this install needs the same one.

```bash
TAG=$(curl -fsSL https://api.github.com/repos/evoila/meho/releases/latest \
  | sed -n 's/.*"tag_name": *"\([^"]*\)".*/\1/p')
if [ -z "$TAG" ]; then
  echo "The release lookup failed. Check the network and run this step again." >&2
else
  TENANT=$(uuidgen | tr 'A-Z' 'a-z')
  echo "MEHO $TAG, tenant $TENANT"
fi
```

If it prints that the release lookup failed, stop here. The next
commands need the release tag. Check that your laptop can reach
`api.github.com`, then run the block above again. GitHub also answers
only a limited number of lookups per hour. If the network works, wait
some minutes and run the block again.

If the tenant id after `tenant` is empty, the command `uuidgen` is
missing. Install it, then run the block above again.

The release tag starts with `v` (for example `v0.49.0`). The chart
version and the CLI file name leave the `v` out, so those commands use
`${TAG#v}`. The image tag and the download address keep the `v`, so
they use `$TAG`.

Write the values file for the chart. It is the same as
[`deploy/values-examples/values-kind.yaml`](https://github.com/evoila/meho/blob/main/deploy/values-examples/values-kind.yaml)
in the repository, without its comments:

```bash
cat > values-kind.yaml <<'EOF'
image:
  tag: "<REPLACE: a release tag, for example v1.2.3>"
ingress:
  enabled: true
  className: nginx
  host: meho.localhost
  tls:
    enabled: true
    secretName: ""
networkPolicy:
  ingressControllerNamespace: ingress-nginx
coreKeycloak:
  hostname: meho.localhost
  firstTenantId: "<REPLACE: a new UUID>"
uiConsole:
  enabled: true
  secretName: meho-core-ui-auth
config:
  uiKeycloakClientId: meho-web
EOF
```

The two `<REPLACE: ...>` values come from the command line. Install, and
wait until every part is ready. This takes up to 20 minutes, so the
command waits that long:

```bash
if [ -z "$TAG" ]; then
  echo "The release lookup failed, so run the lookup block of step 4 again." >&2
elif [ -z "$TENANT" ]; then
  echo "The tenant id is empty, so install uuidgen and run the lookup block of step 4 again." >&2
else
  helm upgrade --install meho oci://ghcr.io/evoila/meho-chart \
  --version "${TAG#v}" \
  --namespace meho --create-namespace \
  -f values-kind.yaml \
  --set image.tag="$TAG" \
  --set coreKeycloak.firstTenantId="$TENANT" \
  --wait --wait-for-jobs --timeout 20m
fi
```

What happens:

1. A setup job makes every password and key.
2. PostgreSQL, Keycloak and OpenBao start. More setup jobs set up
   OpenBao and make the first logins in Keycloak.
3. MEHO sets up its database and starts. On the first start it loads
   its list of operations first. A MEHO pod that is `Running` but not
   `Ready` for some minutes is normal.

To watch it from a second terminal: `kubectl -n meho get pods -w`.

## Step 5: Check that MEHO answers

The install made a self-signed certificate for `meho.localhost`. Save
the certificate of the authority that signed it (it is in the ConfigMap
`meho-core-ca`, because it is not secret), and ask MEHO for its health:

```bash
kubectl -n meho get configmap meho-core-ca -o jsonpath='{.data.ca\.crt}' > meho-ca.crt
curl -fsS --cacert meho-ca.crt https://meho.localhost/healthz; echo
```

It prints `{"status":"ok"}`.

The ConfigMap `meho-core-ca` comes with MEHO 0.50.0. With v0.49.0, the
first command says that the ConfigMap is not found. The certificate is
then only in the Secret `meho-core-tls`. Save it from there, and run the
`curl` command again:

```bash
kubectl -n meho get secret meho-core-tls -o jsonpath='{.data.ca\.crt}' | base64 -d > meho-ca.crt
curl -fsS --cacert meho-ca.crt https://meho.localhost/healthz; echo
```

## Step 6: Trust the certificate

The `meho` CLI and your browser trust only the authorities in the trust
store of your system. Add the file `meho-ca.crt` to it. It is valid
only for this test install.

On macOS:

```bash
security add-trusted-cert -k ~/Library/Keychains/login.keychain-db meho-ca.crt
```

macOS asks for your password to change the trust settings.

On Ubuntu or Debian:

```bash
sudo cp meho-ca.crt /usr/local/share/ca-certificates/meho-ca.crt
sudo update-ca-certificates
```

On Fedora or RHEL:

```bash
sudo cp meho-ca.crt /etc/pki/ca-trust/source/anchors/meho-ca.crt
sudo update-ca-trust
```

Chrome, Edge and Safari use this trust store too. Firefox on Linux has
its own: import `meho-ca.crt` under Settings, Privacy & Security,
Certificates, or accept the warning when Firefox shows it.

If you may not change the trust store of your laptop, skip the commands
above. In Step 8, log in with
`meho login https://meho.localhost --ca-file meho-ca.crt` instead (a
CLI of MEHO 0.50.0 or newer has this option). The CLI saves the full
path of the file and trusts it again for each later command against
this MEHO, so keep the file where it is. Your browser does not know the
file: it shows a certificate warning for `meho.localhost`, which you
accept for this test install only.

## Step 7: Install the CLI

```bash
OS=$(uname -s | tr 'A-Z' 'a-z')
case "$(uname -m)" in
  x86_64|amd64) ARCH=amd64 ;;
  arm64|aarch64) ARCH=arm64 ;;
  *) ARCH="" ;;
esac
if [ -z "$ARCH" ]; then
  echo "The meho CLI has no build for this processor type: $(uname -m)." >&2
elif [ -z "$TAG" ]; then
  echo "The release lookup failed, so run the lookup block of step 4 again." >&2
else
  TARBALL="meho_${TAG#v}_${OS}_${ARCH}.tar.gz"
  if curl -fsSLO "https://github.com/evoila/meho/releases/download/${TAG}/${TARBALL}" \
    && curl -fsSLO "https://github.com/evoila/meho/releases/download/${TAG}/SHA256SUMS"; then
    if ! grep " ${TARBALL}\$" SHA256SUMS > meho.sha256; then
      echo "The checksum file does not list ${TARBALL}. Do not install this file." >&2
    elif sha256sum -c meho.sha256 2>/dev/null || shasum -a 256 -c meho.sha256; then
      tar xzf "$TARBALL" meho
      sudo install -m 0755 meho /usr/local/bin/meho
      which meho
      meho --version
    else
      echo "The checksum does not match. Do not install this file." >&2
    fi
  else
    echo "The download failed. Check the network and run this block again." >&2
  fi
fi
```

The CLI has builds for x86-64 and ARM64 only. On another processor
type, the block prints that there is no build, and installs nothing.

`which meho` prints `/usr/local/bin/meho`. If it prints another path,
another `meho` comes first on your `PATH`. Then type
`/usr/local/bin/meho` instead of `meho` in the rest of this page. This
runs the copy you just installed, and you delete nothing.

The CLI is installed only when the download works and the checksum
matches. If the download fails, the block says so: check that your
laptop can reach `github.com`, then run the block again. If the
checksum does not match, the block says so and installs nothing. Then
run the block again: it downloads the file again. If the block says that
the checksum file does not list the file, a new download does not help,
because the list of that release has no line for it. Do not install the
file, and [report it](https://github.com/evoila/meho/issues).

## Step 8: Log in

The install made a first login, `admin`, with a temporary password.
Show the password:

```bash
kubectl -n meho get secret meho-core-first-login \
  -o jsonpath='{.data.admin_password}' | base64 -d; echo
```

Then log in:

```bash
meho login https://meho.localhost
```

The CLI prints two addresses and a short code.

1. Open the first address in your browser. It has the code in it. Or open
   the second, short address and enter the code.
2. Log in as `admin` with the password from above.
3. **Set up your authenticator app.** Scan the QR code with the app and
   enter the code it shows.
4. **Set a new password.**
5. **Fill in your name and email.** Use an email on a normal domain,
   such as `you@example.com`. MEHO refuses an email that ends in
   `.local` or `.test`.
6. **Save the recovery codes.** Keycloak shows twelve codes once. Each
   works one time, instead of the code from the app.
7. If the page asks you to grant access, click Yes.

The CLI then says that you are logged in.

## Step 9: Check the whole chain

```bash
meho status
```

`meho status` shows who you are, and checks the password safe, the
database and MEHO's own readiness. Check these lines of its output:

- `Logged in as ...` names you.
- `Vault: reachable, read OK` (the password safe).
- `DB:    migrated, revision ...` (the database).
- `Readiness: ready ...` (MEHO itself).

Read the lines, not only the exit code: `meho status` also ends with
exit code 0 when one of these lines says that a check failed.

The web console is at <https://meho.localhost/ui/>. Log in there with
the same `admin` login.

!!! note "The lines `dns`, `certificate` and `network` of `meho status --first-start` are not green here"

    `meho status --first-start` lists more checks for a real install.
    On a laptop, the line `dns` is red. While it is red, the lines
    `certificate` and `network` are skipped. Only your laptop knows
    the name `meho.localhost`. MEHO checks the name from inside the
    cluster, where it is not known. This does not stop your test.

## Next steps

- [Add your first system in the web console](../guides/first-system-in-the-console.md).
- Connect an AI client: see [Connect clients](../clients/index.md). The
  Claude Code plugin and the Claude Desktop bundle need the file
  `meho-ca.crt` too.
- Run your first operations: see
  [First operations](../guides/first-operations.md).

## Upgrade to a newer release

Read [Upgrades](upgrades.md) first. It says what an upgrade does, and
lists what changes in each release.

1. Run the lookup block of Step 4 again. It sets `TAG` to the newest
   release. It also makes a new tenant id, which you must not use.
2. Set `TENANT` back to the id you kept in Step 4. If you lost it,
   `helm get values meho -n meho` prints it under `coreKeycloak`, as
   `firstTenantId`.

    ```bash
    TENANT=<the tenant id you kept>
    ```

3. Run the install command of Step 4 again. Because it is
   `helm upgrade --install`, it upgrades the install you have.
4. Run Step 7 again, so the CLI has the same release as MEHO.

## Remove everything

```bash
kind delete cluster --name meho
```

Then undo the changes on your laptop:

- If you added it in Step 3, remove the line `127.0.0.1 meho.localhost`
  from `/etc/hosts`. On macOS:
  `sudo sed -i '' '/^127\.0\.0\.1 meho\.localhost$/d' /etc/hosts`.
  On Linux:
  `sudo sed -i '/^127\.0\.0\.1 meho\.localhost$/d' /etc/hosts`.
- If you added it in Step 6, remove the certificate from the trust
  store. Skip this if you used `--ca-file` instead. On macOS:
  `security delete-certificate -c "MEHO install CA" ~/Library/Keychains/login.keychain-db`.
  On Ubuntu or Debian:
  `sudo rm /usr/local/share/ca-certificates/meho-ca.crt && sudo update-ca-certificates --fresh`.
  On Fedora or RHEL:
  `sudo rm /etc/pki/ca-trust/source/anchors/meho-ca.crt && sudo update-ca-trust`.
- Remove the login that the CLI saved. The CLI has no logout command.
  It keeps a settings file with the address of MEHO and the full path
  of `meho-ca.crt`, and it keeps your login tokens. `meho login`
  printed where the tokens are. The CLI also makes an empty lock file
  next to each file. This command removes the files and their lock
  files, and skips a file that is not there:

    ```bash
    rm -f ~/.config/meho/config.json ~/.config/meho/config.json.lock \
      ~/.config/meho/credentials.json ~/.config/meho/credentials.json.lock
    ```

    If `meho login` said "OS keyring" (this can happen on Linux), the
    tokens are in the keyring. Remove them there too:
    `secret-tool clear service meho username https://meho.localhost`.

    Do not remove the whole folder `~/.config/meho`. Other MEHO clients
    may keep a file there, for example `plugin.env` of the Claude Code
    plugin. If you use the CLI with another MEHO too, log in to it again
    after this.

- Remove the file `meho-ca.crt`. Run this in the folder where you ran
  Step 5: `rm meho-ca.crt`.
- Remove `/usr/local/bin/meho` if you do not want the CLI any more.

A new install makes a new certificate. If you use the trust store,
trust the new `meho-ca.crt` then, and remove the old one.

## If something goes wrong

- **`kind create cluster` fails with "address already in use".** Another
  program uses the port 80 or 443. Stop it, run
  `kind delete cluster --name meho`, and start Step 1 again.
- **`helm upgrade --install meho` stops at the time limit.** Look at
  the pods: `kubectl -n meho get pods`. A pod in `Pending` often means
  that Docker has too little memory or CPU. A pod in `ImagePullBackOff`
  means the laptop cannot download an image. Fix it and run the same
  install command again.
- **`curl` says "Could not resolve host" or "Failed to connect".** The
  message names the host. For `meho.localhost`, "Could not resolve host"
  means that the hosts line of Step 3 is missing. "Failed to connect"
  means that nothing answers at the address: most often the cluster is
  not running. `curl` 7.85.0 and newer finds `meho.localhost` without a
  hosts line, so there a missing line is not the reason. Your browser and
  the CLI can still need it. Do both checks, in this order. First, do the
  `ping` check of Step 3. Then, in every
  case, run `docker ps -a --filter name=meho-control-plane`. Its
  `STATUS` says `Up ...` when the cluster runs, and `Exited ...` when
  it is stopped. No container in the list means that the cluster is
  gone. For a cluster that is not running, this page has one tested way
  back: [Remove everything](#remove-everything), then start Step 1
  again. This erases your local install. For
  `api.github.com` (Step 4) or `github.com` (Step 7), your laptop cannot
  reach GitHub. Check the network and run the step again.
- **`meho login` stops with a certificate error.** The file `meho-ca.crt`
  is not in the trust store of your system and you did not pass
  `--ca-file` (Step 6), or it is the file of an older install.
- **More help:** [Common problems](common-problems.md).
