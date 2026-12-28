#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group
#
# Shift-left visual layout, data-hygiene, and screenshot gate for the MEHO Web Console.
# Builds Tailwind CSS, launches the real console app in-process with realistic dense
# fixtures, checks dark and light themes at 1280x800 and 1440x900 for layout overflow,
# clipped controls, unbounded drawers, raw timestamps/Python literals, and console
# errors, and writes PNG screenshots to .ui-snapshots/ for visual review.
#
# Usage:
#   ./scripts/ui-visual-check.sh [--out <dir>] [--surface <k-expr>] [--no-snapshots] [pytest args...]

set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
static="${root}/backend/src/meho_backplane/ui/static"
default_out_dir="${root}/.ui-snapshots"
out_dir="${default_out_dir}"
custom_out=0
surface_expr=""
save_snapshots=1
extra_args=()

usage() {
  cat <<'EOF'
Usage: ./scripts/ui-visual-check.sh [options] [-- pytest-args...]

Options:
  --out <dir>         Empty directory for rendered PNG screenshots (default: .ui-snapshots)
  --surface <expr>    Pytest -k filter (e.g. self, core, approvals, topology)
  --no-snapshots      Run assertions without writing PNG files
  -h, --help          Show this help text
EOF
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --out)
      if [ "$#" -lt 2 ]; then
        echo "ui-visual-check: --out requires a directory" >&2
        exit 2
      fi
      out_dir="$2"
      custom_out=1
      shift 2
      ;;
    --surface)
      if [ "$#" -lt 2 ]; then
        echo "ui-visual-check: --surface requires a filter expression" >&2
        exit 2
      fi
      surface_expr="$2"
      shift 2
      ;;
    --no-snapshots)
      save_snapshots=0
      shift
      ;;
    -h | --help)
      usage
      exit 0
      ;;
    --)
      shift
      extra_args+=("$@")
      break
      ;;
    *)
      extra_args+=("$1")
      shift
      ;;
  esac
done

# Resolve --out to an absolute path before changing into backend/.
if [ "${save_snapshots}" -eq 1 ]; then
  mkdir -p -- "${out_dir}"
  out_dir="$(cd -- "${out_dir}" && pwd)"
  if [ "${custom_out}" -eq 1 ]; then
    existing_png="$(find "${out_dir}" -maxdepth 1 -type f -name '*.png' | head -n 1)"
    if [ -n "${existing_png}" ]; then
      echo "ui-visual-check: refusing to overwrite existing PNGs in custom --out directory: ${out_dir}" >&2
      exit 2
    fi
  else
    find "${out_dir}" -maxdepth 1 -type f -name '*.png' -delete
  fi
fi

tool_dir=""
tw_bin=""
cleanup() {
  if [ -n "${tool_dir}" ] && [ -d "${tool_dir}" ]; then
    rm -rf -- "${tool_dir}"
  fi
}
trap cleanup EXIT

verify_sha256() {
  local expected="$1"
  local file="$2"
  local actual=""
  if command -v sha256sum >/dev/null 2>&1; then
    actual="$(sha256sum "${file}" | awk '{print $1}')"
  elif command -v shasum >/dev/null 2>&1; then
    actual="$(shasum -a 256 "${file}" | awk '{print $1}')"
  else
    echo "ui-visual-check: neither sha256sum nor shasum is installed" >&2
    return 1
  fi
  [ "${actual}" = "${expected}" ]
}

