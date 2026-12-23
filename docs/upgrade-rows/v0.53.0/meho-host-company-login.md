## Note
Install forms 1 and 2 (the VMware appliance and the Linux server) have a new command: `sudo meho-host company-login on`. It connects Entra ID, authentik or another OpenID Connect login to MEHO. Nothing restarts, and an update keeps the setting. `status` shows it, `redirect on` and `redirect off` skip or show the password form, and `off` turns it off. A new install gives the Keycloak client `meho-admin` the role `manage-identity-providers` for this, through the new chart value `coreKeycloak.companyLogin.allowLater`. The value is off for other installs. See https://evoila.github.io/meho/latest/install/form-2-linux-server/#connect-entra-id-or-authentik.

## Action
None. To use the command on an install made before this version, give `meho-admin` the role once. The section above has the steps.
