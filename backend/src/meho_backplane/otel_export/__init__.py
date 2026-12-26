# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Send a scrubbed copy of each saved audit row to an OpenTelemetry collector.

On when ``OTEL_EXPORTER_OTLP_ENDPOINT`` is set, off when it is empty. There
is no other switch. PostgreSQL stays the record: MEHO copies a row only
after its transaction is saved, and a collector that is down never slows or
fails a request. The waiting line is in memory and has a fixed size, so a
long outage or a restart loses copies, never audit rows.

* :mod:`~meho_backplane.otel_export.endpoint` checks the address and the token.
* :mod:`~meho_backplane.otel_export.schema` is the list of what may leave.
* :mod:`~meho_backplane.otel_export.exporter` holds the line and sends it.
* :mod:`~meho_backplane.otel_export.audit_feed` picks up the saved rows.

Decision: ``docs/decisions/2026-12-23-otlp-export.md``.
"""

from meho_backplane.otel_export.audit_feed import export_status, otel_export
from meho_backplane.otel_export.endpoint import OtlpEndpointError, OtlpTokenError

__all__ = ["OtlpEndpointError", "OtlpTokenError", "export_status", "otel_export"]
