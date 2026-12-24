# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Tests for ``scripts/release/security_sheet.py``.

The script writes the security sheet of a release from the data the
release job collects. The tests run it as a subprocess against a data
folder in ``tmp_path``, with the real template from ``docs/security/``.
They check the normal case, every input that must stop the script, and
that the sheet never reads as "nothing found" when the data is broken.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Any, cast

import pytest
import yaml


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


_SCRIPT = _repo_root() / "scripts" / "release" / "security_sheet.py"
_TEMPLATE = _repo_root() / "docs" / "security" / "security-sheet-template.md"
_WORKFLOW = _repo_root() / ".github" / "workflows" / "security-sheet.yml"

_IMAGE_DIGEST = "sha256:" + "a" * 64
_CHART_DIGEST = "sha256:" + "b" * 64

_FACTS = {
    "tag": "v1.0.0",
    "commit": "0123456789abcdef0123456789abcdef01234567",
    "image_digest": _IMAGE_DIGEST,
    "chart_digest": _CHART_DIGEST,
    "made_on": "2026-11-07",
}

_MEHO_REF = "ghcr.io/evoila/meho@" + _IMAGE_DIGEST
_PG_NAME = "docker.io/library/postgres:17.6"
_PG_DIGEST = "sha256:" + "c" * 64
_PG_REF = "docker.io/library/postgres@" + _PG_DIGEST
_IMAGES = f"ghcr.io/evoila/meho:v1.0.0 {_IMAGE_DIGEST}\n{_PG_NAME} {_PG_DIGEST}\n"

_PORTS = "80/tcp open\n443/tcp open\n22/tcp admin-network\n6443/tcp closed\n8472/udp closed\n"


def _vuln(vid: str, severity: str, fixed: str | None = None) -> dict[str, Any]:
    item: dict[str, Any] = {
        "VulnerabilityID": vid,
        "PkgName": "libexample",
        "InstalledVersion": "1.0",
        "Severity": severity,
    }
    if fixed is not None:
        item["FixedVersion"] = fixed
    return item


def _trivy(*vulns: dict[str, Any], ref: str = _MEHO_REF) -> dict[str, Any]:
    results: list[dict[str, Any]] = [
        {"Target": f"{ref} (debian 12.12)", "Class": "os-pkgs", "Type": "debian"},
        {"Target": "Python", "Class": "lang-pkgs", "Type": "python-pkg"},
    ]
    if vulns:
        results[0]["Vulnerabilities"] = list(vulns)
    return {"SchemaVersion": 2, "ArtifactName": ref, "Results": results}


def _scans(meho: Any = None, pg: Any = None) -> dict[str, Any]:
    """The trivy/ folder: one report for each image of _IMAGES."""
    return {
        "image-1.json": _trivy() if meho is None else meho,
        "image-2.json": _trivy(ref=_PG_REF) if pg is None else pg,
    }


_SBOM = {
    "spdxVersion": "SPDX-2.3",
    "creationInfo": {"creators": ["Organization: Anchore, Inc", "Tool: syft-1.54.0"]},
    "packages": [{"name": "python"}, {"name": "openssl"}, {"name": "fastapi"}],
}

_TRIVYIGNORE = "# Dated exceptions.\n# <finding id> exp:<YYYY-MM-DD>\n"

_CIS_EXCEPTIONS = """# CIS exceptions of the MEHO appliance

Some text.

| Scanner rule | CIS | Fails on | Why it fails |
| --- | --- | --- | --- |
| `grub2_password` | 1.4.1 | the build | Set at first start. |
"""


def _data(tmp_path: Path, **override: Any) -> Path:
    data = tmp_path / "data"
    data.mkdir()
    files: dict[str, Any] = {
        "facts.json": _FACTS,
        "images.txt": _IMAGES,
        "trivy": _scans(),
        "sbom.spdx.json": _SBOM,
        "ports.txt": _PORTS,
        "trivyignore": _TRIVYIGNORE,
        "cis-exceptions.md": _CIS_EXCEPTIONS,
    }
    names = {
        "facts_json": "facts.json",
        "images_txt": "images.txt",
        "trivy": "trivy",
        "sbom_spdx_json": "sbom.spdx.json",
        "ports_txt": "ports.txt",
        "trivyignore": "trivyignore",
        "cis_exceptions": "cis-exceptions.md",
    }
    files.update({names[key]: value for key, value in override.items()})
    for name, value in files.items():
        if value is None:
            continue
        if name == "trivy":
            (data / name).mkdir()
            for report, content in value.items():
                text = content if isinstance(content, str) else json.dumps(content)
                (data / name / report).write_text(text, encoding="utf-8")
            continue
        text = value if isinstance(value, str) else json.dumps(value)
        (data / name).write_text(text, encoding="utf-8")
    return data


