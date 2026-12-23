# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Docs checks for the OpenBao unseal key default path (#7780).

The default Kubernetes install keeps the unseal key in
``<release>-core-vault-unseal``, so OpenBao unseals itself and the person
never reads or copies the key by hand. The only place a hand-copy command
may appear is the non-default "From self-unseal to keyholder at boot"
section on ``docs-site/install/openbao-unseal-key.md``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]

_K8S_INSTALL_PAGES = (
    "docs-site/install/index.md",
    "docs-site/install/form-3-your-kubernetes.md",
    "docs-site/install/form-3-vks.md",
    "docs-site/install/form-3-openshift.md",
)
_UNSEAL_PAGE = "docs-site/install/openbao-unseal-key.md"
_HARDENING_PAGE = "docs-site/install/hardening-guide.md"
_KEYHOLDER_HEADING = "### From self-unseal to keyholder at boot"

_UNSEAL_VERBS = frozenset({"get", "delete", "extract"})
_SECRET_TOKENS = frozenset({"secret", "secrets"})
_SECRET_PREFIXES = ("secret/", "secrets/")


def _join_continuations(text: str) -> list[str]:
    joined: list[str] = []
    buf = ""
    for raw in text.splitlines():
        if raw.endswith("\\"):
            buf += raw[:-1] + " "
        else:
            joined.append(buf + raw)
            buf = ""
    if buf:
        joined.append(buf)
    return joined


def _is_unseal_secret_command(line: str) -> bool:
    """Linear-time check for a get/delete/extract command on a core-vault-unseal Secret."""
    if "core-vault-unseal" not in line:
        return False
    tokens = [tok.strip("`'\",;()") for tok in line.split()]
    for idx, tok in enumerate(tokens):
        if tok not in _UNSEAL_VERBS:
            continue
        pos = idx + 1
        while pos < len(tokens):
            cur = tokens[pos]
            if cur in _SECRET_TOKENS or cur.startswith(_SECRET_PREFIXES):
                return any("core-vault-unseal" in item for item in tokens[pos:])
            if cur.startswith("-"):
                pos += 1
                if (
                    "=" not in cur
                    and pos < len(tokens)
                    and not tokens[pos].startswith("-")
                    and tokens[pos] not in _SECRET_TOKENS
                    and not tokens[pos].startswith(_SECRET_PREFIXES)
                ):
                    pos += 1
                continue
            break
    return False


def _unseal_secret_commands(markdown: str) -> list[str]:
    """Return any command line in *markdown* that reads or deletes the unseal Secret."""
    return [
        line.strip() for line in _join_continuations(markdown) if _is_unseal_secret_command(line)
    ]


def _split_heading_section(markdown: str, heading_prefix: str) -> tuple[str, str]:
    """Return ``(section_body, rest_of_page)`` for the first matching heading.

    Ignores ``#`` comments inside fenced code blocks so shell comments such as
    ``# macOS`` never close a section early.
    """
    lines = markdown.splitlines(keepends=True)
    start: int | None = None
    level = 0
    in_fence = False
    for idx, line in enumerate(lines):
        stripped = line.lstrip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if line.startswith(heading_prefix):
            start = idx
            level = len(line) - len(line.lstrip("#"))
            break
    if start is None:
        return "", markdown
    end = len(lines)
    in_fence = False
    for idx in range(start + 1, len(lines)):
        stripped = lines[idx].lstrip()
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if stripped.startswith("#"):
            hashes = len(stripped) - len(stripped.lstrip("#"))
            if 0 < hashes <= level and stripped[hashes : hashes + 1] == " ":
                end = idx
                break
    section = "".join(lines[start:end])
    outside = "".join(lines[:start] + lines[end:])
    return section, outside


@pytest.mark.parametrize("page", _K8S_INSTALL_PAGES)
def test_default_kubernetes_install_pages_never_read_the_unseal_key(page: str) -> None:
    text = (_REPO_ROOT / page).read_text(encoding="utf-8")
    flat = " ".join(text.split())
    lower = flat.lower()

    assert _unseal_secret_commands(text) == [], page
    assert "unseal-key.txt" not in text, page
    assert "check-openbao-unseal.sh" not in text, page
    assert "openbao-unseal-key.md#save-the-key-now" not in text, page
    assert "core-vault-unseal" in text, page
    assert "unseals itself" in flat, page
    assert "Do not copy the key and do not delete the Secret" in flat, page
    assert "encrypted cluster backup" in lower, page
    assert "put the secret back first" in lower and "if either one is missing" in lower, page
    assert "every password stored in meho is lost and must be typed in again" in lower, page
    assert "openbao-unseal-key.md#keep-a-safe-copy" in text, page


