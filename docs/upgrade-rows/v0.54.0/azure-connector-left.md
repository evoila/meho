## Note
**Action needed if you use the Azure connector.** The public image no longer contains the Azure connector (`azure`). It is part of evoila's enterprise pack. The connector id `azure-arm-2026.10` and the operation ids do not change, so targets and sensors keep working on the image with the enterprise pack. The export of an inventory as an Azure Migrate CSV file stays in the public image. No schema migration belongs to this change.

## Action
If you have a target with the product `azure`, install the image with the enterprise pack before you upgrade, or stay on your release. With the plain public image, a call to such a target answers that no connector is found, and a sensor on it shows `unknown`. In the enterprise pack, a person approves every call of `azure.role.assignment.create`, and no standing grant covers it. If you have no Azure target, do nothing.
