---
id: vault.kv.replace-password
title: Replace a stored password without showing it
when_to_use: A password in Vault KV must change, and the product that uses it must get the same new value.
applies_to:
  - connector: vault
    versions: ">=1.18,<3.0"
operations:
  - vault.sys.health
  - vault.kv.read_hidden
  - vault.kv.generate
  - vault.kv.compare
  - vault.kv.versions
  - vault.kv.read
  - secret.move
---
Nobody needs to see the old or the new value. Do not call `vault.kv.read`
for this job.

The new password first goes into a second field. The old one stays in its
field until the product has accepted the new one. If you write over the old
field first and the product refuses the new value, no login works any more.

## Before you start

- Find every place that uses it: the product, and each system that signs
  in with it. They all need the new value.
- Know the rules of the product: the length and the special characters it
  takes.
- Call `vault.sys.health`. Stop when `ok` is not true.
- Call `vault.kv.read_hidden` with the path. It gives the field names and
  the `version`, never a value. Stop when the field you want to change is
  not there. The examples below use the field `password`.

## Steps

1. **Make the new value.** Call `vault.kv.generate` with the same `path`
   and the rules of the product. Give `password_new` as the `field`. It
   waits for approval. The other fields stay. `generated: false` means the field
   already held a value and nothing changed: find out whose it is before you
   go on.
2. **Set it on the product.** Use the operation of that product that takes
   the password as a reference to the path and the field `password_new`.
   Never paste a value.
3. **Test the new login** on the product. If it fails, stop here. The field
   `password` still holds the old value.
4. **Put the new value in its field.** Call `secret.move` from the field
   `password_new` to the field `password` of the same path, with
   `merge: true`. It waits for approval. Without `merge`, Vault keeps only
   the moved field and the other fields of the secret are gone from the
   current version.
5. **Check it.** Call `vault.kv.compare` with both fields. `same` must be
   true. `found: false` with the reason `forbidden` means that you may not
   read that copy. It does not mean that the values differ.
6. **Update every other copy**, then compare each one too.

## What goes wrong often

- Systems that read the password only at start keep the old one until they
  restart.
- The old value stays in the version history. `vault.kv.versions` shows
  which versions exist. When the old password leaked, it is safe only once
  the product refuses it.
- A failed call is not an answer. When Vault does not answer, the state is
  unknown: read the version again before you repeat a write.
