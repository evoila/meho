## Note
On a Linux server (install form 2), every `meho-host` command that changes the machine now stops with a `[FAIL]` line and changes nothing while `install.sh` runs, for example during an update: `admin-network`, `log-server`, `uninstall`, `certificate`, `keyholder` and `reset-second-factor`, as `target-networks` already did. `unseal`, `check` and `support-bundle` still run. When `/run/meho` is not a folder that only root may open, the `[FAIL]` line names the problem and no longer suggests `rm -r`: it removes an empty folder with `rmdir`, and moves a link or a file aside with `mv -n`.

## Action
None. When a `meho-host` command stops because `install.sh` runs, run it again after `install.sh` is done. See https://evoila.github.io/meho/latest/install/form-2-linux-server/#daily-work.
