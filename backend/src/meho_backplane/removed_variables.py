# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Install variables that MEHO no longer reads: one start step that says so.

An install that was set up for an older release can still set a variable
that MEHO removed. MEHO does not read such a variable any more, so the
start step :func:`check_removed_variables` reads the environment for the
names in :data:`REMOVED_VARIABLES`:

* For each name that is set, it writes one warning:
  ``<NAME> is no longer read: <what replaces it>``.
* Three names stop the start when they are set to a true value
  (:data:`STOPS_WHEN_TRUE`). Without them, more people could approve, or
  some calls could wait less, than the install expects. The message names
  the variable and the upgrade note, and says: take the variable out, then
  start again. Any other value, also ``false``, passes with the warning.
  A start that stops first writes the warning of every name that is set,
  also of the name that stops it.

This is the one place in MEHO that names these variables. A test fails
when another file under ``meho_backplane`` names one of them.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Final

import structlog

from meho_backplane.settings import parse_bool_env

__all__ = [
    "REMOVED_VARIABLES",
    "STOPS_WHEN_TRUE",
    "UPGRADE_NOTES_URL",
    "RemovedVariableError",
    "check_removed_variables",
    "removed_variable_sentence",
]

_log = structlog.get_logger(__name__)

#: Where the upgrade notes of each release are.
UPGRADE_NOTES_URL: Final[str] = "https://evoila.github.io/meho/latest/install/upgrades/"

_TEST_MODE: Final[str] = (
    "test mode (YOLO_MODE and YOLO_MODE_ROBOT_SUB) is the one switch for a test install"
)


_ALWAYS_RUNS: Final[str] = "this safety job always runs and has no switch"


def _fixed_claim(name: str) -> str:
    return f"the claim is always {name}; the login server must send it"


def _fixed_value(value: str) -> str:
    return f"the value is always {value}"


