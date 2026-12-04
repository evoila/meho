## Note
With the built-in parts and the certificate the install makes, the install now also puts that certificate's CA into the ConfigMap `<release>-core-ca` (key `ca.crt`). An upgrade copies it from the existing Secret `<release>-core-tls`. The setup Job may now create a ConfigMap and read this one. The certificate MEHO sends does not change. With your own TLS Secret nothing changes.

## Action
None. To get the CA, use `kubectl -n <namespace> get configmap <release>-core-ca -o jsonpath='{.data.ca\.crt}' > meho-ca.crt`; you no longer need to read the Secret. If you later delete `<release>-core-tls` to get a new certificate, delete `<release>-core-ca` too, or the upgrade stops and says so.
