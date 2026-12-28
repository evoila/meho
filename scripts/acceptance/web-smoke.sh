#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group
#
# Sign in to a running MEHO console in a real browser and open every page of
# its menu. Installs the browser when it is missing, then starts web_smoke.py.
# Needs uv. See docs/acceptance/web-smoke.md.
#
# Usage: scripts/acceptance/web-smoke.sh --url https://meho.example.test \
#          --username web-smoke --password-file <file> [--tenant <id>] [--ca-file <pem>]
#
# Exit code: 0 all pages passed, 1 something failed, 2 a wrong setting.
set -euo pipefail

root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
run=(uv run --project "${root}/backend" --locked --only-group browser)
# Without this setting the install deletes browser versions that other
# projects on this computer still use.
PLAYWRIGHT_SKIP_BROWSER_GC=1 "${run[@]}" playwright install --only-shell chromium >&2
exec "${run[@]}" python "${root}/scripts/acceptance/web_smoke.py" "$@"