#: Each removed variable, with what replaces it.
REMOVED_VARIABLES: Final[Mapping[str, str]] = {
    "CUSTOM_POLICY": (
        "the policy model is the only model and has no switch; every install answers "
        "like an install that never set this variable"
    ),
    "POLICY_CLASSIFICATION": (
        "a category and labels are stored as data and decide nothing; to make an "
        "operation wait, raise its level or name it under approvals.operations of the "
        "policy file"
    ),
    "POLICY_ENGINE_SHADOW": "the old policy evaluator never runs; nothing replaces it",
    "POLICY_APPROVER_ROUTING": (
        "the one approve rule and the approvals part of the policy file decide who may approve"
    ),
    "APPROVAL_ALLOW_SELF_APPROVAL": (
        "the one approve rule decides whether a person may approve their own request"
    ),
    "APPROVAL_ALLOW_DELEGATED_DECISION": (
        "a delegated decision is allowed only while test mode (YOLO_MODE) is on"
    ),
    "SERVICE_GRANT_DELETE_SHAPED_PATTERNS": (
        "MEHO uses its built-in list of delete names; an install cannot change it"
    ),
    "MEHO_SANDBOX_MODE": _TEST_MODE,
    "MEHO_SANDBOX_MODE_CONFIRM": _TEST_MODE,
    "MEHO_SANDBOX_DELETE_GRANTS_FROM_API": (
        "MEHO makes no delete grant; a standing grant covers a call up to dangerous"
    ),
    "MCP_REVEAL_FETCH": (
        "the person who asked reads an approved secret value on the value page of the web console"
    ),
    "FRESH_SIGN_IN_MAX_AGE_SECONDS": (
        "an approval needs only a normal session; PER_ACTION_SIGN_IN_MAX_AGE_SECONDS is the "
        "limit of each step that still needs a fresh sign-in"
    ),
    "APPROVAL_SIGN_IN_LEVEL": (
        "an approval needs only a normal session; MEHO asks for no sign-in level"
    ),
    "AGENT_GRANT_REQUIRED": (
        "an agent needs a matching grant on every install; nothing replaces this variable"
    ),
    "JSONFLUX_ANSWER_READY": "a large answer always has items, counts and one read-more line",
    "CONNECTOR_LIST_PRODUCT_ALIASES": (
        "the product filter of meho_connector_list always matches other product names"
    ),
    "RESULT_QUERY_SMALL_FORM": "the MCP tool result_query always has its small form",
    "RESULT_CACHE_WRITER_ENABLED": (
        "new results always go to the result cache store, or to the broadcast store when "
        "RESULT_CACHE_REDIS_URL is not set"
    ),
    "MCP_SHORT_TOOL_TEXTS": "every MCP session gets the short tool texts",
    "MCP_CALL_FLOW_GUIDE": "the session-start text always has the guide to the call flow",
    "MCP_TOPOLOGY_OFF_DEFAULT_LIST": "query_topology is always on the default MCP tool list",
    "MCP_PROFILE_CONNECTOR_LISTS": (
        "the profiles in MCP_CONNECTOR_PROFILES always count; leave that one empty for none"
    ),
    "MCP_RUN_APPROVED_REQUEST": "call_operation always has the input run_approved_request",
    "OPERATION_CONTRACT_GUIDANCE": (
        "a search for one exact operation always shows the operation's written guidance"
    ),
    "AUDIT_WRAPPER_ROWS_RETIRED": (
        "with REQUEST_USAGE_RETENTION_DAYS set, routine requests write only a request "
        "counting record; without it, every request still writes its audit row"
    ),
    "AUDIT_SESSION_LINKS": "audit rows always link to their uploaded agent session",
    "OPERATION_SEARCH_STORE_QUERY_TEXT": "KEEP_SEARCH_QUESTION_TEXT keeps the search words",
    "DOCS_DEBUG_LOG_QUERY_TEXT": "KEEP_SEARCH_QUESTION_TEXT keeps the search words",
    "CORPUS_REQUIRE_FILTERS": "a docs search always needs a collection; nothing replaces it",
    "JWT_APPROVER_CLAIM_NAME": "MEHO never read this claim; nothing replaces it",
    "JWT_SELF_APPROVER_GROUP": "no login group gives self-approval; nothing replaces it",
    "JWT_TENANT_CLAIM_NAME": _fixed_claim("tenant_id"),
    "JWT_TENANTS_CLAIM_NAME": _fixed_claim("meho_tenants"),
    "JWT_TENANT_ROLE_CLAIM_NAME": _fixed_claim("tenant_role"),
    "JWT_PRINCIPAL_KIND_CLAIM_NAME": _fixed_claim("principal_kind"),
    "JWT_SERVICE_ACCOUNT_USERNAME_CLAIM": _fixed_claim("preferred_username"),
    "JWT_SERVICE_ACCOUNT_USERNAME_PREFIX": (
        "the user name of a service account always starts with service-account-"
    ),
    "JWT_CAPABILITIES_CLAIM_NAME": _fixed_claim("capabilities"),
    "JWT_SCOPES_CLAIM_NAME": _fixed_claim("scope"),
    "JWT_PLATFORM_ADMIN_CLAIM_NAME": _fixed_claim("platform_admin"),
    "JWT_RUNNER_ID_CLAIM_NAME": _fixed_claim("runner_id"),
    "MCP_RESOURCE_URI": "the MCP audience is always BACKPLANE_URL + /mcp",
    "KEYCLOAK_JWKS_CACHE_TTL_SECONDS": _fixed_value("300 seconds"),
    "KEYCLOAK_JWT_LEEWAY_SECONDS": _fixed_value("30 seconds"),
    "FEED_STREAM_MAX_SECONDS": _fixed_value("3600 seconds"),
    "VAULT_TIMEOUT_SECONDS": _fixed_value("10 seconds"),
    "CORPUS_TIMEOUT_SECONDS": _fixed_value("10 seconds"),
    "CORPUS_ANSWER_TIMEOUT_SECONDS": _fixed_value("60 seconds"),
    "AGENT_APPROVAL_WAIT_TIMEOUT_SECONDS": _fixed_value("1800 seconds"),
    "AGENT_BUDGET_DEGRADE_THRESHOLD": _fixed_value("0.8"),
    "AGENT_INVOKE_MAX_DEPTH": _fixed_value("4"),
    "AGENT_MAX_OUTPUT_TOKENS": _fixed_value("4096"),
    "AGENT_SYNC_TIMEOUT_SECONDS": _fixed_value("30 seconds"),
    "COMPOSITE_MAX_DEPTH": _fixed_value("8"),
    "DISPATCH_CONCURRENCY_SLOT_TTL_SECONDS": _fixed_value("3600 seconds"),
    "HTTP_MAX_REQUEST_BODY_BYTES": _fixed_value("33554432 bytes (32 MiB)"),
    "MEHO_CONNECTOR_MAX_RESPONSE_BYTES": _fixed_value("104857600 bytes (100 MiB)"),
    "RESULT_HANDLE_MAX_RECORD_BYTES": _fixed_value("16777216 bytes (16 MiB)"),
    "RESULT_QUERY_EXECUTOR_WORKERS": _fixed_value("4"),
    "RESULT_REDUCTION_MAX_DECODED_BYTES": _fixed_value("67108864 bytes (64 MiB)"),
    "RESULT_REDUCTION_MAX_DEPTH": _fixed_value("64"),
    "RESULT_REDUCTION_MAX_NODES": _fixed_value("2000000"),
    "CHECKS_INVESTIGATION_POLL_TIMEOUT_SECONDS": _fixed_value("600 seconds"),
    "GATEWAY_RUNNER_STALE_AFTER_MULTIPLIER": _fixed_value("3 (3 x 30 seconds)"),
    "SENSOR_AUTH_FAILURE_PARK_THRESHOLD": _fixed_value("3"),
    "SENSOR_RUNNER_STALL_AFTER_TICKS": _fixed_value("6"),
    "CHECKS_ALERT_ADVISORY_WINDOW_MINUTES": _fixed_value(
        "30 minutes, and 0 no longer turns it off"
    ),
    "DISPATCH_ACTIVITY_ADVISORY_WINDOW_MINUTES": _fixed_value(
        "30 minutes, and 0 no longer turns it off"
    ),
    "REFLEX_ADVISORY_WINDOW_MINUTES": _fixed_value("30 minutes, and 0 no longer turns it off"),
    "APPROVAL_OUTCOME_UNKNOWN_AFTER_MINUTES": _fixed_value("15 minutes"),
    "KB_SEARCH_PLAIN_SENTENCES": (
        "a knowledge search always looks for any word when no passage holds every word"
    ),
    "KB_SEARCH_WORD_HINT": "search_knowledge always asks for key words and shows word_match",
    "KB_WIKI_FILTERED_SEARCH": (
        "a product or version filter always also searches the knowledge repo when its "
        "index can apply the filter"
    ),
    "KB_WIKI_INTERLEAVE": (
        "search_knowledge always lists store hits and knowledge repo hits in turns"
    ),
    "JSONFLUX_SAMPLE_BYTE_BUDGET": _fixed_value("4096 bytes"),
    "RESULT_COMPLETE_RESPONSE_WIRE_MAX_BYTES": _fixed_value("262144 bytes"),
    "RESULT_HANDLE_MAX_SPILL_ROWS": _fixed_value("10000 rows"),
    "RESULT_QUERY_MAX_OUTPUT_BYTES": _fixed_value("262144 bytes"),
    "RESULT_QUERY_MAX_OUTPUT_ROWS": _fixed_value("500 rows"),
    "RESULT_QUERY_RESPONSE_WIRE_MAX_BYTES": _fixed_value("2097152 bytes"),
    "RESULT_QUERY_TIMEOUT_SECONDS": _fixed_value("10 seconds"),
    "SPACES_ENABLED": "Spaces is no longer part of MEHO; nothing replaces it",
    "APPROVAL_EXPIRY_ENABLED": _ALWAYS_RUNS,
    "APPROVAL_EXPIRY_TICK_INTERVAL_SECONDS": _fixed_value("300 seconds"),
    "GRANT_EXPIRY_ENABLED": _ALWAYS_RUNS,
    "GRANT_EXPIRY_TICK_INTERVAL_SECONDS": _fixed_value("300 seconds"),
    "GATEWAY_DEADMAN_ENABLED": _ALWAYS_RUNS,
    "GATEWAY_DEADMAN_TICK_INTERVAL_SECONDS": _fixed_value("30 seconds"),
    "GATEWAY_UNREPORTED_MINT_ENABLED": _ALWAYS_RUNS,
    "GATEWAY_UNREPORTED_MINT_TICK_INTERVAL_SECONDS": _fixed_value("60 seconds"),
    "AGENT_RUN_REAPER_ENABLED": _ALWAYS_RUNS,
    "AGENT_RUN_REAPER_TICK_INTERVAL_SECONDS": _fixed_value("30 seconds"),
    "AGENT_RUN_REAPER_MAX_PER_TICK": _fixed_value("50"),
    "AGENT_RUN_LEASE_TTL_SECONDS": _fixed_value("60 seconds"),
    "OPERATION_RUN_REAPER_ENABLED": _ALWAYS_RUNS,
    "OPERATION_RUN_REAPER_TICK_INTERVAL_SECONDS": _fixed_value("30 seconds"),
    "OPERATION_RUN_REAPER_MAX_PER_TICK": _fixed_value("50"),
    "OPERATION_RUN_LEASE_TTL_SECONDS": _fixed_value("60 seconds"),
}

