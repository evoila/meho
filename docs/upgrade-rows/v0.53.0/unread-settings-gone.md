## Note

`JWT_APPROVER_CLAIM_NAME`, `JWT_SELF_APPROVER_GROUP` and `CORPUS_REQUIRE_FILTERS` are gone. MEHO never read the first, and nothing read the last any more: a docs search always needs a collection. The old login group that MEHO reads as Operators is always `MEHO-SA-Operators`. A person's role comes from their login token, as before.

## Action

Remove these variables from `extraEnv` if you set them.
