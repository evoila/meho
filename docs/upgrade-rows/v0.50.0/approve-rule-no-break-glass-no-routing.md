## Note
Break-glass self-approval and approver routing are gone: they no longer decide who may approve. `APPROVAL_ALLOW_SELF_APPROVAL` no longer lets a person approve their own change, and the own-approval rule for a token `caution` change is gone. The approve rule lets one person approve their own change up to the level their role allows, so MEHO does not ask for a second person.

## Action
Remove `APPROVAL_ALLOW_SELF_APPROVAL` from your values if you set it. To ask for a higher role at a level, add an `approvals.levels` entry to the policy file; a person who has that role can still approve their own request.
