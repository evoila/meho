## Note
MEHO hides two more kinds of secret fields. Results, approval previews, audit rows and the call trace show `[REDACTED:param_name]` in place of the value of a field whose last word ends in `passwd` (`USERPASSWD`, `htpasswd`), and of a secret name with one more last word that has no letter from a to z (`token_#`). A last word that ends in `nopasswd`, the sudo option, stays readable (`NOPASSWD`, `sudo_nopasswd`).

## Action
Check scripts that read one of these fields from a result: they get the marker. A settings file that has such a name under a target's `extras` is refused by the settings check: store the value in OpenBao and use `secret_ref`, or use another key name when the value is not a secret (for example a file path).
