## Note
`targets.remove` needs the `tenant_admin` role for every caller. The exception for a service login with a delete grant in sandbox mode is gone, with sandbox mode.

## Action
Give the login that removes targets the `tenant_admin` role, or let a tenant admin approve the call.
