## Note
An agent gets the free text of some operation answers between two markers, `<<UNTRUSTED_VENDOR_TEXT` and `END_UNTRUSTED_VENDOR_TEXT>>`. In this release this is the `message` of each event in `k8s.event.list`, and the vendor's text in an error of that operation. It applies to `call_operation` and `result_query` over MCP and to hosted agent runs. REST, the command line tool and stored results keep the plain text.

## Action
Nothing for most installs. A script that reads the event `message` over MCP must take the two marker lines off.
