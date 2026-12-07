#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group
"""Helpers of the appliance release test (#4816).

  wizard.py options <spec file> <vm name>
      Read the options file that `govc import.spec <ova>` wrote, fill in
      the wizard fields as an admin fills them in, and print the new file.
      The values come from the environment (see FIELDS). It stops when the
      OVA asks for a field this script does not know, or lacks one it
      fills: then the wizard changed, and the test must change with it.

  wizard.py password
      Print a new random password that meets the appliance's password rules
      (deploy/appliance/product-section.xml, admin.password).

Exit codes: 0 done; 1 the spec does not fit, or a value is missing; 2 wrong
usage.
"""

from __future__ import annotations

import json
import os
import secrets
import string
import sys

# Wizard field -> environment variable. The three cluster fields stay empty
# for a single appliance; net.mode is static.
FIELDS = {
    "hostname": "MEHO_TEST_HOSTNAME",
    "net.ntp": "MEHO_TEST_NTP",
    "net.ip": "MEHO_TEST_ADDRESS",
    "net.gateway": "MEHO_TEST_GATEWAY",
    "net.dns": "MEHO_TEST_DNS",
    "net.admin_network": "MEHO_TEST_ADMIN_NETWORK",
    "admin.password": "MEHO_TEST_ADMIN_PASSWORD",
    "admin.ssh_key": "MEHO_TEST_SSH_KEY",
}
FIXED = {"net.mode": "static", "cluster.join.address": "", "cluster.join.token": "", "cluster.vip": ""}
# The OVA's one network; see rewrite-ovf.sh.
OVA_NETWORK = "VM Network"

# Characters of a test password. No quote, backslash, space or $: the value
# goes through expect, ssh and sudo -S.
SPECIALS = "#!%+=_-"
ALPHABET = string.ascii_letters + string.digits + SPECIALS


def fill_spec(spec: dict, values: dict[str, str], network: str, name: str) -> dict:
    """The import options with the wizard fields filled in."""
    mapping = spec.get("PropertyMapping")
    if not isinstance(mapping, list):
        raise ValueError("the spec has no PropertyMapping: is this the spec of the MEHO appliance OVA?")  # noqa: TRY004 -- main reports every bad spec the same way
    wanted = {**values, **FIXED}
    keys = [item.get("Key") for item in mapping]
    unknown = sorted(set(keys) - set(wanted))
    missing = sorted(set(wanted) - set(keys))
    if unknown or missing:
        raise ValueError(
            f"the OVA's wizard fields changed: unknown {unknown or 'none'}, missing {missing or 'none'}. "
            "Change FIELDS in wizard.py to match product-section.xml."
        )
    networks = spec.get("NetworkMapping") or []
    if [n.get("Name") for n in networks] != [OVA_NETWORK]:
        raise ValueError(f"the OVA must have the one network '{OVA_NETWORK}'.")
    return {
        **spec,
        "Name": name,
        "DiskProvisioning": "thin",
        "PowerOn": False,
        "PropertyMapping": [{"Key": key, "Value": wanted[key]} for key in keys],
        "NetworkMapping": [{"Name": OVA_NETWORK, "Network": network}],
    }


def meets_rules(password: str, username: str = "admin") -> bool:
    """The rules of the wizard field, without the dictionary check: at least
    14 characters; an upper, a lower, a digit and another character; no
    character more than 3 times in a row; no run of more than 3 such as abcd
    or 4321; not the user name, also not reversed."""
    if len(password) < 14:
        return False
    if not (
        any(c.isupper() for c in password)
        and any(c.islower() for c in password)
        and any(c.isdigit() for c in password)
        and any(not c.isalnum() for c in password)
    ):
        return False
    for i in range(len(password) - 3):
        four = password[i : i + 4]
        if len(set(four)) == 1:
            return False
        steps = {ord(four[j + 1]) - ord(four[j]) for j in range(3)}
        if steps in ({1}, {-1}):
            return False
    lower = password.lower()
    return username not in lower and username[::-1] not in lower


def new_password(length: int = 24) -> str:
    """A random password that meets the rules. Random characters pass the
    dictionary check."""
    while True:
        password = "".join(secrets.choice(ALPHABET) for _ in range(length))
        if meets_rules(password):
            return password


def main(argv: list[str]) -> int:
    if argv == ["password"]:
        print(new_password())
        return 0
    if argv[:1] == ["options"] and len(argv) == 3:
        missing = [env for env in [*FIELDS.values(), "GOVC_NETWORK"] if not os.environ.get(env)]
        if missing:
            print(f"[FAIL] wizard.py: the environment variable {missing[0]} is not set.", file=sys.stderr)
            return 1
        values = {key: os.environ[env] for key, env in FIELDS.items()}
        try:
            with open(argv[1], encoding="utf-8") as spec_file:
                spec = json.load(spec_file)
            options = fill_spec(spec, values, os.environ["GOVC_NETWORK"], argv[2])
        except (OSError, ValueError) as err:
            print(f"[FAIL] wizard.py: {err}", file=sys.stderr)
            return 1
        json.dump(options, sys.stdout, indent=2)
        print()
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
