## Note
The BIND9 operations `bind9.record.get`, `bind9.record.add`, `bind9.record.remove` and `bind9.record.delete` (the `fqdn` parameter) and `bind9.config.apply_views` (the `verify_fqdn` parameter) take only a plain DNS name: letters, digits, `-`, `_`, `.` and `*`, not starting with `-`. A trailing `.` stays allowed. The rule refuses two normal DNS forms: a reverse name with a `/` (for example `0/26.2.0.192.in-addr.arpa`) and an IDN in Unicode form (write it as `xn--...`). Every `dig` command puts the name right after `-q`, so a one-label name such as `IN` is read as a name. MEHO refuses another value with `invalid_params` before it sends a command or stores an approval request.

## Action
Check that scripts and agents pass plain DNS names (for example `www.example.test` or `*.example.test`) to these parameters, and IDNs in their `xn--` form. No schema action.