def _run(data: Path, *extra: str) -> tuple[subprocess.CompletedProcess[str], str | None]:
    out = data.parent / "sheet.md"
    proc = subprocess.run(
        [sys.executable, str(_SCRIPT), "--data", str(data), "--out", str(out), *extra],
        capture_output=True,
        text=True,
        check=False,
    )
    return proc, out.read_text(encoding="utf-8") if out.exists() else None


def test_writes_every_measured_part(tmp_path: Path) -> None:
    meho = _trivy(
        _vuln("CVE-2026-0001", "HIGH"),
        _vuln("CVE-2026-0002", "MEDIUM", fixed="1.1"),
        _vuln("CVE-2026-0003", "CRITICAL"),
        _vuln("CVE-2026-0004", "LOW"),
    )
    pg = _trivy(_vuln("CVE-2026-0005", "HIGH", fixed="2.0"), ref=_PG_REF)
    proc, sheet = _run(_data(tmp_path, trivy=_scans(meho, pg)))
    assert proc.returncode == 0, proc.stderr
    assert sheet is not None
    assert "{{" not in sheet
    assert sheet.startswith("# MEHO 1.0.0: security sheet")
    assert f"ghcr.io/evoila/meho@{_IMAGE_DIGEST}" in sheet
    assert f"ghcr.io/evoila/meho-chart@{_CHART_DIGEST}" in sheet
    assert "image.yml@refs/tags/v1.0.0" in sheet
    assert "| 22/tcp | admin-network |" in sheet
    assert "| 8472/udp | closed |" in sheet
    # The totals count the findings of both images.
    assert "| CRITICAL | 0 | 1 |" in sheet
    assert "| HIGH | 1 | 1 |" in sheet
    assert "| MEDIUM | 1 | 0 |" in sheet
    # One row per image, with its digest.
    assert f"| `ghcr.io/evoila/meho:v1.0.0` | `{_IMAGE_DIGEST}` | 1 | 1 | 1 | 1 | 0 |" in sheet
    assert f"| `{_PG_NAME}` | `{_PG_DIGEST}` | 0 | 1 | 0 | 0 | 0 |" in sheet
    # CRITICAL first, then HIGH; MEDIUM and LOW are only counted.
    assert sheet.index("CVE-2026-0003") < sheet.index("CVE-2026-0001")
    assert sheet.index("CVE-2026-0001") < sheet.index("CVE-2026-0005")
    assert f"| CVE-2026-0005 | HIGH | {_PG_NAME} | libexample | 1.0 | 2.0 |" in sheet
    assert "| CVE-2026-0001 | HIGH | ghcr.io/evoila/meho:v1.0.0 |" in sheet
    assert "CVE-2026-0002" not in sheet
    assert "- Packages listed: 3" in sheet
    assert "- Made by: syft-1.54.0" in sheet
    assert "`meho-sbom-v1.0.0.spdx.json`" in sheet
    assert "`meho-vulnerability-scan-v1.0.0.json`" in sheet
    assert "| `grub2_password` | 1.4.1 | the build | Set at first start. |" in sheet
    assert "blob/v1.0.0/deploy/appliance/cis/not-applicable.md" in sheet
    # No lab folder: the three lab parts say so, they are not left empty.
    assert sheet.count("Not measured for this release yet.") == 3


def test_one_image_under_two_names_is_one_scan(tmp_path: Path) -> None:
    """The download names a digest-pinned image twice: by its tag and by digest-<hex>."""
    busybox = "sha256:" + "d" * 64
    pgvector = "sha256:" + "e" * 64
    images = (
        _IMAGES
        + f"docker.io/library/busybox:1.37 {busybox}\n"
        + f"docker.io/library/busybox:digest-{busybox[7:]} {busybox}\n"
        + f"docker.io/pgvector/pgvector:digest-{pgvector[7:]} {pgvector}\n"
    )
    scans = {
        **_scans(),
        "image-3.json": _trivy(
            _vuln("CVE-2026-0007", "HIGH"), ref="docker.io/library/busybox@" + busybox
        ),
        "image-4.json": _trivy(ref="docker.io/pgvector/pgvector@" + pgvector),
    }
    proc, sheet = _run(_data(tmp_path, images_txt=images, trivy=scans))
    assert proc.returncode == 0, proc.stderr
    assert sheet is not None
    # One row, and its finding counted once.
    assert f"| `docker.io/library/busybox:1.37` | `{busybox}` | 0 | 1 | 0 | 0 | 0 |" in sheet
    assert sheet.count(busybox) == 1
    assert "| HIGH | 0 | 1 |" in sheet
    # A digest-only name shows the image without the digest-<hex> tag.
    assert f"| `docker.io/pgvector/pgvector` | `{pgvector}` |" in sheet
    assert "digest-" not in sheet


