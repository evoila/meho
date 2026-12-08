# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""The policy files of the policy plan test's guide pass MEHO's own policy file reader.

The guide (``docs/acceptance/policy-plan-e2e.md``) and the example stand-in
file (``scripts/acceptance/policy-plan-e2e.example.yaml``) each show two
policy files: the install's (``limits``) and the tenant's (``agents``).
An operator imports them as shown. This test reads each file with the
reader of an import (:func:`parse_policy_file`) and checks it as an import
does (:func:`check_document`): the install's file at install scope, the
tenant's file at tenant scope with the install's file above it.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from meho_backplane.policy.document import document_of, parse_policy_file
from meho_backplane.policy.validate import check_document
from meho_backplane.settings import get_settings

_ROOT = Path(__file__).resolve().parents[2]
_GUIDE = _ROOT / "docs" / "acceptance" / "policy-plan-e2e.md"
_EXAMPLE = _ROOT / "scripts" / "acceptance" / "policy-plan-e2e.example.yaml"


@pytest.fixture(autouse=True)
def _settings_env(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setenv("KEYCLOAK_ISSUER_URL", "https://keycloak.test/realms/meho")
    monkeypatch.setenv("KEYCLOAK_AUDIENCE", "meho-backplane")
    monkeypatch.setenv("VAULT_ADDR", "https://vault.test")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def _guide_files() -> list[str]:
    text = _GUIDE.read_text(encoding="utf-8")
    return re.findall(r"The (?:install|tenant)'s policy file:\s*```yaml\n(.*?)```", text, re.S)


def _example_files() -> list[str]:
    text = _EXAMPLE.read_text(encoding="utf-8")
    parts = re.findall(r"(?m)^ *# The (?:install|tenant)'s policy file:\n((?: *# {3}.*\n)+)", text)
    return [re.sub(r"(?m)^ *# {3}", "", part) for part in parts]


def _read(text: str) -> dict[str, Any]:
    parsed = parse_policy_file(text.encode())
    assert parsed.mistakes == [], text
    assert parsed.model is not None
    return document_of(parsed.model)


@pytest.mark.parametrize("files", [_guide_files, _example_files], ids=["guide", "example"])
def test_the_install_and_the_tenant_file_import(files: Callable[[], list[str]]) -> None:
    found = files()
    assert len(found) == 2
    install_text, tenant_text = found
    install = _read(install_text)
    assert set(install) >= {"limits"}
    assert check_document(install, scope="install", install_document=None, ops=[]) == []
    tenant = _read(tenant_text)
    assert set(tenant) >= {"agents"}
    assert check_document(tenant, scope="tenant", install_document=install, ops=[]) == []
