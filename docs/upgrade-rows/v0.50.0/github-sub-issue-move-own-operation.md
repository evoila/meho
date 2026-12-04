## Note
**Action needed.** `replace_parent` moved to its own operation. `gh.composite.sub_issue_add` now only links an issue that has no parent. It refuses an issue that already has a parent, and it refuses a call that sends `replace_parent` as `invalid_params`. Both refusals name the new operation `gh.composite.sub_issue_move`, which moves an issue under another parent.

## Action
Change each runbook, script or agent prompt that calls `gh.composite.sub_issue_add` with `replace_parent`: call `gh.composite.sub_issue_move` with the same parameters, without `replace_parent`. No schema action.