#: The names that stop the start when set to a true value, with what
#: changes when the variable is taken out.
STOPS_WHEN_TRUE: Final[Mapping[str, str]] = {
    "POLICY_APPROVER_ROUTING": (
        "Without it, the routing section of a policy file no longer limits who may "
        "approve, so more people may approve a request than this install expects."
    ),
    "CUSTOM_POLICY": (
        "Without it, some calls wait less than this install expects: for example, a "
        "standing grant can then cover built-in operations that it could not cover "
        "while the variable was on."
    ),
    "POLICY_CLASSIFICATION": (
        'Without it, an "always wait" entry or a risk level in the classification part '
        "of a stored policy file no longer makes a call wait."
    ),
}


class RemovedVariableError(RuntimeError):
    """MEHO refuses to start: a removed variable that it cannot safely skip is still on."""


def removed_variable_sentence(name: str) -> str:
    """The warning for the removed variable *name*: ``<NAME> is no longer read: ...``."""
    return f"{name} is no longer read: {REMOVED_VARIABLES[name]}."


def _stop_message(name: str) -> str:
    return (
        f"{name} is set to a true value, but MEHO no longer reads it: "
        f"{REMOVED_VARIABLES[name]}. {STOPS_WHEN_TRUE[name]} Read the upgrade note of "
        f"release 0.50.0 for {name} ({UPGRADE_NOTES_URL}), take the variable out of the "
        "install settings, then start again."
    )


def check_removed_variables(environ: Mapping[str, str] | None = None) -> list[str]:
    """Warn about each removed variable that is still set; stop the start for three. Boot only.

    Returns the names that got a warning, in the order of
    :data:`REMOVED_VARIABLES`. Raises :class:`RemovedVariableError` when a
    name of :data:`STOPS_WHEN_TRUE` is set to a true value
    (:func:`~meho_backplane.settings.parse_bool_env`). The message names
    every such name. Every name that is set gets its warning first, also a
    name that stops the start, so the log says what replaces each of them.
    """
    env = os.environ if environ is None else environ
    stops = [name for name in STOPS_WHEN_TRUE if parse_bool_env(env.get(name))]
    found = [name for name in REMOVED_VARIABLES if name in env]
    for name in found:
        _log.warning(
            "removed_install_variable", variable=name, note=removed_variable_sentence(name)
        )
    if stops:
        raise RemovedVariableError(" ".join(_stop_message(name) for name in stops))
    return found