resolve_tailwind() {
  if [ -n "${TAILWIND_BIN:-}" ]; then
    if [ ! -x "${TAILWIND_BIN}" ]; then
      echo "ui-visual-check: TAILWIND_BIN is not executable: ${TAILWIND_BIN}" >&2
      return 1
    fi
    tw_bin="${TAILWIND_BIN}"
    return 0
  fi

  local os arch
  os="$(uname -s)"
  arch="$(uname -m)"

  if [ "${os}" = "Linux" ]; then
    local stage_arch="amd64"
    local stage_name="linux-x64"
    if [ "${arch}" = "aarch64" ] || [ "${arch}" = "arm64" ]; then
      stage_arch="arm64"
      stage_name="linux-arm64"
    fi
    "${root}/scripts/ci/stage_tailwind.sh" "${stage_arch}" >&2
    tool_dir="$(mktemp -d)"
    install -m 0755 "${root}/backend/.tool-preseed/tailwindcss-${stage_name}" "${tool_dir}/tailwindcss"
    tw_bin="${tool_dir}/tailwindcss"
    return 0
  fi

  if [ "${os}" = "Darwin" ]; then
    # shellcheck source=/dev/null
    source "${root}/scripts/ci/tool-versions.env"
    local mac_name="macos-arm64"
    local mac_sha="${TAILWIND_SHA_DARWIN_ARM64}"
    if [ "${arch}" = "x86_64" ]; then
      mac_name="macos-x64"
      mac_sha="${TAILWIND_SHA_DARWIN_AMD64}"
    fi
    local cache_dir="${HOME}/.cache/meho-ci-tools/tailwindcss-${TAILWIND_VER}"
    local cached="${cache_dir}/tailwindcss-${mac_name}"
    mkdir -p "${cache_dir}"
    if [ -f "${cached}" ] && ! verify_sha256 "${mac_sha}" "${cached}"; then
      echo "ui-visual-check: cached ${cached##*/} failed sha256 check; re-downloading." >&2
      rm -f -- "${cached}"
    fi
    if [ ! -x "${cached}" ]; then
      echo "ui-visual-check: downloading standalone tailwindcss ${TAILWIND_VER} (${mac_name})..." >&2
      rm -f -- "${cached}.part"
      curl -fsSL --retry 3 --retry-delay 2 -o "${cached}.part" \
        "https://github.com/tailwindlabs/tailwindcss/releases/download/${TAILWIND_VER}/tailwindcss-${mac_name}"
      if ! verify_sha256 "${mac_sha}" "${cached}.part"; then
        rm -f -- "${cached}.part"
        echo "ui-visual-check: downloaded ${mac_name} failed sha256 verification" >&2
        return 1
      fi
      chmod +x "${cached}.part"
      mv -- "${cached}.part" "${cached}"
    fi
    tw_bin="${cached}"
    return 0
  fi

  echo "ui-visual-check: unsupported OS '${os}'; set TAILWIND_BIN to a standalone Tailwind CLI binary." >&2
  return 1
}

resolve_tailwind
mkdir -p "${static}/dist"
"${tw_bin}" -i "${static}/src/styles.css" -o "${static}/dist/tailwind.css" --minify

cd "${root}/backend"
run=(uv run --locked --group browser)
PLAYWRIGHT_SKIP_BROWSER_GC=1 "${run[@]}" playwright install --only-shell chromium

pytest_args=(tests/browser/visual_hygiene_browser.py -v --timeout=180)
if [ -n "${surface_expr}" ]; then
  pytest_args+=(-k "${surface_expr}")
fi
if [ "${#extra_args[@]}" -gt 0 ]; then
  pytest_args+=("${extra_args[@]}")
fi

if [ "${save_snapshots}" -eq 1 ]; then
  MEHO_UI_SNAPSHOT_DIR="${out_dir}" "${run[@]}" pytest "${pytest_args[@]}"
  png_count="$(find "${out_dir}" -maxdepth 1 -type f -name '*.png' | wc -l | tr -d ' ')"
  if [ "${png_count}" -eq 0 ] && [ "${surface_expr}" != "self" ]; then
    echo "ui-visual-check: FAIL — expected rendered PNG screenshots under ${out_dir}, found 0" >&2
    exit 1
  fi
  echo "ui-visual-check: PASS — saved ${png_count} PNG screenshot(s) under ${out_dir}"
else
  MEHO_UI_SNAPSHOT_DIR="" "${run[@]}" pytest "${pytest_args[@]}"
  echo "ui-visual-check: PASS (snapshots disabled)"
fi
