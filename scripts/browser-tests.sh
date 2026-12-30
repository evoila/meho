#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group
#
# Run the browser tests of the console (backend/tests/browser/).
# Installs what they need, builds the console's CSS, then starts pytest.
#
# Usage: ./scripts/browser-tests.sh [--shard 1/2|2/2] [pytest options]
#
# --shard: run only one of the two halves, as the topology-browser workflow
# does. Without it, all browser tests run.
#
# TAILWIND_BIN: a Tailwind CLI to use instead of the pinned Linux x86-64
# download, for example on a Mac.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
static="${root}/backend/src/meho_backplane/ui/static"

# Every browser test file is in exactly one shard. estate_browser.py takes
# about 60% of the time, so put a new file in shard_2.
# backend/tests/test_ci_browser_test_shards.py checks both lists.
shard_1=(
  tests/browser/estate_browser.py
)
shard_2=(
  tests/browser/topology_browser.py
  tests/browser/topology_drawer_browser.py
  tests/browser/estate_tray_browser.py
  tests/browser/security_baseline.py
  tests/browser/approvals_browser.py
  tests/browser/console_roles_browser.py
  tests/browser/web_smoke_browser.py
  tests/browser/pickers_browser.py
  tests/browser/target_wizard_browser.py
  tests/browser/automation_hub_browser.py
  tests/browser/ui_kit_browser.py
  tests/browser/palette_browser.py
  tests/browser/visual_hygiene_browser.py
  tests/browser/access_hub_browser.py
  tests/browser/activity_hub_browser.py
  tests/browser/knowledge_settings_browser.py
)
tests=("${shard_1[@]}" "${shard_2[@]}")

if [ "${1:-}" = "--shard" ]; then
  case "${2:-}" in
    1/2) tests=("${shard_1[@]}") ;;
    2/2) tests=("${shard_2[@]}") ;;
    *)
      echo "browser-tests: --shard must be 1/2 or 2/2, not '${2:-}'" >&2
      exit 2
      ;;
  esac
  shift 2
fi

if [ -z "${TAILWIND_BIN:-}" ]; then
  "${root}/scripts/ci/stage_tailwind.sh" amd64
  # The staged file is not executable.
  tool_dir="$(mktemp -d)"
  trap 'rm -rf -- "${tool_dir}"' EXIT
  TAILWIND_BIN="${tool_dir}/tailwindcss"
  install -m 0755 "${root}/backend/.tool-preseed/tailwindcss-linux-x64" "${TAILWIND_BIN}"
fi
mkdir -p "${static}/dist"
"${TAILWIND_BIN}" -i "${static}/src/styles.css" -o "${static}/dist/tailwind.css" --minify

cd "${root}/backend"
run=(uv run --locked --group browser)
# Without this setting the install deletes browser versions that other
# projects on this computer still use.
PLAYWRIGHT_SKIP_BROWSER_GC=1 "${run[@]}" playwright install --only-shell chromium
if [ "$#" -eq 0 ]; then
  # Run the main-thread 50 ms longtask freeze check alone after the parallel
  # batch so 4 concurrent Chromium workers on a 2-vCPU CI runner cannot starve
  # it into false-positive scheduling stalls.
  "${run[@]}" pytest "${tests[@]}" -k "not test_opening_a_card_does_not_freeze_the_page" -n 4 --timeout=180
  case " ${tests[*]} " in
    *" tests/browser/estate_browser.py "*)
      "${run[@]}" pytest tests/browser/estate_browser.py -k "test_opening_a_card_does_not_freeze_the_page" --timeout=180
      ;;
  esac
else
  "${run[@]}" pytest "${tests[@]}" -n 4 --timeout=180 "$@"
fi
