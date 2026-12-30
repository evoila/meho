---
id: keycloak.user.find-sign-in-problem
title: Find out why a person cannot sign in
when_to_use: A person cannot sign in through Keycloak, or the login page says that the user name or password is wrong.
applies_to:
  - connector: keycloak
    versions: "*"
operations:
  - keycloak.user.list
  - keycloak.user.get
  - keycloak.user.lock_status
  - keycloak.realm.lock_settings
  - keycloak.events.list
  - keycloak.role_mapping.get
  - keycloak.admin_events.list
  - keycloak.user.enable
  - keycloak.user.reset_password
---
The login page says the same for a wrong password and for a locked account.
Find the cause first. Steps 1 to 5 only read.

## Steps

1. **Find the user.** Call `keycloak.user.list` with `username`. It matches
   a part of the name, so compare the whole name and copy the `id`. Say that
   the user is not there only when `complete` is true. All calls read one
   realm, the one of the target. The account can be in another realm.
2. **Read the account.** Call `keycloak.user.get` with the `id`. When
   `enabled` is false, the account is off. `requiredActions` lists what the
   person must do at the next login. When `credentialDates` has no entry for
   a password, Keycloak itself holds none: the person may sign in with an
   account from another login service or directory.
3. **Is it locked?** Call `keycloak.user.lock_status`. Also call
   `keycloak.realm.lock_settings`: when `bruteForceProtected` is false, the
   realm never locks, and `locked: false` tells you nothing.
4. **Read the failed logins.** Call `keycloak.events.list` with `user` set to
   the `id`, `type` set to `["LOGIN_ERROR"]` and a `dateFrom`. Read `error`
   and `clientId`. While `has_more` is true, raise `first` by `max`.
   `enabled: false` means that the realm saves no events. It does not mean
   that no login failed.
5. **No failed login?** The person may have typed another name: read the
   events again without `user`. Or the login works and the application
   refuses the person: call `keycloak.role_mapping.get` for the roles.

| `error` in the event | Cause |
|---|---|
| `invalid_user_credentials` | Wrong password or one-time code. |
| `user_temporarily_disabled` | Locked after too many failed logins. |
| `user_disabled` | The account is off. |
| `user_not_found` | Wrong name, or the account is in another realm. |

## Fix it

Each write waits for approval. Ask for the one that fits the cause.

- **Locked for a time:** wait. `waitIncrementSeconds` is the first wait, and
  it grows with each lock. A new password does not end the lock.
- **Account off:** find out why first. `keycloak.admin_events.list` can show
  who changed it. With `permanentLockout` true, too many failed logins turn
  it off too. Then call `keycloak.user.enable`.
- **Password forgotten:** store a new one in Vault. Call
  `keycloak.user.reset_password` with the user's `id` (or the exact
  `username`), the Vault path as `password_secret_ref` and `temporary: true`.
  Never paste a password.

Then repeat steps 2 and 3, and ask the person to sign in once.
