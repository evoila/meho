## Note
With the ingress class `traefik` and TLS on, the chart sets the annotation `traefik.ingress.kubernetes.io/router.entrypoints: websecure` on the Ingress, so Traefik serves MEHO on its HTTPS entry point `websecure` only. A value that is not empty, set for the same key in `ingress.annotations`, wins; an empty value counts as not set.

## Action
When your Traefik names its HTTPS entry point other than `websecure`, set the key `traefik.ingress.kubernetes.io/router.entrypoints` in `ingress.annotations` to that name before the upgrade. Otherwise none.