def test_openbao_unseal_key_page_documents_backup_and_restricts_hand_copy() -> None:
    text = (_REPO_ROOT / _UNSEAL_PAGE).read_text(encoding="utf-8")

    keep_copy, _ = _split_heading_section(text, "## Keep a safe copy")
    keep_flat = " ".join(keep_copy.split()).lower()
    assert keep_copy, "Missing '## Keep a safe copy' section"
    assert "kubernetes" in keep_flat and "form 3" in keep_flat
    assert "vmware appliance (form 1)" in keep_flat and "linux server (form 2)" in keep_flat
    assert "<release>-core-vault-unseal" in keep_flat
    assert "openbao disk" in keep_flat and "together" in keep_flat
    assert "encrypted backup store" in keep_flat
    assert "first" in keep_flat and "then the openbao disk" in keep_flat
    assert "if either one is missing" in keep_flat
    assert "every password stored in meho is lost and must be typed in again" in keep_flat
    assert _unseal_secret_commands(keep_copy) == []

    keyholder, outside_keyholder = _split_heading_section(text, _KEYHOLDER_HEADING)
    assert keyholder, f"Missing '{_KEYHOLDER_HEADING}' section"
    assert "not the default" in keyholder.lower()
    assert "kubernetes (form 3)" in keyholder.lower()
    assert _unseal_secret_commands(outside_keyholder) == []

    # Hand-copy stays as step 1 before deleting the Secret inside keyholder at boot.
    keyholder_cmds = _unseal_secret_commands(keyholder)
    assert any("get secret" in cmd for cmd in keyholder_cmds)
    assert any("delete secret" in cmd for cmd in keyholder_cmds)
    assert keyholder.index("get secret") < keyholder.index("delete secret")


def test_hardening_guide_distinguishes_form_3_self_unseal_from_forms_1_and_2() -> None:
    text = (_REPO_ROOT / _HARDENING_PAGE).read_text(encoding="utf-8")
    flat = " ".join(text.split())
    lower = flat.lower()

    assert _unseal_secret_commands(text) == []
    assert "Form 3 (your Kubernetes) in self-unseal mode" in flat
    assert "do not copy the unseal key by hand" in lower
    assert (
        "encrypted cluster backup holds `<release>-core-vault-unseal` and the OpenBao disk" in flat
    )
    assert "Forms 1 and 2, and keyholder at boot" in flat


@pytest.mark.parametrize(
    ("sample", "expected_match"),
    [
        (
            "kubectl -n meho get secret meho-core-vault-unseal \\\n"
            "  -o jsonpath='{.data.key}' | base64 -d | pbcopy",
            True,
        ),
        (
            "kubectl get -n meho secret meho-core-vault-unseal -o jsonpath='{.data.key}'",
            True,
        ),
        (
            "kubectl get --namespace=meho --ignore-not-found secret/meho-core-vault-unseal",
            True,
        ),
        (
            "kubectl -n $NS get secret $REL-core-vault-unseal -o jsonpath='{.data.key}'",
            True,
        ),
        (
            "kubectl -n meho delete secret meho-core-vault-unseal",
            True,
        ),
        (
            "kubectl delete -n meho secret meho-core-vault-unseal",
            True,
        ),
        (
            "oc extract secret/meho-core-vault-unseal --to=-",
            True,
        ),
        (
            "kubectl get " + "-- - " * 200 + "secret meho-core-vault-unseal",
            True,
        ),
        (
            "kubectl get " + "-- - " * 200 + "configmap meho-core-vault-unseal",
            False,
        ),
        (
            "kubectl -n meho get secret meho-core-first-login -o jsonpath='{.data.admin_password}'",
            False,
        ),
        (
            "Do not copy the key and do not delete the Secret `$REL-core-vault-unseal`.",
            False,
        ),
        (
            "OpenBao keeps its unseal key in the Secret `meho-core-vault-unseal`.",
            False,
        ),
    ],
)
def test_unseal_command_detector_catches_reads_and_deletes(
    sample: str, expected_match: bool
) -> None:
    assert bool(_unseal_secret_commands(sample)) is expected_match


def test_section_guard_flags_unseal_read_outside_keyholder_section() -> None:
    bad_page = (
        "## Keep a safe copy\n\n"
        "kubectl -n meho get secret meho-core-vault-unseal -o jsonpath='{.data.key}'\n\n"
        "### From self-unseal to keyholder at boot (not the default)\n\n"
        "```bash\n"
        "# macOS\n"
        "kubectl -n meho delete secret meho-core-vault-unseal\n"
        "```\n"
    )
    section, outside = _split_heading_section(bad_page, _KEYHOLDER_HEADING)
    assert "delete secret meho-core-vault-unseal" in section
    assert _unseal_secret_commands(outside)
