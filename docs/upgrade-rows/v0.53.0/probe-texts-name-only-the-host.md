## Note
More probe texts name an address only by its host name. In `net.http_probe`, the `link` and `refresh` header values hold only the host name of each address (a `link` entry keeps its `rel`, a `refresh` value keeps its delay). The `reason` of a failed probe of a profiled connector, Harbor, Hetzner Robot and Google Cloud names only the host names when the answer was a redirect MEHO did not follow, or an error after a redirect it followed.

## Action
None. A script that read the path of a `link` or `refresh` header from `net.http_probe` reads only the host name now.
