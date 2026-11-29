## Note
With `RUNNER_CHECKS_ENABLED=true`, MEHO counts a refused runner result once, also with more than one MEHO process, and a runner tells MEHO about the batches it set aside, also after a restart. Migration `0196` adds the table `runner_refused_results`, the refused runner results that MEHO has counted. When MEHO answers a notice post 3 times in a row with a client error, over at least 5 minutes, the runner drops those notices and logs `runner_set_aside_notices_dropped`; with `RUNNER_CHECKS_ENABLED` on, the clean-up job removes the rows of `runner_refused_results` after `RUNNER_CHECK_RESULTS_RETENTION_DAYS` (`0` keeps all). See https://evoila.github.io/meho/latest/guides/satellite-gateway/#checks-that-run-at-a-site.

## Action
None. The migration runs at start. Update the runners after MEHO, so that each runner reports its set-aside batches.
