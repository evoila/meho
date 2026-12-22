## Note
Audit rows always link to their uploaded agent session. `AUDIT_SESSION_LINKS` is gone. MEHO no longer reads it; at start it writes a `removed_install_variable` warning when it is still set.

## Action
Remove `AUDIT_SESSION_LINKS` from `extraEnv`.
