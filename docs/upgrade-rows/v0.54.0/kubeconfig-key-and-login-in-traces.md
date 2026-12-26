## Note
MEHO hides two more secrets. The private key of a kubeconfig (`client-key-data`) shows as `[REDACTED:param_name]` or `[REDACTED:kubeconfig]` in results, approval previews, audit rows, error texts and call traces, in JSON and in YAML. A stored call trace shows `[REDACTED:target_secret]` where a system repeats the login of its target.

## Action
Check scripts that read `client-key-data` from a result: they get the marker. Read the kubeconfig through its secret reference. Traces stored before the upgrade keep their text until their keep time ends.
