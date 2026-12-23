## Note
An agent gets the free text of some operation answers between two markers, `<<UNTRUSTED_VENDOR_TEXT` and `END_UNTRUSTED_VENDOR_TEXT>>`. In this release these are Kubernetes event messages, pod log lines, annotations and custom resource excerpts; Linux journal and log lines and file content; Loki log lines; and the titles, texts and comments of GitHub issues and pull requests. The vendor's text in an error of these operations gets the markers too. It applies to `call_operation` and `result_query` over MCP and to hosted agent runs. REST, the command line tool and stored results keep the plain text.

## Action
Nothing for most installs. A script that reads one of these texts over MCP must take the two marker lines off.
