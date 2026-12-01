## Note
An operation answer and a trace now hide a password that stands as one plain word on a command line, for example in a log line or a process list: after an option such as `--password`, `sshpass -p`, `mysql -p`, `sqlcmd -P`, `ldapsearch -w`, `curl -u user:` or `smbclient -U user%`, or after a name such as `DB_PASS=`. The answer shows `[REDACTED:command_line_secret]` in place of the password; the option name and the other words stay. This is on for everyone, because it only replaces a secret value with a fixed mark. See https://github.com/evoila/meho/blob/main/docs/codebase/redaction.md.

## Action
None.