def _nothing_to_check(ref: str, **metadata: Any) -> dict[str, Any]:
    """A Trivy report of an image without an OS and without packages (like busybox).

    Trivy 0.70 leaves "Results" out, and its "Metadata" has no "OS".
    """
    return {
        "SchemaVersion": 2,
        "ArtifactName": ref,
        "ArtifactType": "container_image",
        "Metadata": {
            "ImageID": "sha256:" + "f" * 64,
            "DiffIDs": ["sha256:" + "9" * 64],
            **metadata,
        },
    }


@pytest.mark.parametrize("results", [None, []], ids=["no Results", "empty Results"])
def test_image_with_nothing_to_check_is_a_passed_scan(
    tmp_path: Path, results: list[Any] | None
) -> None:
    """Issue #6082: busybox has no OS and no packages, so Trivy reports no target."""
    busybox = "sha256:" + "d" * 64
    images = (
        _IMAGES
        + f"docker.io/library/busybox:1.37 {busybox}\n"
        + f"docker.io/library/busybox:digest-{busybox[7:]} {busybox}\n"
    )
    report = _nothing_to_check("docker.io/library/busybox@" + busybox)
    if results is not None:
        report["Results"] = results
    proc, sheet = _run(_data(tmp_path, images_txt=images, trivy={**_scans(), "b.json": report}))
    assert proc.returncode == 0, proc.stderr
    assert sheet is not None
    assert f"| `docker.io/library/busybox:1.37` | `{busybox}` | 0 | 0 | 0 | 0 | 0 |" in sheet
    assert (
        "Trivy read these images, but found no operating system and no packages in them "
        "that it can check, so it has no findings for them: `docker.io/library/busybox:1.37`."
    ) in sheet
    assert "**CRITICAL and HIGH findings:**\n\nNone." in sheet


def test_clean_scans_have_no_nothing_to_check_line(tmp_path: Path) -> None:
    proc, sheet = _run(_data(tmp_path))
    assert proc.returncode == 0, proc.stderr
    assert sheet is not None
    assert "no packages in them" not in sheet


@pytest.mark.parametrize(
    ("report", "message"),
    [
        (
            {"SchemaVersion": 2, "ArtifactName": _PG_REF},
            "has no scanned target and no image ID or layers",
        ),
        (
            {"SchemaVersion": 2, "ArtifactName": _PG_REF, "Metadata": {}},
            "has no scanned target and no image ID or layers",
        ),
        (
            _nothing_to_check(_PG_REF, ImageID=""),
            "has no scanned target and no image ID or layers",
        ),
        (
            _nothing_to_check(_PG_REF, DiffIDs=[]),
            "has no scanned target and no image ID or layers",
        ),
        (
            _nothing_to_check(_PG_REF, OS={"Family": "debian", "Name": "12.12"}),
            "found an operating system in the image but has no scanned target",
        ),
        (
            {**_nothing_to_check(_PG_REF), "Results": {}},
            "has a 'Results' value that is not a list",
        ),
    ],
    ids=["no metadata", "empty metadata", "no image id", "no layers", "os found", "bad results"],
)
def test_scan_that_did_not_read_the_image_still_stops(
    tmp_path: Path, report: dict[str, Any], message: str
) -> None:
    proc, sheet = _run(_data(tmp_path, trivy=_scans(pg=report)))
    assert proc.returncode == 2
    assert f"trivy/image-2.json {message}" in proc.stderr
    assert sheet is None


def test_clean_scan_says_none(tmp_path: Path) -> None:
    proc, sheet = _run(_data(tmp_path))
    assert proc.returncode == 0, proc.stderr
    assert sheet is not None
    assert "| CRITICAL | 0 | 0 |" in sheet
    assert "**CRITICAL and HIGH findings:**\n\nNone." in sheet
    assert "(the scan exception list):**\n\nNone." in sheet


def test_lists_active_scan_exceptions(tmp_path: Path) -> None:
    ignore = _TRIVYIGNORE + "CVE-2026-0009 exp:2026-12-31\n"
    proc, sheet = _run(_data(tmp_path, trivyignore=ignore))
    assert proc.returncode == 0, proc.stderr
    assert sheet is not None
    assert "- `CVE-2026-0009 exp:2026-12-31`" in sheet


