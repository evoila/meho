## Note
A step that declares no effect counts as a write step, so a connector package must declare `effect="read"` on the read steps of its multi-step operations. A step counts as a read only when its own operation declares the effect `read`, `changes_rights=False` and a `credential` that is not `write` or `mint`; its name (`GET:` or `HEAD:`) no longer decides. The migration inventories (`<product>.migration.inventory`) declare their read steps, and a Reader runs them.

## Action
In a connector package, declare `effect="read"`, `changes_rights=False` and the `credential` on every step that only reads. Otherwise the preview, the Reader check and an agent's up-front step check count that step as a write.
