## Note
With the built-in parts and the certificate the install makes, the CA of that certificate is now also in the ConfigMap `<release>-core-ca` (key `ca.crt`), so you no longer need to read a Secret to get it. The setup Job now also runs after each install and upgrade to fill this ConfigMap. With your own TLS Secret there is no such ConfigMap: you hand out your own CA. The certificate MEHO sends does not change.

## Action
None. To get the CA, run `kubectl -n <namespace> get configmap <release>-core-ca -o jsonpath='{.data.ca\.crt}' > meho-ca.crt`.
