## Note
A target page of the web console has a new address: `/ui/connectors/target/<name>` instead of `/ui/connectors/<name>`. A target named `create`, `import`, `overrides` or `registry` now opens its own page too. The old address of any other target page redirects to the new one.

## Action
Reload console pages that were open during the upgrade; the buttons of an old target page use the old address. If a proxy or a monitor names the old address of a part of a target page (for example `/probe`), change it to the new one.
