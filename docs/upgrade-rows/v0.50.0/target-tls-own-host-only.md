## Note
The TLS settings of a target (`verify_tls`, `tls_ca_pin`, `tls_server_name`) hold only for the target's own host and port. An `https` request to another host, for example a sign-in host, gets the normal certificate check of MEHO's trust store. On a Google Cloud target, Google's hosts get the normal certificate check too; the target's TLS settings do not apply to them. A failed certificate check on another host gets its own answer: its `extras` gain `port`, have no `remediation_ca_pin` and no `remediation_last_resort`, and `host` is the host that failed, not the target's host.

## Action
An install with a target whose TLS check is off or that has its own CA, and that signs in on a host under an internal CA, adds that CA to MEHO's trust store before the upgrade. A caller that reads `remediation_ca_pin` or `remediation_last_resort` reads them only for a failed check on the target's own host. Others: none.
