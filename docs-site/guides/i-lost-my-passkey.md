# I lost my passkey

This page is for a person who lost a device with a passkey, for example a
phone, and for the admin who helps. There is no emergency switch that
approves without a passkey. You remove the lost passkey and add a new one.

## The two kinds of passkey

You may have both on the lost device. Remove both.

| Passkey | What it does | Where it is kept |
|---|---|---|
| Sign-in passkey | Signs you in | Keycloak |
| Approval passkey | Approves a request with a touch | Your MEHO account page |

Removing one does not remove the other. An admin who deletes your passkey
in the Keycloak admin console has **not** removed your approval passkey.

## If you can still sign in

Use another device, with your password and your one-time code, or with a
passkey on that device.

1. Open your MEHO account page, `https://<meho-host>/ui/account`.
2. Under **Active sessions**, click **Revoke others**. The lost device may
   still be signed in, and this signs it out.
3. Under **Approval passkeys**, remove the passkey of the lost device. The
   list shows one tenant. If you work in several tenants, switch to each
   one and do this again.
4. Open the Keycloak account page of your MEHO,
   `https://<meho-host>/auth/realms/meho/account`. Under **Account
   security → Signing in**, delete the passkey of the lost device. Under
   **Account security → Device activity**, sign out the other devices.
5. On your new device, add a new
   [approval passkey](approvals-and-break-glass.md#add-your-passkey) and a
   new [sign-in passkey](phone-and-laptop.md#add-a-passkey-once-per-device).

If you sign in through your company login, your sign-in passkey belongs to
the company login. Ask your company's help desk to remove it. Steps 1 to 3
are the same.

## If you cannot sign in

Ask an admin. On the MEHO appliance and on the Linux server install, the
admin runs this command on the server:

```bash
sudo meho-host reset-second-factor --passkeys <user>
```

The command:

- removes every passkey of the person in Keycloak;
- removes every approval passkey of the person in MEHO, in every tenant;
- signs the person out of Keycloak and of the web console on every device;
- writes a row into the MEHO audit of each tenant of the person. An admin
  finds it with `meho audit query --op-id meho-host.reset-second-factor`.

The password, the one-time code and the recovery codes stay. If the
one-time code app was on the same device and the recovery codes are gone
too, run the command a second time without `--passkeys` (see
[A person lost the one-time code app](../install/form-2-linux-server.md#a-person-lost-the-one-time-code-app)).

The command first signs in to Keycloak and looks up the person there,
because MEHO stores the approval passkeys under the person's Keycloak id.
If that fails, it says "Nothing was changed", and **the approval passkeys
still work**.

If Keycloak fails after that, the command still removes the approval
passkeys, says what is missing and ends with exit code 1.

In both cases, run it again when Keycloak works: it is safe to run twice.

**On your own Kubernetes** there is no `meho-host` command. A Keycloak
admin does this in the Keycloak admin console:

1. **Users → the person → Credentials**: delete the passkeys.
2. **Users → the person → Sessions**: sign out all sessions.
3. If the person also has no other way in, set a new temporary password.

The person then signs in and does steps 1 to 3 and 5 of
[If you can still sign in](#if-you-can-still-sign-in). Until then the
approval passkey of the lost device is still stored in MEHO.

## While you have no passkey

- You can approve `safe` and `caution` requests as always, and reject any
  request.
- When your MEHO requires the touch, you cannot approve `dangerous` and
  `destructive` requests, or a change of rights at any level. Ask another
  person who may approve them.
- A new approval passkey counts as soon as you add it.

## For a site with one admin

Name a second person who can reset passkeys: someone with admin rights in
Keycloak, or with root on the server. Without that person, a lost passkey
of the only admin stops every `dangerous` and `destructive` approval until
someone runs the command above.
