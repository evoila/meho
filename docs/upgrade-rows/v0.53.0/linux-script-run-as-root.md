## Note
A Linux script that runs as root is now its own operation, `linux.script.run_as_root`. It is `destructive`: a person approves each call, and no standing grant or run approval covers it. `linux.script.run` runs the script as the SSH login only and no longer takes `use_sudo`; a call with `use_sudo` is refused, also a request that waited from before the upgrade with `use_sudo` set. A grant now names each operation, so it can allow the run as the login and refuse the run as root.

## Action
Call `linux.script.run_as_root` with the same parameters, without `use_sudo`, where a call used `use_sudo: true`. Preview the call first and pass its `preview_hash`, as for every `destructive` call. Reject a request that waits with `use_sudo: true` and ask for it again with the new operation. A grant or agent rule that should cover root runs must name `linux.script.run_as_root`.
