---
id: bind9.record.safe-change
title: Find, check and change a DNS record in BIND
when_to_use: Start here for any BIND task, and before you add, move or delete an A or AAAA record.
applies_to:
  - connector: bind9
    versions: "*"
operations:
  - bind9.about
  - bind9.zone.list
  - bind9.zone.read
  - bind9.record.get
  - bind9.record.add
  - bind9.record.delete
  - bind9.record.remove
  - bind9.config.show
---
## Find it

1. `bind9.about` gives the version and shows that the server answers.
2. `bind9.zone.list` gives each zone with `type`, `file` and `view`. Change a
   record only where `type` is `master` or `primary`. On a `slave` or
   `secondary` zone, the next transfer from the primary overwrites the change.
3. `bind9.record.get` with `fqdn` and `type` asks the running server.
   `bind9.zone.read` with `zone` reads the zone file: all types, with `ttl`.
   A long list comes as a link to the stored result: read all of it with
   `result_query`. The sample is not the whole zone.

## Change an address

Add the new one first. Then no moment has no answer.

1. Read the name with `bind9.record.get` for `A` and for `AAAA`. Note every
   value and `ttl`.
2. `bind9.record.add` with `fqdn`, `ip` and `type`. It adds a value and keeps
   the old ones. Try the values with `preview_operation` first and show them to
   the user. The call normally waits for approval. Follow the next step in the
   answer; do not send the call a second time.
3. Check with `bind9.record.get`: both values are there. Test the service on
   the new address.
4. Call `preview_operation` for `bind9.record.delete` with `fqdn`, `type` and
   the old value as `rdata`. Keep the `preview_hash`.
5. Call `bind9.record.delete` with the same values and the `preview_hash`. A
   person always approves it. The approval request shows the record under
   `blast_radius`.
6. Read `deleted`. When it is false, nothing changed and `status` says why:
   `not_found`, `ambiguous` (give one of the `candidates` as `rdata`) or
   `unmanaged_zone`.
7. Check with `bind9.record.get` again. To undo it, add the old value again.

A write checks the zone, raises the serial and reloads the server by itself.
When a step fails, the old files come back.

## What goes wrong often

- `blast_radius_required`: no approval request was made. MEHO could not read
  the zone, or this server does not own it. The answer names the cause.
- No answer to a write: the state is unknown. Read the name before you try
  again.
- `bind9.record.remove` clears every A and AAAA value of the name. For one
  value, use `bind9.record.delete`. Both need a `preview_hash`.
- A zone with the same name in more than one `view` needs `view` in each
  write. Change each view that needs it. `bind9.record.get` asks from the
  server itself and sees only the view that fits it. `bind9.zone.read` takes
  no `view` and reads one of the files.
- Writes cover only A and AAAA. The PTR record for the way back, CNAME, MX
  and TXT are not changed: tell the person.
- Other DNS servers keep the old answer until its `ttl` is over. A correct
  answer here does not mean that every client has it.
- An empty `rows` means that the name has no such record. A failed call means
  unknown.
- A zone with `allow-update` or `update-policy` gets changes from other
  programs, such as DHCP. Check with `bind9.config.show` before you edit it.
