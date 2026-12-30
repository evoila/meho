---
id: rke2.node.safe-change
title: Check an RKE2 node, and change its config or join token safely
when_to_use: Start here for any RKE2 node task, such as an API server that does not answer, a config change, a restart or a new join token.
applies_to:
  - connector: rke2
    versions: "*"
operations:
  - rke2.about
  - rke2.node.service.status
  - rke2.posture.show
  - rke2.node.config.get
  - rke2.node.config.update
  - rke2.node.service.restart
  - rke2.etcd-snapshot.list
  - rke2.etcd-snapshot.save
  - rke2.token.rotate
---
One target is one node, not the cluster.

## Check a node

1. `rke2.node.service.status` works also when the Kubernetes API is down. The
   unit with `load_state: loaded` tells the role: `rke2-server` or
   `rke2-agent`. A `restart_count` that grows means that it crashes again and
   again.
2. `rke2.about` gives the RKE2 version and the system of the node.
3. `rke2.posture.show` gives the file modes and says if the join token file
   exists. `unknown` means that the login may not look. It is not `absent`.

## Change the config

Each call below waits for approval, except the list and the status.

1. **Save.** Call `rke2.etcd-snapshot.save` on a server node, then
   `rke2.etcd-snapshot.list`. The new snapshot must be in the list. A node
   with an external database is refused: save that database its own way.
2. **Read.** Call `rke2.node.config.get`.
3. **Change.** Call `rke2.node.config.update` with only your keys in `patch`.
   A key replaces its whole old value: for a list such as `tls-san`, send the
   old entries too. `semantics: replace` drops every key you leave out.
4. **Restart.** The change does nothing before that. Call
   `rke2.node.service.restart` with the `unit` of this node.
5. **Check.** `is_active` must be true. Call `rke2.node.service.status` twice,
   a minute apart: `restart_count` must stay the same.

Do one node at a time, and server nodes first. Go on only when the node is
healthy again. With three server nodes, etcd stops when two are down.

## Replace the join token

`rke2.token.rotate` runs on one server node and cannot be undone. Plan the
next steps with a person before you ask for it:

1. Save a snapshot. It can be restored only with the old token, so a person
   must keep that one too.
2. Call `rke2.token.rotate`. The answer has `token_ref`, the place in Vault,
   never the token. When `token_ref` is null, stop and tell a person.
3. A person puts the new token on every other node that used the old one and
   restarts it. Do not send a token in `patch`: it would be kept in the
   approval request.
4. Save a new snapshot. It belongs to the new token.

## Quirks

- `rke2.node.config.update` and `rke2.node.service.restart` need root as the
  SSH login. The snapshot operations and `rke2.token.rotate` can use sudo.
- `rke2.token.rotate` refuses some old RKE2 versions, because there it can
  lock nodes out.
- A failed call is not an answer. Read the state again before you repeat it.
