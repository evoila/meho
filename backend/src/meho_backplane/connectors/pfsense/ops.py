# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Typed operations exposed by :class:`PfSenseConnector`.

G3.7-T1 (#844) skeleton ships ``pfsense.about`` -- the canary op that
proves the ``register_typed_operation()`` -> dispatcher -> handler ->
result-wrap pipeline end-to-end for the pfSense SSH-transport connector.
G3.7-T2 (#847) layers the 7 read ops (``pfctl``/config.xml parsed)
onto that surface via :func:`_pfsense_ops`.

The dataclass + tuple shape mirrors the Bind9 connector
(:mod:`~meho_backplane.connectors.bind9.ops`) so the registration
walk reads identically to the bind9 sibling. The ``PfSenseOp``
dataclass mirrors ``Bind9Op`` field for field, preserving the
uniform registration-walk contract.

The composition pattern (:func:`_pfsense_ops` importing per-module op
tuples) mirrors :func:`meho_backplane.connectors.bind9.ops._bind9_ops`
-- ``ops.py`` defines :class:`PfSenseOp` + ``_PFSENSE_ABOUT_OP``,
then imports the T2 read ops from :mod:`ops_read`. Import order stays
linear; the ``about`` canary stays co-located with the dataclass.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

from meho_backplane.operations.attribute_rules import Credential

__all__ = ["PFSENSE_OPS", "PfSenseOp", "_pfsense_ops"]


@dataclass(frozen=True)
class PfSenseOp:
    """Metadata for one pfSense op the connector registers at startup.

    Fields mirror the keyword arguments
    :func:`~meho_backplane.operations.typed_register.register_typed_operation`
    accepts so the connector's ``register_operations()`` classmethod
    can splat the dataclass into the helper without per-op
    boilerplate. ``handler_attr`` is the attribute name on
    :class:`~meho_backplane.connectors.pfsense.connector.PfSenseConnector`
    that exposes the async handler.
    """

    op_id: str
    handler_attr: str
    summary: str
    description: str
    parameter_schema: dict[str, Any]
    response_schema: dict[str, Any] | None
    group_key: str | None
    tags: tuple[str, ...]
    safety_level: Literal["safe", "caution", "dangerous", "destructive"]
    requires_approval: bool
    llm_instructions: dict[str, Any] | None
    hard_to_undo: Literal["deletes", "stops", "overwrites"] | None = None
    changes_rights: bool | None = None
    #: What a call does (``register_typed_operation``). None means "not
    #: declared"; every op of this package declares all six.
    effect: Literal["read", "change"] | None = None
    deletes: bool | None = None
    cannot_be_undone: bool | None = None
    runs_caller_code: bool | None = None
    turns_off_safeguard: bool | None = None
    interrupts_service: bool | None = None
    credential: Credential | None = None
    caller_address: bool | None = None


#: The single T1 canary op. ``pfsense.about`` is the operator-facing
#: wrapper around :meth:`PfSenseConnector.fingerprint` -- the standard
#: product/version/build payload surfaced through the typed-op dispatcher.
#: T2 (#847) appends the 7 read ops.
_PFSENSE_ABOUT_OP = PfSenseOp(
    op_id="pfsense.about",
    handler_attr="about",
    summary="Return the pfSense firewall's product, version, and build information.",
    description=(
        "Connects to the target pfSense firewall over SSH and reads "
        "``/etc/version`` to extract the pfSense version and FreeBSD "
        "build string. Returns a flat dict with the parsed version "
        "(e.g. ``2.7.2``), the full build line, the kernel identifier, "
        "and the vendor (``netgate``). Use to confirm the firewall is "
        "reachable and identify its version before issuing higher-level "
        "pfSense ops. No params; safe to call on any healthy pfSense "
        "target with SSH key auth configured."
    ),
    parameter_schema={
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    },
    response_schema={
        "type": "object",
        "properties": {
            "vendor": {"type": "string"},
            "product": {"type": "string"},
            "version": {"type": ["string", "null"]},
            "build": {"type": ["string", "null"]},
            "kernel": {"type": ["string", "null"]},
        },
        "required": ["vendor", "product"],
        "additionalProperties": True,
    },
    group_key="identity",
    tags=("read-only", "identity", "pfsense"),
    safety_level="safe",
    requires_approval=False,
    llm_instructions={
        "when_to_use": (
            "Call when the operator wants to identify the pfSense "
            "version behind a target before issuing higher-level "
            "firewall or NAT ops, or when the agent needs to confirm "
            "the firewall is reachable over SSH with shell access."
        ),
        "parameter_hints": {},
        "output_shape": (
            "Flat dict; ``version`` carries the parsed pfSense "
            "release string (e.g. ``2.7.2``) if the ``/etc/version`` "
            "file was readable. ``build`` carries the full build line "
            "(including FreeBSD version and architecture). ``kernel`` "
            "carries the FreeBSD kernel identifier."
        ),
    },
    effect="read",
    deletes=False,
    cannot_be_undone=False,
    runs_caller_code=False,
    turns_off_safeguard=False,
    interrupts_service=False,
    credential="none",
    changes_rights=False,
    caller_address=False,
)


def _pfsense_ops() -> tuple[PfSenseOp, ...]:
    """Return the merged registration tuple.

    Composition: ``pfsense.about`` (T1 canary) + ``READ_OPS`` (the read
    ops: ``pfsense.version``, ``pfsense.firewall.rules``,
    ``pfsense.firewall.state``, ``pfsense.nat.rules``,
    ``pfsense.interface.list``, ``pfsense.gateway.list``,
    ``pfsense.config.show``, and ``pfsense.dhcp.leases`` (#2849)) +
    ``CONFIG_READ_OPS`` (the allow-listed config reads ``pfsense.user.list``
    and ``pfsense.route.static.list``, #3954) + ``WRITE_OPS``
    (``pfsense.gateway.add`` and ``pfsense.route.static.add``, #3090) +
    ``DELETE_OPS`` (the governed
    destructive deletes ``pfsense.nat.delete`` / ``pfsense.alias.delete``
    (#3232), plus the teardown-inverse deletes
    ``pfsense.route.static.delete`` / ``pfsense.gateway.delete`` /
    ``pfsense.alias.member.remove`` (#3313)) + ``FILTER_RULE_OPS`` (the
    firewall rule add / delete ``pfsense.filter.rule.add`` /
    ``pfsense.filter.rule.delete``, #3850) + ``MGMT_FLOW_OPS`` (the
    management-plane flow classifier ``pfsense.mgmt_flow.summary``) +
    ``USER_WRITE_OPS`` (``pfsense.user.disable`` / ``pfsense.user.enable``,
    #3937) + ``DIAG_OPS`` (the read ``pfsense.diag.ping``, #3965) + ``OPENVPN_OPS`` (the reads
    ``pfsense.openvpn.clients`` / ``pfsense.openvpn.log``, #4093) +
    ``OPENVPN_CSC_OPS`` (``pfsense.openvpn.address.next_free`` and
    ``pfsense.openvpn.csc.sync``) + ``OPENVPN_USER_OPS``
    (``pfsense.openvpn.user.create`` / ``pfsense.openvpn.user.delete``, #3993) +
    ``OPENVPN_RULE_OPS`` (``pfsense.openvpn.rule.sync``, #3993) +
    ``CONFIG_HISTORY_OPS`` (``pfsense.config.history``, #4989).
    Thirty-two ops total.

    Implemented as a function call rather than a literal-and-splat at
    module level so the import order stays linear: ``ops.py`` defines
    :class:`PfSenseOp` + ``_PFSENSE_ABOUT_OP``, then imports the read
    ops from :mod:`meho_backplane.connectors.pfsense.ops_read`, the
    write ops from :mod:`meho_backplane.connectors.pfsense.ops_write`,
    and the destructive deletes from
    :mod:`meho_backplane.connectors.pfsense.ops_delete`. The arrangement
    keeps the canary op co-located with the dataclass while the larger
    read / write / delete surfaces live in their own modules next to
    their parsers. Mirrors
    :func:`meho_backplane.connectors.bind9.ops._bind9_ops`.
    """
    from meho_backplane.connectors.pfsense.ops_config_history_meta import CONFIG_HISTORY_OPS
    from meho_backplane.connectors.pfsense.ops_config_reads import CONFIG_READ_OPS
    from meho_backplane.connectors.pfsense.ops_delete import DELETE_OPS
    from meho_backplane.connectors.pfsense.ops_diag import DIAG_OPS
    from meho_backplane.connectors.pfsense.ops_filter_rule import FILTER_RULE_OPS
    from meho_backplane.connectors.pfsense.ops_mgmt_flow import MGMT_FLOW_OPS
    from meho_backplane.connectors.pfsense.ops_openvpn_csc import OPENVPN_CSC_OPS
    from meho_backplane.connectors.pfsense.ops_openvpn_meta import OPENVPN_OPS
    from meho_backplane.connectors.pfsense.ops_openvpn_rule import OPENVPN_RULE_OPS
    from meho_backplane.connectors.pfsense.ops_openvpn_user import OPENVPN_USER_OPS
    from meho_backplane.connectors.pfsense.ops_read import READ_OPS
    from meho_backplane.connectors.pfsense.ops_user_write import USER_WRITE_OPS
    from meho_backplane.connectors.pfsense.ops_write import WRITE_OPS

    return (
        _PFSENSE_ABOUT_OP,
        *READ_OPS,
        *CONFIG_READ_OPS,
        *CONFIG_HISTORY_OPS,
        *WRITE_OPS,
        *DELETE_OPS,
        *FILTER_RULE_OPS,
        *MGMT_FLOW_OPS,
        *USER_WRITE_OPS,
        *DIAG_OPS,
        *OPENVPN_OPS,
        *OPENVPN_CSC_OPS,
        *OPENVPN_USER_OPS,
        *OPENVPN_RULE_OPS,
    )


#: The ops :class:`PfSenseConnector` registers at lifespan startup.
#: T1 shipped ``pfsense.about``; T2 (#847) adds the 7 read ops
#: (``pfsense.version``, ``pfsense.firewall.rules``,
#: ``pfsense.firewall.state``, ``pfsense.nat.rules``,
#: ``pfsense.interface.list``, ``pfsense.gateway.list``,
#: ``pfsense.config.show``); #2849 adds ``pfsense.dhcp.leases``; #3090
#: adds the first write ops (``pfsense.gateway.add``,
#: ``pfsense.route.static.add``); #3232 adds the first governed
#: destructive deletes (``pfsense.nat.delete``, ``pfsense.alias.delete``);
#: #3313 adds the teardown-inverse deletes (``pfsense.route.static.delete``,
#: ``pfsense.gateway.delete``, ``pfsense.alias.member.remove``)
#: #252 adds the management-plane flow classifier
#: (``pfsense.mgmt_flow.summary``) via the ``ops_mgmt_flow`` module;
#: #3954 adds the allow-listed config reads (``pfsense.user.list``,
#: ``pfsense.route.static.list``) via the ``ops_config_reads`` module;
#: #3850 adds the firewall rule add / delete (``pfsense.filter.rule.add``,
#: ``pfsense.filter.rule.delete``) via the ``ops_filter_rule`` module;
#: #3937 adds the governed user writes (``pfsense.user.disable``,
#: ``pfsense.user.enable``) via the ``ops_user_write`` module; #3965 adds
#: the read ``pfsense.diag.ping`` via the ``ops_diag`` module -- 24 ops
#: total. The shape of each follow-on PR is "import a new
#: module-level tuple and splat it into :data:`PFSENSE_OPS` via
#: :func:`_pfsense_ops`" -- the registration walk in
#: :meth:`PfSenseConnector.register_operations` does not need to
#: change.
PFSENSE_OPS: tuple[PfSenseOp, ...] = _pfsense_ops()