def test_lab_results_are_included_without_addresses(tmp_path: Path) -> None:
    data = _data(tmp_path)
    lab = tmp_path / "lab"
    lab.mkdir()
    (lab / "ports.txt").write_text(
        "Nmap scan report for 192.0.2.10\nPORT    STATE SERVICE\n443/tcp open  https\n",
        encoding="utf-8",
    )
    (lab / "rke2-cis.txt").write_text("```\nall checks passed\n", encoding="utf-8")
    (lab / "ubuntu-cis.txt").write_text(
        "# CIS Ubuntu Linux 24.04 LTS Benchmark v1.0.0, Level 1 - Server\n"
        "pass sshd_disable_root_login\n"
        "pass package_aide_installed\n"
        "notapplicable sysctl_net_ipv4_ip_forward\n"
        "fail grub2_password\n",
        encoding="utf-8",
    )
    proc, sheet = _run(data, "--lab", str(lab))
    assert proc.returncode == 0, proc.stderr
    assert sheet is not None
    assert "192.0.2.10" not in sheet
    assert "Nmap scan report for <address>" in sheet
    # A fence in the text gets a longer fence around it.
    assert "````text\n```\nall checks passed\n````" in sheet
    assert "| pass | 2 |" in sheet
    assert "| notapplicable | 1 |" in sheet
    assert "| `grub2_password` | fail |" in sheet
    assert "sshd_disable_root_login" not in sheet
    assert "Not measured for this release yet." not in sheet


@pytest.mark.parametrize(
    "line",
    [
        "Scanned 192.0.2.10.",
        "host 192.0.2.10:6443",
        "end.192.0.2.10 next",
        "(192.0.2.10)",
    ],
)
def test_an_address_is_hidden_wherever_it_stands(tmp_path: Path, line: str) -> None:
    lab = tmp_path / "lab"
    lab.mkdir()
    (lab / "ports.txt").write_text(line + "\nversion 1.2.3.4.5\n", encoding="utf-8")
    proc, sheet = _run(_data(tmp_path), "--lab", str(lab))
    assert proc.returncode == 0, proc.stderr
    assert sheet is not None
    assert "192.0.2.10" not in sheet
    assert "<address>" in sheet
    # Five numbers in a row are not an address; the text stays as it is.
    assert "version 1.2.3.4.5" in sheet


def _lab(tmp_path: Path, name: str = "lab") -> Path:
    lab = tmp_path / name
    lab.mkdir()
    (lab / "ports.txt").write_text("443/tcp open  https\n", encoding="utf-8")
    (lab / "rke2-cis.txt").write_text("all checks passed\n", encoding="utf-8")
    (lab / "ubuntu-cis.txt").write_text("pass a_rule\nfail grub2_password\n", encoding="utf-8")
    return lab


def test_rerun_keeps_lab_results_of_the_previous_sheet(tmp_path: Path) -> None:
    data = _data(tmp_path)
    proc, first = _run(data, "--lab", str(_lab(tmp_path)))
    assert proc.returncode == 0, proc.stderr
    assert first is not None
    previous = tmp_path / "previous-sheet.md"
    previous.write_text(first, encoding="utf-8")

    # The release job runs again: no lab folder, the sheet of the release.
    proc, second = _run(data, "--previous", str(previous))
    assert proc.returncode == 0, proc.stderr
    assert second == first
    assert "Not measured for this release yet." not in second


def test_lab_folder_replaces_the_previous_sheet(tmp_path: Path) -> None:
    data = _data(tmp_path)
    proc, first = _run(data, "--lab", str(_lab(tmp_path)))
    assert first is not None
    previous = tmp_path / "previous-sheet.md"
    previous.write_text(first, encoding="utf-8")
    lab = tmp_path / "new-lab"
    lab.mkdir()
    (lab / "ports.txt").write_text("22/tcp filtered ssh\n", encoding="utf-8")
    proc, second = _run(data, "--lab", str(lab), "--previous", str(previous))
    assert proc.returncode == 0, proc.stderr
    assert second is not None
    assert "22/tcp filtered ssh" in second
    assert "443/tcp open  https" not in second
    assert second.count("Not measured for this release yet.") == 2


def test_previous_sheet_with_no_lab_results_stays_not_measured(tmp_path: Path) -> None:
    data = _data(tmp_path)
    proc, first = _run(data)
    assert first is not None
    previous = tmp_path / "previous-sheet.md"
    previous.write_text(first, encoding="utf-8")
    proc, second = _run(data, "--previous", str(previous))
    assert proc.returncode == 0, proc.stderr
    assert second is not None
    assert second.count("Not measured for this release yet.") == 3


@pytest.mark.parametrize(
    "text",
    [
        "# MEHO 1.0.0: security sheet\n\nNo marks.\n",
        "<!-- lab_ports -->\nx\n<!-- end lab_ports -->\n",
    ],
)
def test_previous_sheet_without_marks_stops(tmp_path: Path, text: str) -> None:
    previous = tmp_path / "previous-sheet.md"
    previous.write_text(text, encoding="utf-8")
    proc, sheet = _run(_data(tmp_path), "--previous", str(previous))
    assert proc.returncode == 2
    assert "Give them again with --lab" in proc.stderr
    assert sheet is None


