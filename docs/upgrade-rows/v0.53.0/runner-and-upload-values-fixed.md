## Note

`MEHO_RUNNER_KEY_DIR`, `MEHO_RUNNER_SPOOL_DIR`, `MEHO_RUNNER_SPOOL_MAX_FILES`, `MEHO_RUNNER_TICK_INTERVAL_SECONDS`, `MEHO_RUNNER_VAULT_TIMEOUT_SECONDS`, `SESSION_STORE_MAX_UPLOAD_BYTES` (`config.sessionStore.maxUploadBytes`), `SESSION_STORE_MAX_UNPACKED_BYTES` (`config.sessionStore.maxUnpackedBytes`), `SESSION_STORE_MAX_FILES` (`config.sessionStore.maxFiles`), and `KB_SIMILAR_MIN_SCORE` are now fixed at their defaults (`/var/lib/meho/runner-key`, `/var/lib/meho/runner-spool`, 1000, 60 s, 10 s, 25 MiB, 64 MiB, 2000, and 0.85).

## Action

On a runner with another key folder, mount its volume at `/var/lib/meho/runner-key` before updating; remove these variables from `extraEnv` or runner env and remove the three keys from `config.sessionStore` in your Helm values file.
