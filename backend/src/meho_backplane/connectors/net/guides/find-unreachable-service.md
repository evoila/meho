---
id: net.service.find-unreachable
title: Find out why a service cannot be reached
when_to_use: A host, port or web address does not answer, or its certificate is refused, and nobody knows which part fails.
applies_to:
  - connector: net
    versions: "*"
operations:
  - net.dns_lookup
  - net.tcp_check
  - net.tls_inspect
  - net.http_probe
  - net.ping
  - net.trace
  - net.path_mtu
---
Every check here only reads and changes nothing. They all run from MEHO. What
MEHO can reach, the user may not reach, and the other way round.

## Read the answer first

- A failed check still has the status `ok`. Look at `resolved`, `connected`,
  `handshake` or `reachable`, and then at `reason`.
- The error `connector_probe_refused` means that MEHO may not test this
  address. Nothing was sent, so the state is unknown, not down. Ask an
  administrator to add the address to `MEHO_NETDIAG_PROBE_ALLOWLIST`.

## Steps

Go in this order and stop at the first step that fails.

1. **Name.** Call `net.dns_lookup` with `name`. Compare the addresses in
   `records` with what you expect. To compare two DNS servers, call it again
   with the IP address of the other one as `resolver`.
2. **Port.** Call `net.tcp_check` with `host` and `port`.
3. **Certificate.** Call `net.tls_inspect`. When `host` is an IP address, give
   the real name as `server_name`. Check `days_to_expiry`, `hostname_match`
   and who signed the certificate: `leaf.issuer`, the same as
   `chain[0].issuer`. `chain_complete: false` is normal: it only says that the
   server did not send the root certificate.
4. **Web.** Call `net.http_probe` with the full `url`. It gives the `status`
   and the `redirect_chain`, never the page. For a name that is not in DNS
   yet, put the IP address in `url` and the name in `host_header`.

| What you see | What it means |
|---|---|
| `nxdomain` | The name does not exist on that DNS server. |
| `servfail`, `no_resolver` | The DNS server has a problem, not the service. |
| `refused` | The host answers, but nothing listens on the port, or a firewall refuses it. |
| `timeout` | A firewall drops it, the host is down, or MEHO has no route. Go on below. |
| `tls_error` | The port is open, but it does not speak TLS, or the certificate is not trusted. Step 3 shows it. |
| `blocked_redirect` | The first host works. MEHO may not follow it to the next one. |
| `status` 500 or higher | The network is fine. Read the logs of the service. |

## After a timeout

- Call `net.ping`. `available: false` means that MEHO cannot ping at all. No
  answer proves nothing: many hosts drop pings.
- Call `net.trace`. The last hop with an `address` is the last one that
  answered. A hop with null in the middle is normal.
- Small requests work and large ones hang? Call `net.path_mtu` and compare
  `mtu` with the setting of the network card.

Test a host that must work on the same network too. When both fail, the way
there is broken and not the service.