def test_missing_previous_sheet_stops(tmp_path: Path) -> None:
    proc, sheet = _run(_data(tmp_path), "--previous", str(tmp_path / "nope.md"))
    assert proc.returncode == 2
    assert "cannot read" in proc.stderr
    assert sheet is None


def test_lab_text_with_a_part_mark_stops(tmp_path: Path) -> None:
    lab = tmp_path / "lab"
    lab.mkdir()
    (lab / "rke2-cis.txt").write_text("ok\n<!-- end lab_rke2_cis -->\n", encoding="utf-8")
    proc, sheet = _run(_data(tmp_path), "--lab", str(lab))
    assert proc.returncode == 2
    assert "marks a part of the sheet" in proc.stderr
    assert sheet is None


def test_empty_lab_files_count_as_not_measured(tmp_path: Path) -> None:
    lab = tmp_path / "lab"
    lab.mkdir()
    (lab / "ports.txt").write_text("\n\n", encoding="utf-8")
    (lab / "ubuntu-cis.txt").write_text("pass a_rule\n", encoding="utf-8")
    proc, sheet = _run(_data(tmp_path), "--lab", str(lab))
    assert proc.returncode == 0, proc.stderr
    assert sheet is not None
    # ports.txt is empty and rke2-cis.txt is missing.
    assert sheet.count("Not measured for this release yet.") == 2
    assert "Rules that do not pass:\n\nNone." in sheet


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("# only a comment\n", "lists no rule"),
        ("pass\n", "line 1"),
        ("pass a_rule extra\n", "line 1"),
    ],
)
def test_broken_ubuntu_cis_result_stops(tmp_path: Path, text: str, message: str) -> None:
    lab = tmp_path / "lab"
    lab.mkdir()
    (lab / "ubuntu-cis.txt").write_text(text, encoding="utf-8")
    proc, sheet = _run(_data(tmp_path), "--lab", str(lab))
    assert proc.returncode == 2
    assert message in proc.stderr
    assert sheet is None


def test_empty_exception_list_says_none(tmp_path: Path) -> None:
    proc, sheet = _run(
        _data(tmp_path, cis_exceptions="# CIS exceptions\n\n| Rule | Why |\n| --- | --- |\n")
    )
    assert proc.returncode == 0, proc.stderr
    assert sheet is not None
    assert "approved once per release):**\n\nNone." in sheet


def test_missing_lab_folder_fails(tmp_path: Path) -> None:
    proc, sheet = _run(_data(tmp_path), "--lab", str(tmp_path / "nope"))
    assert proc.returncode == 2
    assert "lab folder" in proc.stderr
    assert sheet is None


@pytest.mark.parametrize(
    ("override", "message"),
    [
        ({"facts_json": None}, "cannot read"),
        ({"facts_json": "{not json"}, "not valid JSON"),
        ({"facts_json": {**_FACTS, "commit": ""}}, "no value for 'commit'"),
        ({"facts_json": {**_FACTS, "tag": "1.0.0"}}, "is not like v1.0.0"),
        ({"facts_json": {**_FACTS, "image_digest": "sha256:short"}}, "not a sha256 digest"),
        ({"trivy": None}, "not a folder"),
        ({"trivy": {}}, "no report for"),
        ({"trivy": {"image-1.json": _trivy()}}, f"no report for: {_PG_REF}"),
        ({"trivy": _scans(pg="{not json")}, "not valid JSON"),
        ({"trivy": _scans(pg=_trivy())}, f"two reports in trivy/ scanned {_MEHO_REF}"),
        (
            {"trivy": {**_scans(), "x.json": _trivy(ref="docker.io/library/redis@" + _PG_DIGEST)}},
            "not in images.txt",
        ),
        ({"trivy": _scans(pg={"SchemaVersion": 2, "Results": []})}, "names no scanned image"),
        (
            {"trivy": _scans(pg={"SchemaVersion": 2, "ArtifactName": _PG_REF})},
            "trivy/image-2.json has no scanned target",
        ),
        (
            {"trivy": _scans(pg={"SchemaVersion": 2, "ArtifactName": _PG_REF, "Results": []})},
            "no scanned target",
        ),
        (
            {"trivy": _scans(pg={"ArtifactName": _PG_REF, "Results": [{"Target": "x"}]})},
            "SchemaVersion 2",
        ),
        (
            {
                "trivy": _scans(
                    pg={
                        "SchemaVersion": 2,
                        "ArtifactName": _PG_REF,
                        "Results": [{"Target": "x", "Vulnerabilities": {}}],
                    }
                )
            },
            "not a list",
        ),
        (
            {
                "trivy": _scans(
                    pg={
                        "SchemaVersion": 2,
                        "ArtifactName": _PG_REF,
                        "Results": [{"Target": "x", "Vulnerabilities": [{}]}],
                    }
                )
            },
            "without a VulnerabilityID",
        ),
        ({"images_txt": None}, "cannot read"),
        ({"images_txt": "\n"}, "lists no image"),
        ({"images_txt": f"ghcr.io/evoila/meho {_IMAGE_DIGEST}\n"}, "line 1"),
        ({"images_txt": "ghcr.io/evoila/meho:v1.0.0 sha256:short\n"}, "line 1"),
        (
            {"images_txt": f"{_PG_NAME} {_PG_DIGEST}\n", "trivy": {"p.json": _trivy(ref=_PG_REF)}},
            "does not hold the MEHO image",
        ),
        ({"sbom_spdx_json": {"packages": [{}]}}, "no 'spdxVersion'"),
        ({"sbom_spdx_json": {"spdxVersion": "SPDX-2.3", "packages": []}}, "lists no package"),
        ({"ports_txt": ""}, "lists no port"),
        ({"ports_txt": "443/tcp maybe\n"}, "line 1"),
        ({"trivyignore": None}, "cannot read"),
        ({"cis_exceptions": None}, "cannot read"),
    ],
)
def test_bad_data_stops_without_a_sheet(
    tmp_path: Path, override: dict[str, Any], message: str
) -> None:
    proc, sheet = _run(_data(tmp_path, **override))
    assert proc.returncode == 2
    assert message in proc.stderr
    assert sheet is None


