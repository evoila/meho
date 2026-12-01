## Note
On a Linux server (install form 2), the result of an update now has the `Target networks` line of the install: the list of networks in which MEHO accepts a target on a private address, or that there is none and the command that sets it. The refusal of a target on a private address, and the refusal of a host name that does not resolve when MEHO connects, now also name `sudo meho-host target-networks <list>`. The first words of both refusals did not change.

## Action
None. When the update result says that there are no target networks, set them as described at https://evoila.github.io/meho/latest/install/form-2-linux-server/#change-the-target-networks.
