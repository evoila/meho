## Note
The `validate_command` of `linux.file.write` may run for 40 seconds. The write ends a check that runs longer, with its child processes (first the normal stop signal, and 5 seconds later the hard one for what still runs). It then puts the old content back as after a failed check (a new file is removed). The answer says `written: false` and `rolled_back: true`, and its `error` is the sentence "the check (validate_command) did not end within 40 seconds, so MEHO ended it and put the old content back (a new file is removed)". A write to a path under a write root that is not there on the host is an error with the sentence "the write root of the path is not there on the host, so nothing was changed".

## Action
Give `linux.file.write` a `validate_command` that ends within 40 seconds.
