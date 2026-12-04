## Note
The answer of a failed secret read changed: it holds the kind of the error and a fixed message. An HTTP error of the secret store gives its HTTP status with the same fixed message. With `TARGETS_PROBE_REASON` off, a secret store error that the connector lets out of a probe keeps the status and error class of v0.49.0, and its message is MEHO's fixed message in place of the store's text. During a probe, the server log holds no text of the secret store's error. While the secret store is down, the stored probe result of a target stays.

## Action
None.
