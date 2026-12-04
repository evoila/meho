## Note
With the built-in parts and the certificate the install makes, the install now also puts that certificate's CA into the ConfigMap `<release>-core-ca` (key `ca.crt`). The chart makes this ConfigMap, and on every install and upgrade the setup Job writes into it the CA certificates from the Secret `<release>-core-tls`: the chain from the server certificate up to the self-signed root CA, root included. The setup Job may read and change only this one ConfigMap. If `ca.crt` of that Secret holds no such chain, the upgrade stops and names the Secret and the key. The certificate MEHO sends does not change. With your own TLS Secret the install makes no `<release>-core-ca`, and an upgrade to your own TLS Secret deletes the one an earlier install filled.

## Action
None. To get the CA, use `kubectl -n <namespace> get configmap <release>-core-ca -o jsonpath='{.data.ca\.crt}' > meho-ca.crt`; you no longer need to read the Secret.
