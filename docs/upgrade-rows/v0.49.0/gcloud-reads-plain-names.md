## Note
The Google Cloud reads `gcloud.compute.instances.list`, `gcloud.compute.subnetworks.list` and `gcloud.iam.service_account_keys.list` accept only a plain name in `zone`, `region` and `service_account_email`. A zone or region holds only lower-case letters, digits and `-` and starts with a letter. A service account is a full `...gserviceaccount.com` e-mail or its numeric ID. MEHO answers `invalid_params` for any other value and sends nothing to Google.

## Action
None for normal values. Make sure that scripts and agents pass a zone, a region or a service account e-mail exactly as Google shows it.