def test_sbom_without_tool_name(tmp_path: Path) -> None:
    sbom = {"spdxVersion": "SPDX-2.3", "creationInfo": "odd", "packages": [{"name": "x"}]}
    proc, sheet = _run(_data(tmp_path, sbom_spdx_json=sbom))
    assert proc.returncode == 0, proc.stderr
    assert sheet is not None
    assert "- Made by: not named in the SBOM" in sheet


def test_template_and_script_agree(tmp_path: Path) -> None:
    """A placeholder without a value, or a value without a placeholder, fails."""
    data = _data(tmp_path)
    broken = tmp_path / "template.md"
    broken.write_text(
        _TEMPLATE.read_text(encoding="utf-8") + "\n{{ unknown_part }}\n", encoding="utf-8"
    )
    proc, _ = _run(data, "--template", str(broken))
    assert proc.returncode == 2
    assert "unknown_part" in proc.stderr

    short = tmp_path / "short.md"
    short.write_text("# {{ version }}\n", encoding="utf-8")
    proc, _ = _run(data, "--template", str(short))
    assert proc.returncode == 2
    assert "does not use" in proc.stderr


# --- The release job's steps around the previous sheet ------------------------
#
# The job fetches the sheet that is already on the release in one step and
# writes the new sheet in the next. The tests run the real step scripts from
# the workflow file, the way the runner starts a ``run:`` step, with a
# stand-in for ``gh`` on PATH.

_FAKE_GH = """#!/bin/bash
# A stand-in for gh. `release view` prints the asset names in FAKE_ASSETS,
# one per line, or fails when FAKE_VIEW_FAILS is set. `release download`
# writes a sheet to the --output path.
case "$1 $2" in
  "release view")
    if [[ -n "${FAKE_VIEW_FAILS:-}" ]]; then
      echo "HTTP 502: Bad Gateway" >&2
      exit 1
    fi
    for name in ${FAKE_ASSETS:-}; do echo "${name}"; done
    ;;
  "release download")
    while [[ $# -gt 0 ]]; do
      [[ "$1" == "--output" ]] && out="$2"
      shift
    done
    echo "the sheet of the release" > "${out}"
    ;;
  *)
    echo "unexpected gh call: $*" >&2
    exit 1
    ;;
esac
"""


