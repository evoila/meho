## Note
Migration `0200` adds two tables. With the setting `POLICY_ENGINE_SHADOW` or `CUSTOM_POLICY` on, MEHO stores the counts and each difference of the shadow run of the policy evaluator. The new read route `GET /api/v1/audit/policy-shadow` answers them, page by page. Three new metrics: `policy_shadow_compared_total`, `policy_shadow_failed_total` and `policy_shadow_store_failed_total`. Rows older than 30 days are removed.

## Action
None. The migration runs when MEHO starts.
