## Note

The topology estate graph is now on by default (`TOPOLOGY_ESTATE_GRAPH=true`): `preview_operation` adds `topology_impact` for known targets, `query_topology` exposes `search`/`inspect`/`impact`, elevated (`mcp:admin`) sessions list `meho_topology_refresh`, the console approval window shows affected systems, and safe non-secret reads feed the graph.

## Action

None required to use the estate graph; set `TOPOLOGY_ESTATE_GRAPH=false` in `extraEnv` to keep the pre-graph tool list and preview answers.
