## Note
With the built-in parts and the certificate the install makes, the CA of that certificate is in the ConfigMap `<release>-core-ca` (key `ca.crt`), so a person needs no right to read Secrets to get it. A new Job fills it after each install, upgrade and rollback, and the key `status` says why when `ca.crt` is empty. With your own TLS Secret there is no such ConfigMap: you hand out your own CA. The certificate MEHO sends is the same.

## Action
Update the image tag, and a pinned image digest, together with the chart. With an older image the new Job only prints one line, the upgrade goes on, and the ConfigMap stays empty. To get the CA, run `kubectl -n <namespace> get configmap <release>-core-ca -o jsonpath='{.data.ca\.crt}' > meho-ca.crt`.
