# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The phases of :func:`meho_backplane.operations.dispatcher.dispatch`, and their helpers.

The dispatcher runs the phases in this order:

1. :mod:`.find_operation` finds the operation, its target and its catalog;
   :mod:`.call_checks` then checks the params, the audit row and the limits.
2. :mod:`.policy_step` decides if the call runs.
3. :mod:`.park_call` saves a call that waits for a person, with the card of
   :mod:`.approval_card`.
4. :mod:`.connector_step` picks the connector and looks at the target again.
5. :mod:`.run_operation` runs the operation. It uses :mod:`.run_handler`,
   :mod:`.http_errors`, :mod:`.session_retry`, :mod:`.redact_answer` and
   :mod:`.reduce_answer`.

:mod:`.audit_rows` writes the row of a call that is refused or fails, for every
phase. A module here never imports the dispatcher when it is loaded, only
inside a function.

Error contract
==============

The dispatcher never raises; it always returns an :class:`OperationResult`.
The error-shaped exit points carry structured ``error`` strings of the
form ``"<code>: <human-readable>"`` so callers can both string-match
(``error.startswith("unknown_op:")``) and parse the suffix for display.
Detail payloads land in ``extras``. Codes:

* ``unknown_op`` -- the natural key didn't resolve a descriptor.
  ``extras["connectors_with_op"]`` lists other caller-visible connectors
  that have the op (#4031); the message names them, or points at
  ``search_operations`` when the list is empty.
* ``unknown_connector`` -- the ``connector_id`` matches no connector the
  caller can see (#4031), the same test the discovery meta-tools use.
* ``invalid_params`` -- params failed JSON Schema validation.
* ``audit_row_invalid`` -- the audit row of the call can never be stored
  (for example a NUL character in the ticket id). Refused before the call;
  ``extras["field"]`` names the value, never its content.
* ``invalid_op_schema`` -- the **stored** ``parameter_schema`` itself is
  broken: it carries a ``$ref`` the validator cannot resolve within the
  stored schema document (a descriptor ingested before #3095's
  component bundling, or a hand-registered op with a dangling ref). The
  caller's params were never judged; ``extras`` carries ``missing_ref``
  and a ``remediation`` naming re-ingest as the durable fix. Before
  #3095 this escaped as an unhandled ``PointerToNowhere`` -> HTTP 500.
* ``no_connector`` -- resolver couldn't pick a connector for the target.
  ``extras["exception_message"]`` carries the
  :exc:`~meho_backplane.connectors.NoMatchingConnector` text when the
  resolver was the source (G0.14-T1 #1142); pre-#1142 ingested-branch
  misses pass through the bare ``(product, version)`` form.
* ``ambiguous_connector`` -- the resolver matched two or more
  connectors and the tie-break ladder couldn't pick. The
  :exc:`~meho_backplane.connectors.AmbiguousConnectorResolution`
  message naming the candidate set + the remediation step lands in
  ``extras["exception_message"]``. G0.14-T1 (#1142) added this branch
  to both the ``ingested`` and ``typed``/``composite`` source-kind
  paths; pre-#1142 the exception bubbled past the dispatcher as a
  bare 500.
* ``target_required`` -- a typed/composite op whose handler is a
  connector-bound (self-first) method was invoked with ``target=None``.
  The instance the method binds to is reached *through* the target, so a
  ``None`` target is an omitted-argument usage error. Caught at
  connector-resolution time (G0.20-T6 #1142 follow-up, #1506) before the
  handler proceeds unbound and trips ``dispatch_typed``'s self-guard
  :exc:`RuntimeError`. A module-level handler (no ``self``) needs no
  target and dispatches unchanged. Since #4139 every op that needs a
  target (:func:`~.find_operation.descriptor_requires_target`, which includes every
  ``ingested`` op) is checked right after the descriptor lookup, before
  the policy gate, so it never surfaces as ``no_connector``.
* ``target_connector_mismatch`` -- a typed/composite op whose handler is
  a connector method, called on a target whose connector does not have
  that method (a linux op on an rke2 target). Refused right after the
  connector list check, before the policy gate and any wait for approval,
  with one audit row (:mod:`~meho_backplane.operations._target_connector_match`).
* ``connector_not_allowed`` -- a hosted agent with a connector list called
  an op on a target whose connector is not in the list, or that resolves
  no single connector. Refused right after the target check and before the
  mismatch check, so the answer names only connectors in the list. One
  audit row, no approval request
  (:mod:`~meho_backplane.operations._target_connector_limit`).
* ``handler_unreachable`` -- ``importlib`` couldn't resolve
  ``handler_ref``, or the resolved symbol is not callable.
* ``denied`` -- the policy gate issued an outright ``deny`` verdict.
* ``awaiting_approval`` -- the policy gate issued a ``needs_approval``
  verdict; a durable :class:`~meho_backplane.db.models.ApprovalRequest`
  row was created. ``extras["approval_request_id"]`` carries the UUID.
* ``write_capability_denied`` (status ``denied``) -- the op needed
  approval, but its park-time permission preflight said the write will
  be denied, so no approval row was created (#3542).
* ``connector_unsupported`` -- the connector / handler raised
  :exc:`NotImplementedError`: it *deliberately* does not implement
  what the dispatch requires (an unsupported ``target.auth_model``;
  an unreplaced ingest auto-shim). G0.23-T1 (#1627). The exception
  message is promoted verbatim into the ``error`` string and
  ``extras["detail"]``; ``extras["cause"]`` distinguishes
  ``unsupported_feature`` (fix the target config) from
  ``unreplaced_auto_shim`` (register the per-product subclass).
* ``connector_http_403`` -- the connector raised
  :exc:`httpx.HTTPStatusError` with a ``403`` status: the upstream
  refused the call (e.g. a GitHub App with ``issues: read`` but not
  ``issues: write``, or a vendor that answers a wrong password or a
  locked account with 403). G0.24-T4 (#1649), extending #1627's pattern
  to the transport-error sibling. The ``error`` names both causes
  (connector-agnostically -- any upstream 403); ``extras`` carries ``http_status=403``, the upstream
  ``upstream_message``, and any standard GitHub permission headers
  (``permission_headers``) that were present. The sibling
  ``connector_http_422`` (#1649) covers a ``422`` invalid-payload
  rejection in the same arm.
* ``connector_auth_failed`` -- the connector raised
  :exc:`httpx.HTTPStatusError` with an auth-class status (typed connectors:
  ``401`` plus vRLI's ``440``; a profiled connector: its profile-declared
  ``expiry_statuses``, the single source #1973 shares with the session
  harness): the credential reached the host but was rejected on
  authentication. T5 (#1804), the auth sibling of ``connector_http_403``
  in the same arm. The session connectors already retry once on a 401
  internally, so a 401 here means re-login *also* failed -- the
  credential is missing/invalid/expired in Vault, or the ``auth_model``
  is wrong. The ``error`` names the ``host``, the status, the likely
  session/credential-expiry or misconfigured-``auth_model`` cause, and
  the verify-the-Vault-credential/``auth_model`` remediation; ``extras``
  carries ``http_status`` (the actual auth-class status), ``host``, and
  the upstream ``upstream_message``. Only the auth-class set is siphoned
  here; every other ``HTTPStatusError`` status (404, 429, 5xx) falls
  through to ``connector_error`` (429 rate-limit is a deliberate
  follow-up, not this surface).
* ``connector_tls_verify_failed`` -- the connector raised
  :exc:`httpx.ConnectError` whose ``__cause__`` is an
  :exc:`ssl.SSLCertVerificationError` (with a ``CERTIFICATE_VERIFY_FAILED``
  substring fallback): the socket opened but the host's certificate chain
  is not trusted (a self-signed / internal-CA appliance). Initiative
  #1774 T3 (#1782), extending the #1627/#1649 dispatch structured-cause
  pattern to the connect-error sibling. The ``error`` names the ``host``
  + three remediations (the global ``SSL_CERT_FILE`` / trust-bundle path,
  the per-target ``tls_ca_pin`` CA-pin secure supersession (T5 #1784), and
  the ``verify_tls=false`` audited last resort); ``extras`` carries
  ``host``, the raw SSL string in ``exception_message``, and the three
  ``remediation_*`` clauses. Only TLS-verify failures are siphoned here;
  every other ``ConnectError`` (DNS, connection-refused, timeout) falls
  through to ``connector_error``.
* ``connector_vault_forbidden`` -- the handler raised
  :exc:`hvac.exceptions.Forbidden`: Vault answered ``permission denied``
  under the operator's identity. #2091 (Initiative #2150), extending the
  #1627/#1649 structured-cause pattern to the Vault-authorization
  sibling. Three answers, by what Vault refused:

  * the target's own ``secret_ref`` (the shared loader in
    ``connectors/_shared/vault_creds.py`` raises
    :exc:`~meho_backplane.connectors._shared.vault_creds.TargetSecretForbiddenError`):
    the ``error`` names the target and its ``secret_ref``, says whether
    MEHO built the ref from the target name (``secret_ref_derived``), and
    advises a path MEHO may read plus ``meho targets update``. It holds no
    Vault text and no Vault address;
  * another path on a target (a plain ``Forbidden``): the ``error`` names
    that path (``refused_path``, never the Vault address) and says "read"
    or "write" by the request method hvac keeps on the error;
  * no target (a typed ``vault.*`` op denied by the Vault ACL itself): the
    target-less generic shape. It names only the requested path. The Vault text
    and address are in no field; the server log has the text, with the
    address and secrets cut.

  The advice never says to widen the deploy-owned Vault policy.
  ``extras`` carries ``secret_ref`` / ``secret_ref_derived`` /
  ``expected_secret_ref`` / ``exception_class``. Login-phase denials are
  wrapped into the ``VaultClientError`` family before the handler sees
  them and still fall through to ``connector_error``.
* ``connector_probe_refused`` -- a ``net.*`` handler raised
  :exc:`~meho_backplane.connectors.net.allowlist.ProbeNotAllowedError`:
  ``MEHO_NETDIAG_PROBE_ALLOWLIST`` does not cover the destination it was
  asked to dial, so no socket was opened. #2784, extending the
  #1627/#2091 structured-cause pattern to the probe-policy sibling.
  Until #2784 the handlers converted this into a reading-shaped
  ``status="ok"`` result (``connected=false``,
  ``reason="not_in_probe_allowlist"``), so a Sensor asserting on the
  reading read a refused probe as a **down host** and flipped
  ``critical``; failing the dispatch instead lands it in the truthful
  ``unknown`` alongside the credential-denied case. The ``error`` names
  the env var, states that no probe ran, and carries the
  add-the-range-or-hostname remediation; ``extras`` carries
  ``allowlist_env`` / ``host`` (the caller's own destination string, never
  a resolved address) / ``detail`` / ``exception_class``. The one refusal
  that is *not* classified here is ``net.http_probe``'s mid-chain redirect
  re-gate -- the prior hop answered, so that stays a ``status="ok"``
  ``blocked_redirect`` observation and never reaches the dispatcher.
* ``probe_pool_busy`` -- a ``net.*`` handler raised
  :exc:`~meho_backplane.connectors.net.probe_pool.ProbePoolBusyError`: the
  caller's tenant already had its share of the probe pool in use, or the
  probe waited in the pool's queue longer than its own timeout. No socket
  was opened. ``extras`` carries ``tenant_share`` / ``detail`` /
  ``exception_class``. Narrowed out of the generic arm the same way as
  ``connector_probe_refused``.
* ``connector_error`` -- the connector / handler raised any other
  exception (any :exc:`httpx.HTTPStatusError` whose status is none of
  403 / 422 / the auth-class set, any non-TLS :exc:`httpx.ConnectError`
  included, and the reducer / redaction middleware raised *any*
  exception -- the ``connector_unsupported`` / ``connector_http_403`` /
  ``connector_http_422`` / ``connector_auth_failed`` /
  ``connector_tls_verify_failed`` / ``connector_vault_forbidden``
  classifications apply only to the
  source-kind branch where connector code runs). The raised exception's
  class name lands in
  ``extras["exception_class"]``; the (length-capped) message in
  ``extras["exception_message"]``.
"""
