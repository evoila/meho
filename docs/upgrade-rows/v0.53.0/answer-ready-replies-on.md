## Note
The switch `JSONFLUX_ANSWER_READY` is gone and its behaviour is now always on: a large answer that MEHO stores behind a handle also carries `counts` (how many rows have each value of a short column) and, when it fits, `items` (every row in 1 to 3 short columns, in place of the sample rows), and the handle has one short line on how to read more in place of two long texts. A credential-class operation keeps the old reply. MEHO no longer reads the variable; at start it writes a `removed_install_variable` warning when it is still set.

## Action
Remove it from `extraEnv`.
