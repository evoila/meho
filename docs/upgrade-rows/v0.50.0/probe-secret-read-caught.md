## Note
The answer of a failed secret read changed: it holds the kind of the error and a fixed message. An HTTP error of the secret store gives its HTTP status with the same fixed message. During a probe, the server log holds no text of the secret store's error. While the secret store is down, the stored probe result of a target stays.

## Action
None.
