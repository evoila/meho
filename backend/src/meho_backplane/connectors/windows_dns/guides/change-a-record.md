---
id: windns.record.safe-change
title: Add, change or remove a DNS record on a Windows DNS server
when_to_use: Start here for any Windows DNS task, such as a new host name, a new address for a name or a name that gives a wrong answer.
applies_to:
  - connector: windns
    versions: "*"
operations:
  - windns.zone.list
  - windns.zone.get
  - windns.record.get
  - windns.record.add
  - windns.record.remove
  - windns.forwarder.list
---
A change is live for every client of this server at once.

## Read

1. **Find the zone.** Call `windns.zone.list`. When no zone fits the name,
   this server only passes the question on: see `windns.forwarder.list`.
2. **Read the zone.** Call `windns.zone.get`. `zone_type` must be `Primary`: a
   copy of a zone cannot be changed here. Note `soa_minimum_ttl_seconds`.
3. **Read the name.** Call `windns.record.get` with `zone` and `name`, and
   without `type`, so that you see every record there. Keep the answer. It is
   the way back.

No rows are not proof that the name is free: a read that fails gives no rows
too. Trust it only when step 2 worked and `windns.record.get` finds a name
that you know is in the zone.

## Add a new name

1. Preview the call with `preview_operation`.
2. Call `windns.record.add` with `type: A` and `ip`, or `type: CNAME` and the
   full name in `target`. It waits for approval.
3. Read the name again.

A name with a CNAME cannot have other records.

## Change or remove

`windns.record.remove` removes **all** records of that `type` at the name. It
cannot take out one value.

1. Call `preview_operation` for the removal and keep the `preview_hash`. The
   preview does not ask the DNS server, so it shows no values. MEHO reads them
   in step 3 and lists every value that goes away on the approval request.
2. Tell the approver about the gap. Between the removal and the add, the name
   does not exist. Clients can keep that answer for
   `soa_minimum_ttl_seconds`. Ask them to be ready for the second approval.
3. Call `windns.record.remove` with the same parameters and the
   `preview_hash` from step 1. It always waits for approval. When MEHO cannot
   read the values, it refuses the call: stop and find out why.
4. Call `windns.record.add` once for each value that must be there, also for
   the old ones that stay. Give the old `ttl` back.
5. Read the name again and compare it with the first answer.

Do not add the new address first: both are served then, and the removal takes
both.

## Quirks

- `name` is relative to the zone: `www`, not `www.example.test`. The zone
  itself is `@`.
- MEHO adds only A and CNAME records. Before you remove another type, ask a
  person how it comes back.
- An A record brings no reverse (PTR) record. Look in the reverse zone too.
- When `dynamic_update` is not `None`, a host can write its own record again.
- Clients keep the old answer until its TTL ends. A zone in Active Directory
  also needs time to reach the other DNS servers.
- After a failed change, read the name before you repeat it.
- A whole zone is a long list. Read it with `result_query`.
