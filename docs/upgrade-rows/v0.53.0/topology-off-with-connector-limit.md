## Note
A session that may use only some connectors gets no `query_topology` answer: an MCP session whose profile has a connector list, and a hosted agent with a `connectors` list. The topology links the objects of every connector. A hosted agent with a `connectors` list no longer gets `query_topology` at all, and MEHO no longer reads `AGENT_TOPOLOGY_OFF_WITH_CONNECTOR_LIST`.

## Action
Remove `AGENT_TOPOLOGY_OFF_WITH_CONNECTOR_LIST` from your settings if you set it. An agent or profile that needs the topology must have no connector list.