def _step_script(name: str) -> str:
    workflow = cast("dict[str, Any]", yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8")))
    for step in workflow["jobs"]["sheet"]["steps"]:
        if step.get("name") == name:
            return cast("str", step["run"])
    raise AssertionError(f"step {name!r} not found in security-sheet.yml")


def _run_step(
    tmp_path: Path, name: str, data: Path, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    """Run one step as the runner does: ``bash --noprofile --norc -eo pipefail``."""
    tools = tmp_path / "bin"
    tools.mkdir(exist_ok=True)
    gh = tools / "gh"
    gh.write_text(_FAKE_GH, encoding="utf-8")
    gh.chmod(0o755)
    runner_temp = tmp_path / "runner-temp"
    runner_temp.mkdir(exist_ok=True)
    script = tmp_path / "step.sh"
    script.write_text(_step_script(name), encoding="utf-8")
    full_env = {
        "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
        "TAG": "v1.0.0",
        "GITHUB_REPOSITORY": "example/meho",
        "GH_TOKEN": "fake",
        "DATA": str(data),
        "RUNNER_TEMP": str(runner_temp),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
        **env,
    }
    return subprocess.run(
        ["bash", "--noprofile", "--norc", "-eo", "pipefail", str(script)],
        cwd=tmp_path,
        env=full_env,
        capture_output=True,
        text=True,
        check=False,
    )


_FETCH = "Fetch the sheet that is already on the release"
_WRITE = "Write the sheet"


def test_fetch_step_stops_when_the_release_lookup_fails(tmp_path: Path) -> None:
    """A failed lookup is not "no sheet yet": the job must not go on and replace it."""
    data = _data(tmp_path)
    proc = _run_step(tmp_path, _FETCH, data, {"FAKE_VIEW_FAILS": "1"})
    assert proc.returncode != 0
    assert "HTTP 502" in proc.stderr
    assert not (data / "previous-sheet.md").exists()


def test_fetch_step_downloads_the_sheet_of_the_release(tmp_path: Path) -> None:
    data = _data(tmp_path)
    assets = "meho-sbom-v1.0.0.spdx.json meho-security-sheet-v1.0.0.md"
    proc = _run_step(tmp_path, _FETCH, data, {"FAKE_ASSETS": assets})
    assert proc.returncode == 0, proc.stderr
    assert (data / "previous-sheet.md").read_text(encoding="utf-8") == "the sheet of the release\n"
    assert "keeps its test-install results" in proc.stdout


@pytest.mark.parametrize("assets", ["", "meho-sbom-v1.0.0.spdx.json meho-security-sheet-v1.0.1.md"])
def test_fetch_step_leaves_no_file_when_the_release_has_no_sheet(
    tmp_path: Path, assets: str
) -> None:
    data = _data(tmp_path)
    proc = _run_step(tmp_path, _FETCH, data, {"FAKE_ASSETS": assets})
    assert proc.returncode == 0, proc.stderr
    assert not (data / "previous-sheet.md").exists()
    assert "no sheet yet" in proc.stdout


def _tool_checkout(tmp_path: Path) -> None:
    """The write step runs the script from the ``tool/`` checkout."""
    (tmp_path / "tool").symlink_to(_repo_root(), target_is_directory=True)


def test_write_step_keeps_the_lab_results_of_the_previous_sheet(tmp_path: Path) -> None:
    data = _data(tmp_path)
    proc, first = _run(data, "--lab", str(_lab(tmp_path)))
    assert proc.returncode == 0, proc.stderr
    assert first is not None
    (data / "previous-sheet.md").write_text(first, encoding="utf-8")
    _tool_checkout(tmp_path)
    step = _run_step(tmp_path, _WRITE, data, {})
    assert step.returncode == 0, step.stderr
    sheet = tmp_path / "runner-temp" / "assets" / "meho-security-sheet-v1.0.0.md"
    assert sheet.read_text(encoding="utf-8") == first
    assert (tmp_path / "runner-temp" / "assets" / "meho-vulnerability-scan-v1.0.0.json").exists()


def test_write_step_without_a_previous_sheet_says_not_measured(tmp_path: Path) -> None:
    data = _data(tmp_path)
    _tool_checkout(tmp_path)
    step = _run_step(tmp_path, _WRITE, data, {})
    assert step.returncode == 0, step.stderr
    sheet = tmp_path / "runner-temp" / "assets" / "meho-security-sheet-v1.0.0.md"
    assert sheet.read_text(encoding="utf-8").count("Not measured for this release yet.") == 3


# --- The image list for an install with no internet (scripts/release/image_list.py) ---

_IMAGE_LIST = _repo_root() / "scripts" / "release" / "image_list.py"
_CHART_IMAGES = _repo_root() / "deploy" / "charts" / "meho" / "images.txt"
_LIST_STEP = "Write the image list for an install with no internet"
_LIST_LINE = f"example.com/a/b@{_PG_DIGEST} a/b:1.0"


def _image_list(
    tmp_path: Path, chart_images: str, tag: str = "v1.0.0", digest: str = _IMAGE_DIGEST
) -> tuple[subprocess.CompletedProcess[str], Path]:
    source = tmp_path / "images.txt"
    source.write_text(chart_images, encoding="utf-8")
    out = tmp_path / "out.txt"
    args = ["--chart-images", str(source), "--tag", tag, "--digest", digest, "--out", str(out)]
    proc = subprocess.run(
        [sys.executable, str(_IMAGE_LIST), *args], capture_output=True, text=True, check=False
    )
    return proc, out


@pytest.mark.parametrize("end", ["\n", ""], ids=["newline", "no-newline"])
def test_image_list_is_the_chart_list_and_the_meho_image(tmp_path: Path, end: str) -> None:
    chart_images = _CHART_IMAGES.read_text(encoding="utf-8").rstrip("\n")
    proc, out = _image_list(tmp_path, chart_images + end, tag="v1.0.0-rc.1")
    assert proc.returncode == 0, proc.stderr
    text = out.read_text(encoding="utf-8")
    meho = f"{_MEHO_REF} evoila/meho:v1.0.0-rc.1"
    assert text.splitlines() == sorted([*chart_images.splitlines(), meho])
    # `while read` in the install guide skips a last line without a line end.
    assert text.endswith("\n")


@pytest.mark.parametrize(
    ("chart_images", "message"),
    [
        ("", "lists no image"),
        ("\n", "line 1 is not"),
        (f"{_LIST_LINE}\n\n", "line 2 is not"),
        ("example.com/a/b:1.0 a/b:1.0\n", "line 1 is not"),
        ("example.com/a/b@sha256:abc a/b:1.0\n", "line 1 is not"),
        (f"example.com/a/b@{_PG_DIGEST}\n", "line 1 is not"),
        (f"example.com/a/b@{_PG_DIGEST} a/b\n", "line 1 is not"),
        (f"{_LIST_LINE} extra\n", "line 1 is not"),
        (f"--flag@{_PG_DIGEST} a/b:1.0\n", "line 1 is not"),
        # Two images for one place: the second copy would replace the first.
        (f"{_LIST_LINE}\nexample.com/a/b@{_CHART_DIGEST} a/b:1.0\n", "same place"),
        # The chart already lists a MEHO image under the tag of the release.
        (f"ghcr.io/evoila/meho@{_PG_DIGEST} evoila/meho:v1.0.0\n", "same place"),
    ],
)
def test_image_list_stops_on_a_bad_chart_list(
    tmp_path: Path, chart_images: str, message: str
) -> None:
    proc, out = _image_list(tmp_path, chart_images)
    assert proc.returncode == 2
    assert message in proc.stderr
    assert not out.exists()


@pytest.mark.parametrize(
    ("tag", "digest", "message"),
    [
        ("", _IMAGE_DIGEST, "the tag"),
        ("main", _IMAGE_DIGEST, "the tag"),
        ("v1.0.0\n", _IMAGE_DIGEST, "the tag"),
        ("v1.0.0", "", "sha256 digest"),
        ("v1.0.0", "sha256:short", "sha256 digest"),
        ("v1.0.0", f"{_IMAGE_DIGEST}\n", "sha256 digest"),
    ],
)
def test_image_list_stops_on_a_bad_tag_or_digest(
    tmp_path: Path, tag: str, digest: str, message: str
) -> None:
    proc, out = _image_list(tmp_path, f"{_LIST_LINE}\n", tag=tag, digest=digest)
    assert proc.returncode == 2
    assert message in proc.stderr
    assert not out.exists()


def test_image_list_stops_without_the_chart_list(tmp_path: Path) -> None:
    out = tmp_path / "out.txt"
    args = ["--chart-images", str(tmp_path / "none.txt"), "--tag", "v1.0.0"]
    proc = subprocess.run(
        [sys.executable, str(_IMAGE_LIST), *args, "--digest", _IMAGE_DIGEST, "--out", str(out)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 2
    assert "none.txt" in proc.stderr
    assert not out.exists()


def _chart_archive(tmp_path: Path, member: str) -> None:
    folder = tmp_path / "runner-temp" / "images" / "chart"
    folder.mkdir(parents=True)
    with tarfile.open(folder / "meho-chart-1.0.0.tgz", "w:gz") as archive:
        archive.add(_CHART_IMAGES, arcname=member)


def test_list_step_writes_the_file_the_upload_step_attaches(tmp_path: Path) -> None:
    _tool_checkout(tmp_path)
    _chart_archive(tmp_path, "meho-chart/images.txt")
    step = _run_step(tmp_path, _LIST_STEP, tmp_path, {"IMAGE_DIGEST": _IMAGE_DIGEST})
    assert step.returncode == 0, step.stderr
    out = tmp_path / "runner-temp" / "assets" / "meho-images-v1.0.0.txt"
    assert f"{_MEHO_REF} evoila/meho:v1.0.0\n" in out.read_text(encoding="utf-8")
    upload = _step_script(
        "Attach the sheet, the SBOM, the scan report and the image list to the release"
    )
    assert '"${RUNNER_TEMP}/assets/meho-images-${TAG}.txt"' in upload


def test_list_step_stops_when_the_chart_has_no_list(tmp_path: Path) -> None:
    _tool_checkout(tmp_path)
    _chart_archive(tmp_path, "meho-chart/other.txt")
    step = _run_step(tmp_path, _LIST_STEP, tmp_path, {"IMAGE_DIGEST": _IMAGE_DIGEST})
    assert step.returncode != 0
    assert not list((tmp_path / "runner-temp" / "assets").iterdir())
