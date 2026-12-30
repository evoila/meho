---
id: hetzner.vswitch.change-servers
title: Add servers to a vSwitch, or remove them
when_to_use: A dedicated server must join or leave a private network (vSwitch) at Hetzner, or a vSwitch change does not finish.
applies_to:
  - connector: hetzner
    versions: "*"
operations:
  - GET:/server
  - GET:/vswitch
  - GET:/vswitch/{vswitch-id}
  - POST:/vswitch/{vswitch-id}/server
  - DELETE:/vswitch/{vswitch-id}/server
---
Robot makes the change in the background. An answer without an error only
means that Robot has started. Steps 1 to 3 only read.

**Stop at the first login error.** After three wrong logins, Hetzner blocks
the address of MEHO for 10 minutes, for everyone. Do not try again. The user
must fix the login of the Robot web service first. It is not the login of the
Robot website.

## Names

- A server is its `server_number`, such as `321`. Do not use `server_name`:
  people type it, and two servers can have the same one.
- A vSwitch is its `id`, such as `4321`. The `vlan` is another number.

## Steps

1. **Find the servers.** Call `GET:/server`. Copy the `server_number`. Stop
   when `status` is not `ready` or `cancelled` is true. A long list comes as
   a link to the stored result: read it with `result_query`.
2. **Find the vSwitch.** Call `GET:/vswitch` and copy the `id`. The list may
   not name the servers, so no servers there does not mean that it is empty.
3. **Read it.** Call `GET:/vswitch/{vswitch-id}`. Each entry in `server` must
   have the `status` `ready`. When one is `in process`, wait: Robot refuses a
   second change.
4. **Preview it.** Call `preview_operation` with
   `{"vswitch-id": "4321", "body": {"server": [321]}}`. Check the vSwitch in
   `resolved_path` and the servers in `redacted_body`.
5. **Send it** with the same values. Put all servers in one call.
   - Add: `POST:/vswitch/{vswitch-id}/server`
   - Remove: `DELETE:/vswitch/{vswitch-id}/server`. The server loses this
     private network. First make sure that nothing on it still needs it.

   Both wait for approval. Send the call once and wait.
6. **Wait for the end.** Call `GET:/vswitch/{vswitch-id}` about once a minute.
   An added server must be `ready`. A removed one must be gone from the list.
7. **Set up the server.** Robot does not change the system on it. An added
   server needs a network interface with the `vlan` number and MTU 1400.
   After a removal, take that interface away.

## When it fails

| Answer | What to do |
|---|---|
| `VSWITCH_IN_PROCESS` | Another change still runs. Do step 3 until it is done. |
| `failed` as `status` of a server | Robot gave up. Report it. Do not send the call again on your own. |
| Status `denied` | An agent needs a grant for this call. Ask a person for it. |
| No answer, or a timeout | The change may run. Do step 3 before you try again. |

Robot takes 100 of these calls in an hour. This guide does not rename or
cancel a vSwitch. MEHO keeps those two switched off.
