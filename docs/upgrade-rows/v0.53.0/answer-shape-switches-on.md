## Note
Two switches are gone and their behaviour is now always on: `CONNECTOR_LIST_PRODUCT_ALIASES` (the `product` filter of `meho_connector_list` ignores case, also matches other names of a product, for example `vcenter` for the VMware connectors, and says which name matched) and `RESULT_QUERY_SMALL_FORM` (the MCP tool `result_query` names the place of a wrong input, adds `no_match` with real values when a filter matches no row, and takes the filter operator `contains`; the REST route does not change). MEHO no longer reads them; at start it writes one `removed_install_variable` warning for each one that is still set.

## Action
Remove them from `extraEnv`.
