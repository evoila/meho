#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""Unit tests for ``scripts/acceptance/install-verify.sh`` migration check (#8188)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _REPO_ROOT / "scripts" / "acceptance" / "install-verify.sh"


def _write_exe(path: Path, body: str) -> None:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class InstallVerifyMigrationCheckTests(unittest.TestCase):
    def _run_verify(
        self,
        *,
        job_name: str = "",
        job_succeeded: str = "",
        pods_json: dict[str, object] | None = None,
        pods_fail: bool = False,
        helm_status: str = "deployed",
        include_helm: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir()
            pods_file = Path(tmp) / "pods.json"
            pods_file.write_text(json.dumps(pods_json or {"items": []}), encoding="utf-8")

            # Fake kubectl: answers deployment lookup, rollout status, job lookup, pod lookup.
            _write_exe(
                bin_dir / "kubectl",
                f"""#!/usr/bin/env bash
set -euo pipefail
case "$*" in
  *"get deployment"*)
    printf 'meho'
    ;;
  *"rollout status"*)
    exit 0
    ;;
  *"get job"*"-l "*)
    printf '%s' "{job_name}"
    ;;
  *"get job"*)
    printf '%s' "{job_succeeded}"
    ;;
  *"get pods"*)
    {("exit 1" if pods_fail else f'cat "{pods_file}"')}
    ;;
  *)
    exit 0
    ;;
esac
""",
            )

            if include_helm:
                _write_exe(
                    bin_dir / "helm",
                    f"""#!/usr/bin/env bash
printf '{{"info":{{"status":"{helm_status}"}}}}'
""",
                )

            # Fake curl: answers /healthz (200), /version (git_sha), /ready (200 ok),
            # /api/v1/health (401), /api/v1/targets (401), /mcp (401).
            _write_exe(
                bin_dir / "curl",
                """#!/usr/bin/env bash
set -euo pipefail
url=""
write_code=0
for arg in "$@"; do
  case "$arg" in
    http://*|https://*) url="$arg" ;;
    *"%{http_code}"*) write_code=1 ;;
  esac
done
if [[ "$write_code" == "1" ]]; then
  case "$url" in
    */healthz|*/ready) printf '200' ;;
    */api/v1/health|*/api/v1/targets|*/mcp) printf '401' ;;
    *) printf '200' ;;
  esac
else
  case "$url" in
    */version) printf '{"git_sha":"abcdef123456","version":"0.53.0"}' ;;
    */ready) printf '{"status":"ok","checks":[{"name":"db","ok":true}]}' ;;
    *) printf '{}' ;;
  esac
fi
""",
            )

            # Restrict PATH to bin_dir + standard dirs (omitting helm if include_helm is False).
            base_dirs = [str(bin_dir)]
            for d in os.environ.get("PATH", "").split(":"):
                if not d:
                    continue
                if not include_helm and (Path(d) / "helm").exists():
                    continue
                base_dirs.append(d)
            env = dict(os.environ)
            env["PATH"] = ":".join(base_dirs)
            env.pop("MEHO_ACCESS_TOKEN", None)
            env.pop("INSTALL_START_TS", None)

            return subprocess.run(
                [
                    "bash",
                    str(_SCRIPT),
                    "--host",
                    "meho.example.test",
                    "--namespace",
                    "meho",
                    "--release",
                    "meho",
                    "--expected-git-sha",
                    "abcdef123456",
                    # test_console_smoke_checks.py covers the console checks.
                    "--skip-console-checks",
                ],
                capture_output=True,
                text=True,
                env=env,
                check=False,
            )

    def test_builtin_postgres_migrate_init_container_exit_zero_reports_init_container(
        self,
    ) -> None:
        pods = {
            "items": [
                {
                    "metadata": {"name": "meho-abc123"},
                    "spec": {"initContainers": [{"name": "migrate"}]},
                    "status": {
                        "initContainerStatuses": [
                            {"name": "migrate", "state": {"terminated": {"exitCode": 0}}}
                        ]
                    },
                }
            ]
        }
        res = self._run_verify(pods_json=pods, include_helm=False)
        self.assertEqual(res.returncode, 0, res.stdout + "\n" + res.stderr)
        self.assertIn(
            "migration ran in the init container 'migrate' of the MEHO pod (exit 0)",
            res.stdout,
        )
        self.assertNotIn("GC'd by hook-succeeded", res.stdout)

    def test_builtin_postgres_migrate_init_container_nonzero_fails_closed(self) -> None:
        pods = {
            "items": [
                {
                    "metadata": {"name": "meho-abc123"},
                    "spec": {"initContainers": [{"name": "migrate"}]},
                    "status": {
                        "initContainerStatuses": [
                            {"name": "migrate", "state": {"terminated": {"exitCode": 1}}}
                        ]
                    },
                }
            ]
        }
        res = self._run_verify(pods_json=pods, helm_status="deployed")
        combined = res.stdout + "\n" + res.stderr
        self.assertNotEqual(res.returncode, 0, combined)
        self.assertIn("[FAIL] migration init container 'migrate' did not exit 0", combined)
        self.assertNotIn("GC'd by hook-succeeded", combined)

    def test_builtin_postgres_migrate_init_container_running_fails_closed(self) -> None:
        pods = {
            "items": [
                {
                    "metadata": {"name": "meho-abc123"},
                    "spec": {"initContainers": [{"name": "migrate"}]},
                    "status": {
                        "initContainerStatuses": [
                            {"name": "migrate", "state": {"running": {}}}
                        ]
                    },
                }
            ]
        }
        res = self._run_verify(pods_json=pods, helm_status="deployed")
        combined = res.stdout + "\n" + res.stderr
        self.assertNotEqual(res.returncode, 0, combined)
        self.assertIn("exitCode='not-terminated'", combined)

    def test_external_postgres_gc_job_falls_back_to_helm_status(self) -> None:
        pods = {
            "items": [
                {
                    "metadata": {"name": "meho-abc123"},
                    "spec": {},
                    "status": {},
                }
            ]
        }
        res = self._run_verify(pods_json=pods, helm_status="deployed")
        self.assertEqual(res.returncode, 0, res.stdout + "\n" + res.stderr)
        self.assertIn(
            "migration Job succeeded (GC'd by hook-succeeded; helm release status=deployed)",
            res.stdout,
        )

    def test_migration_job_present_reports_job_succeeded(self) -> None:
        res = self._run_verify(job_name="meho-migrate", job_succeeded="1")
        self.assertEqual(res.returncode, 0, res.stdout + "\n" + res.stderr)
        self.assertIn("migration Job meho-migrate succeeded", res.stdout)

    def test_kubectl_get_pods_error_fails_closed_even_when_helm_deployed(self) -> None:
        res = self._run_verify(pods_fail=True, helm_status="deployed")
        combined = res.stdout + "\n" + res.stderr
        self.assertNotEqual(res.returncode, 0, combined)
        self.assertIn("[FAIL] cannot list MEHO pods to confirm migration", combined)
        self.assertNotIn("GC'd by hook-succeeded", combined)

    def test_multi_pod_reports_the_failing_pod_not_the_healthy_first_pod(self) -> None:
        pods = {
            "items": [
                {
                    "metadata": {"name": "meho-healthy-1"},
                    "spec": {"initContainers": [{"name": "migrate"}]},
                    "status": {
                        "initContainerStatuses": [
                            {"name": "migrate", "state": {"terminated": {"exitCode": 0}}}
                        ]
                    },
                },
                {
                    "metadata": {"name": "meho-failed-2"},
                    "spec": {"initContainers": [{"name": "migrate"}]},
                    "status": {
                        "initContainerStatuses": [
                            {"name": "migrate", "state": {"terminated": {"exitCode": 2}}}
                        ]
                    },
                },
            ]
        }
        res = self._run_verify(pods_json=pods, helm_status="deployed")
        combined = res.stdout + "\n" + res.stderr
        self.assertNotEqual(res.returncode, 0, combined)
        self.assertIn("pod=meho-failed-2 exitCode='2'", combined)


if __name__ == "__main__":
    unittest.main()
