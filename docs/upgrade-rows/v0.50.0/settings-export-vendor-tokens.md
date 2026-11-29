## Note
The settings file export answers 409 `settings_export_refused` while a stored text (a target note, a target `extras` value or a convention) holds a vendor access token with a clear prefix (`ghp_...`, `glpat-...`, `AKIA...`, a chat or a payment token) or a link with a password (`user:password@`). The answer names the path of each such text, never the value. The settings import refuses the same texts.

## Action
Before the first export after the upgrade, move each named value into OpenBao, refer to it with `secret_ref`, and export again.
