# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Regression tests ensuring install guide shell blocks are zsh- and bash-safe (#8308)."""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_OPENSHIFT_GUIDE = _REPO_ROOT / "docs-site" / "install" / "form-3-openshift.md"
_VKS_GUIDE = _REPO_ROOT / "docs-site" / "install" / "form-3-vks.md"
_DEPLOYING_DOC = _REPO_ROOT / "docs" / "deploying.md"

_FENCED_SHELL = re.compile(r"```(?:bash|sh|zsh)\n(.*?)```", re.DOTALL)
_ZSH_SPECIAL_READ = re.compile(
    r"(?:^|[;&|]\s*|while\s+|IFS=\S*\s+)read(?:\s+-[A-Za-z]+)*\s+"
    r"[^\n;#]*\b(?:path|status|HOST|argv|fpath|cdpath|manpath|pipestatus|USERNAME)\b"
)
_ZSH_HOST_ASSIGN = re.compile(r"^\s*(?:export\s+)?HOST=")


def _shell_blocks(path: Path) -> list[str]:
    return _FENCED_SHELL.findall(path.read_text(encoding="utf-8"))


def test_no_docs_shell_block_reads_into_zsh_special_vars() -> None:
    """No markdown doc under docs-site/ or docs/ reads into path, status, or HOST."""
    offenders: list[str] = []
    for root in (_REPO_ROOT / "docs-site", _REPO_ROOT / "docs"):
        for md in sorted(root.rglob("*.md")):
            for idx, block in enumerate(_shell_blocks(md), start=1):
                for line in block.splitlines():
                    stripped = line.lstrip()
                    if stripped.startswith("#"):
                        continue
                    if _ZSH_SPECIAL_READ.search(stripped):
                        offenders.append(
                            f"{md.relative_to(_REPO_ROOT)} block #{idx}: read special var"
                        )
                    if md.is_relative_to(
                        _REPO_ROOT / "docs-site" / "install"
                    ) and _ZSH_HOST_ASSIGN.search(stripped):
                        offenders.append(f"{md.relative_to(_REPO_ROOT)} block #{idx}: assigns HOST")
    assert offenders == []


def test_openshift_guide_uses_meho_host_has_skopeo_advice_and_rebuilds_extra() -> None:
    text = _OPENSHIFT_GUIDE.read_text(encoding="utf-8")
    assert "$HOST" not in text
    assert "export MEHO_HOST=" in text
    assert "command -v skopeo" in text
    assert "Every block works in zsh" in text
    assert "In a new terminal, run Step 0 again." in text

    vks_text = _VKS_GUIDE.read_text(encoding="utf-8")
    assert "Every block works in zsh" in vks_text

    # Step 4 builds EXTRA itself so running it in a new terminal never expands unset EXTRA in zsh.
    step4_idx = text.index("## Step 4: Install")
    step4_block = _FENCED_SHELL.search(text[step4_idx:])
    assert step4_block is not None
    assert "EXTRA=()" in step4_block.group(1)
    assert "for f in values-tls.yaml" in step4_block.group(1)


def test_image_loops_and_step4_extra_keep_path_intact_in_bash_and_zsh(tmp_path: Path) -> None:
    shells = [(name, path) for name in ("bash", "zsh") if (path := shutil.which(name)) is not None]
    assert any(name == "bash" for name, _ in shells), "bash must be installed"

    images_dir = tmp_path / "meho-chart"
    images_dir.mkdir()
    (images_dir / "images.txt").write_text(
        "busybox@sha256:1111 library/busybox:1.37\n"
        "valkey/valkey@sha256:2222 valkey/valkey:9.0-alpine\n",
        encoding="utf-8",
    )

    # Extract the actual Step 2.2 check loop and Step 4 EXTRA lines from form-3-openshift.md.
    loop_blocks = [b for b in _shell_blocks(_OPENSHIFT_GUIDE) if "while read -r src dst; do" in b]
    assert len(loop_blocks) == 2
    step22_lines = [
        line for line in loop_blocks[0].splitlines() if not line.strip().startswith("skopeo login")
    ]
    step22_loop = "\n".join(step22_lines)

    text = _OPENSHIFT_GUIDE.read_text(encoding="utf-8")
    step4_block = _FENCED_SHELL.search(text[text.index("## Step 4: Install") :])
    assert step4_block is not None
    extra_lines = "\n".join(
        line
        for line in step4_block.group(1).splitlines()
        if line.startswith(("EXTRA=", "for f in", "  [ -f", "done"))
    )

    for shell_name, shell_bin in shells:
        run_dir = tmp_path / shell_name
        run_dir.mkdir()
        run_images = run_dir / "meho-chart"
        run_images.mkdir()
        (run_images / "images.txt").write_text(
            (images_dir / "images.txt").read_text(encoding="utf-8"),
            encoding="utf-8",
        )
        # Run the extracted doc snippets verbatim against stub skopeo in each available shell.
        script = f"""
set -e
BEFORE_PATH="$PATH"
W="{run_dir}"
REG="registry.example.test/meho"
VER="0.45.0"
SEEN=""
skopeo() {{
  if [ "$1" = "inspect" ]; then
    SEEN="$SEEN|$3"
    return 0
  fi
  return 0
}}
{step22_loop}
AFTER_PATH="$PATH"
[ "$BEFORE_PATH" = "$AFTER_PATH" ] || {{ echo "PATH CLOBBERED: $AFTER_PATH" >&2; exit 1; }}
echo "SEEN=$SEEN"

# Verify Step 4 EXTRA construction both with no optional files and with two optional files:
cd "{run_dir}"
{extra_lines}
count_args() {{ echo "ARGC_EMPTY=$#"; }}
count_args -f values-openshift.yaml -f values.yaml "${{EXTRA[@]}}"
touch values-tls.yaml values-registry.yaml
{extra_lines}
count_args_two() {{ echo "ARGC_TWO=$#"; }}
count_args_two -f values-openshift.yaml -f values.yaml "${{EXTRA[@]}}"
"""
        cmd = [shell_bin, "-f", "-c", script] if shell_name == "zsh" else [shell_bin, "-c", script]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
        assert proc.returncode == 0, f"{shell_name} failed: {proc.stderr}\n{proc.stdout}"
        assert "OK      library/busybox:1.37" in proc.stdout
        assert "OK      valkey/valkey:9.0-alpine" in proc.stdout
        assert "docker://registry.example.test/meho/library/busybox@sha256:1111" in proc.stdout
        assert "ARGC_EMPTY=4" in proc.stdout
        assert "ARGC_TWO=8" in proc.stdout


def test_vks_and_deploying_image_loops_use_src_dst() -> None:
    assert "while read -r src dst; do" in _VKS_GUIDE.read_text(encoding="utf-8")
    assert "while read -r src dst; do" in _DEPLOYING_DOC.read_text(encoding="utf-8")
