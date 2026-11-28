## Note
The BIND9 operations `bind9.record.get`, `bind9.record.add`, `bind9.record.remove` and `bind9.record.delete` (the `fqdn` parameter) and `bind9.config.apply_views` (the `verify_fqdn` parameter) take only a plain DNS name: letters, digits, `-`, `_`, `.` and `*`, not starting with `-`. A trailing `.` stays allowed. MEHO refuses another value with `invalid_params` before it sends a command or stores an approval request.

## Action
Check that scripts and agents pass plain DNS names (for example `www.example.test` or `*.example.test`) to these parameters. No schema action.
