## Note

MEHO can send a scrubbed copy of its audit events to an OpenTelemetry collector. It does so when `OTEL_EXPORTER_OTLP_ENDPOINT` is set in its environment, and does not start when that value is not a usable `http://` or `https://` address.

## Action

Nothing, unless your cluster already sets `OTEL_EXPORTER_OTLP_ENDPOINT` on the MEHO pod: then remove it, or check that it names a collector that accepts OTLP over HTTP. See https://github.com/evoila/meho/blob/main/docs/codebase/otel-export.md.
