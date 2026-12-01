## Note
In MEHO's own login realm, in `master` and in the target's admin realm, only a platform admin approves a change of rights. The note on a waiting change of rights counts the platform admins on their own. The note shows when MEHO finds no platform admin in the tenant other than the person who asked, also when the tenant has other admins. Its last sentence is "MEHO found no other platform admin in this tenant." For a change that can change the approval sign-in, and for a change that sets the password of the asker's own login, the note leaves out the sentence "You can approve it yourself only if you are a platform admin and asked for it in the web console." Who may approve does not change.

## Action
When the note shows on a waiting change of rights, add a platform admin other than the person who asks in Keycloak (in `MEHO-Platform-Admins`). A script that reads the text of the note reads the new text. No schema action.
