#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group
"""Tests of meho-host company-login (#8512) on a fake machine with a fake
cluster. on runs the core module, which changes Keycloak, and then writes the
client secret to a Kubernetes Secret and the Helm values to a file that an
update gives to Helm. redirect changes one line of that file, off removes
both, and status only reads. The module itself, with a fake Keycloak, is
tested in backend/tests/test_core_company_login_host.py; the lock of
install.sh in test_meho_host_lock.py; the update in test_update.py."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import unittest
from typing import Any

from cluster_harness import ClusterTestCase
from host_harness import MEHO_HOST

VALUES = "/etc/meho/values-company-login.json"
SECRET_NAME = "meho-company-login"
SECRET = "Made-up~Client.Secret_4d1e8"
DISCOVERY = "https://login.test/tenant/v2.0/.well-known/openid-configuration"
ADDRESS = "https://meho.example.com/auth/realms/meho/broker/company/endpoint"
READERS = "0f0e0d0c-0000-4000-8000-000000000001=MEHO-Readers"
OPTIONS = ("--discovery-url", DISCOVERY, "--client-id", "app-id", "--group", READERS)
CORE_OPTIONS = [
    f"--discovery-url={DISCOVERY}",
    "--client-id=app-id",
    f"--group={READERS}",
]
# For the audit row: the Linux user behind sudo, and this machine.
WHO = ["--by=root", "--host=meho.example.com"]
ON_OUTPUT = (
    "[ok]   module: on\n"
    f"[ok]   wrote the company login to {VALUES}, so an update keeps it\n"
    f"[ok]   the redirect address for your login system is {ADDRESS}\n"
)


class CompanyLoginTestCase(ClusterTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.secret_file = self.host.fake / "client-secret"
        self.secret_file.write_text(SECRET + "\n")

    def on(self, *more: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
        if stdin is not None:
            return self.host.run("company-login", "on", *OPTIONS, *more, stdin=stdin)
        file = ("--client-secret-file", str(self.secret_file))
        return self.host.run("company-login", "on", *OPTIONS, *file, *more)

    def turned_on(self) -> None:
        result = self.on()
        self.assertEqual(0, result.returncode, self.output(result))

    def module_calls(self) -> list[dict[str, Any]]:
        calls: list[dict[str, Any]] = self.host.state()["company_login"]["calls"]
        return calls

    def module_fails(self, **exit_codes: int) -> None:
        state = self.host.state()
        state["company_login"]["fails"] = exit_codes
        self.host.save(state)

    def kept(self) -> dict[str, Any]:
        """What an update would use: the values file and the Secret."""
        file = self.host.host_path(VALUES)
        return {
            "values": file.read_text() if file.exists() else None,
            "secret": self.host.secret(SECRET_NAME),
            "names": sorted(os.listdir(self.host.host_path("/etc/meho"))),
        }

    def company(self) -> dict[str, Any]:
        values = json.loads(self.host.host_path(VALUES).read_text())
        company: dict[str, Any] = values["coreKeycloak"]["companyLogin"]
        return company


class CompanyLoginTests(CompanyLoginTestCase):
    def test_on_changes_keycloak_and_keeps_the_setting(self) -> None:
        result = self.on()

        self.assertEqual(0, result.returncode, self.output(result))
        self.assertEqual("", result.stderr)
        self.assertTrue(result.stdout.startswith(ON_OUTPUT), result.stdout)
        self.assertIn("still log in with their password", result.stdout)
        options = [*CORE_OPTIONS, "--auto-redirect=off"]
        self.assertEqual(
            [
                {"args": ["values", *options], "stdin": ""},
                {"args": ["on", *WHO, *options], "stdin": SECRET},
            ],
            self.module_calls(),
        )
        self.assertEqual(
            {"type": "Opaque", "labels": {}, "data": {"client_secret": SECRET}},
            self.host.secret(SECRET_NAME),
        )
        company = self.company()
        self.assertEqual(
            {"secretName": SECRET_NAME, "secretKey": "client_secret"}, company["clientSecret"]
        )
        self.assertFalse(company["autoRedirect"])
        self.assertEqual(0o600, stat.S_IMODE(self.host.host_path(VALUES).stat().st_mode))
        self.assertEqual(0, self.host.deployment_restarts())

    def test_the_secret_is_in_no_output_no_command_line_and_no_file(self) -> None:
        for result in (self.on(), self.on(), self.host.run("company-login", "status")):
            self.assertNotIn(SECRET, self.output(result))
        self.assertNotIn(SECRET, self.host.calls())
        for folder, _, files in os.walk(self.host.root):
            for name in files:
                with open(os.path.join(folder, name), "rb") as file:
                    self.assertNotIn(SECRET.encode(), file.read(), name)

    def test_the_core_gets_the_linux_user_behind_sudo(self) -> None:
        env = self.host.environment()
        env["SUDO_USER"] = "alice"
        for args in (("on", *OPTIONS), ("redirect", "on"), ("off",), ("status",)):
            with self.subTest(args=args[0]):
                result = subprocess.run(
                    [str(MEHO_HOST), "company-login", *args],
                    capture_output=True,
                    text=True,
                    env=env,
                    input=SECRET + "\n",
                    check=False,
                    timeout=60,
                )

                self.assertEqual(0, result.returncode, self.output(result))
                sent = self.module_calls()[-1]["args"]
                wanted = [] if args[0] == "status" else ["--by=alice", "--host=meho.example.com"]
                self.assertEqual([args[0], *wanted], sent[: 1 + len(wanted)])

    def test_the_secret_from_standard_input(self) -> None:
        result = self.on(stdin=SECRET + "\r\n")

        self.assertEqual(0, result.returncode, self.output(result))
        self.assertEqual(SECRET, self.module_calls()[-1]["stdin"])

    def test_a_second_run_with_the_same_input_changes_nothing(self) -> None:
        self.turned_on()
        before = self.kept()

        self.turned_on()

        self.assertEqual(before, self.kept())

    def test_a_new_secret_replaces_the_old_one_and_keeps_the_redirect(self) -> None:
        self.turned_on()
        self.assertEqual(0, self.host.run("company-login", "redirect", "on").returncode)
        self.secret_file.write_text("another-made-up-secret")

        result = self.on()

        self.assertEqual(0, result.returncode, self.output(result))
        self.assertIn("company-login redirect off", result.stdout)
        self.assertEqual("--auto-redirect=on", self.module_calls()[-1]["args"][-1])
        self.assertTrue(self.company()["autoRedirect"])
        secret = self.host.secret(SECRET_NAME) or {}
        self.assertEqual({"client_secret": "another-made-up-secret"}, secret["data"])

    def test_group_names_reach_the_core_as_they_are(self) -> None:
        names = ("Ops $HOME `id` \"x\" 'y'=MEHO-Operators", "a=b=MEHO-Admins", "Größe=MEHO-Readers")
        result = self.on("--group", names[0], "--group", names[1], "--group", names[2])

        self.assertEqual(0, result.returncode, self.output(result))
        args = self.module_calls()[-1]["args"]
        self.assertEqual([f"--group={name}" for name in (READERS, *names)], args[5:9])
        self.assertEqual(4, len(self.company()["groupMap"]))

    def test_redirect_changes_only_its_own_line(self) -> None:
        # A company group with the name of the setting must not count.
        self.assertEqual(0, self.on("--group", "autoRedirect=true").returncode)
        before = self.company()

        for value, wanted in (("on", True), ("on", True), ("off", False)):
            with self.subTest(value=value):
                result = self.host.run("company-login", "redirect", value)

                self.assertEqual(0, result.returncode, self.output(result))
                self.assertEqual({**before, "autoRedirect": wanted}, self.company())
                self.assertEqual(
                    {"args": ["redirect", *WHO, value], "stdin": ""}, self.module_calls()[-1]
                )

    def test_off_removes_the_file_and_the_secret(self) -> None:
        before = self.kept()
        self.turned_on()

        for run in ("first", "second"):
            with self.subTest(run=run):
                result = self.host.run("company-login", "off")

                self.assertEqual(0, result.returncode, self.output(result))
                self.assertIn("[ok]   module: off\n", result.stdout)
                self.assertEqual(before, self.kept())

    def test_status_shows_the_address_also_before_the_login_is_on(self) -> None:
        first = self.host.run("company-login", "status")
        self.turned_on()
        second = self.host.run("company-login", "status")

        for result, update in ((first, "does not change"), (second, "sets up the login of")):
            self.assertEqual(0, result.returncode, self.output(result))
            self.assertIn(f"Redirect address:   {ADDRESS}\n", result.stdout)
            self.assertIn("[ok]   module: status\n", result.stdout)
            self.assertIn(f"Next update:        {update}", result.stdout)

    def test_the_help_names_the_command(self) -> None:
        result = self.host.run("--help")

        for line in ("company-login on --discovery-url <address>", "company-login off", "status"):
            self.assertIn(line, result.stdout)


class CompanyLoginFailureTests(CompanyLoginTestCase):
    def assert_stopped_unchanged(
        self, result: subprocess.CompletedProcess[str], before: dict[str, Any], text: str
    ) -> None:
        self.assertEqual(1, result.returncode, self.output(result))
        self.assertIn(text, result.stderr)
        self.assertEqual(1, result.stderr.count("[FAIL]"), result.stderr)
        self.assertNotIn(SECRET, self.output(result))
        self.assertEqual(before, self.kept())

    def test_input_that_the_core_refuses_leaves_the_install_as_it_was(self) -> None:
        for action in ("values", "on"):
            for state in ("off", "on"):
                with self.subTest(action=action, state=state):
                    self.module_fails()
                    if state == "on":
                        self.turned_on()
                    before = self.kept()
                    self.module_fails(**{action: 3})

                    result = self.on("--group", "more=MEHO-Nobody")

                    self.assert_stopped_unchanged(
                        result, before, f"[FAIL] the module stopped at {action}."
                    )

    def test_a_core_that_cannot_be_reached(self) -> None:
        self.turned_on()
        before = self.kept()
        for action, args, text in (
            ("values", ("on", *OPTIONS), "Nothing was changed."),
            ("on", ("on", *OPTIONS), "A part of the change may be made."),
            ("redirect", ("redirect", "on"), "A part of the change may be made."),
            ("off", ("off",), "A part of the change may be made."),
            ("status", ("status",), "Nothing was changed."),
        ):
            with self.subTest(action=action):
                self.module_fails(**{action: 1})

                result = self.host.run("company-login", *args, stdin=SECRET + "\n")

                self.assert_stopped_unchanged(
                    result,
                    before,
                    f"the step '{action}' did not run to its end in the MEHO core (exit code 1). "
                    f"{text}",
                )

    def test_a_secret_that_kubernetes_does_not_keep(self) -> None:
        for calls in (("get secret",), ("create",)):
            with self.subTest(calls=calls):
                before = self.kept()
                self.host.fail(*calls)

                result = self.on()

                self.assert_stopped_unchanged(
                    result, before, "its client secret could not be kept for the next update."
                )

    def test_a_secret_that_is_not_deleted_stops_and_the_next_update_works(self) -> None:
        self.turned_on()
        self.host.fail("delete")

        result = self.host.run("company-login", "off")

        self.assertEqual(1, result.returncode, self.output(result))
        self.assertIn(
            "[FAIL] the company login is off, but the Secret meho-company-login", result.stderr
        )
        self.assertIn("sudo meho-host company-login off", result.stderr)
        self.assertNotIn("deleted the client secret", result.stdout)
        self.assertNotIn(SECRET, self.output(result))
        # Without the file the update does not read the Secret.
        self.assertIsNone(self.kept()["values"])

    def test_a_bad_client_secret_stops_before_the_core(self) -> None:
        before = self.kept()
        for stdin in ("", "\n", "two words\n", "tab\tinside\n"):
            with self.subTest(stdin=stdin):
                self.assert_stopped_unchanged(
                    self.on(stdin=stdin), before, "the client secret is empty or holds a space"
                )
        for text in ("", "one\ntwo\n"):
            with self.subTest(file=text):
                self.secret_file.write_text(text)
                self.assert_stopped_unchanged(
                    self.on(), before, "the client secret is empty or holds a space"
                )
        self.secret_file.unlink()
        self.assert_stopped_unchanged(self.on(), before, "the file of the client secret cannot")
        self.assertEqual([], self.module_calls())

    def test_a_values_file_in_another_form_is_not_changed(self) -> None:
        self.turned_on()
        text = self.host.host_path(VALUES).read_text()
        line = '      "autoRedirect": false\n'
        for changed in ("", "{}\n", text.replace(line, ""), text.replace(line, line * 2)):
            for args in (("redirect", "on"), ("on", *OPTIONS)):
                with self.subTest(changed=changed, args=args[0]):
                    self.host.host_file(VALUES, changed)
                    before = self.kept()
                    calls = len(self.module_calls())

                    result = self.host.run("company-login", *args, stdin=SECRET + "\n")

                    self.assert_stopped_unchanged(
                        result, before, "is not in the form meho-host writes"
                    )
                    self.assertEqual(calls, len(self.module_calls()))

    def test_redirect_needs_the_login(self) -> None:
        before = self.kept()

        result = self.host.run("company-login", "redirect", "on")

        self.assert_stopped_unchanged(result, before, "[FAIL] the company login is not on.")
        self.assertEqual([], self.module_calls())

    def test_a_record_without_a_host_name(self) -> None:
        self.host.host_file("/etc/meho/install.json", "{}\n")
        before = self.kept()
        for args in (("on", *OPTIONS), ("status",)):
            with self.subTest(args=args[0]):
                result = self.host.run("company-login", *args, stdin=SECRET + "\n")

                self.assert_stopped_unchanged(result, before, "names no host name")
        self.assertEqual([], self.module_calls())

    def test_not_root(self) -> None:
        self.host.answer("uid", "1000")
        before = self.kept()
        for args in (("on", *OPTIONS), ("redirect", "on"), ("off",), ("status",)):
            with self.subTest(args=args[0]):
                result = self.host.run("company-login", *args, stdin=SECRET + "\n")

                self.assert_stopped_unchanged(result, before, "meho-host does not run as root.")
        self.assertEqual([], self.module_calls())

    def test_wrong_usage_never_shows_a_value(self) -> None:
        for args, message in (
            ((), "company-login takes one of: on, redirect, off, status."),
            (("yes",), "company-login takes one of: on, redirect, off, status."),
            (("on",), "company-login on needs --discovery-url <address>"),
            (("on", *OPTIONS[:4]), "company-login on needs --discovery-url <address>"),
            (("on", *OPTIONS, "--group"), "--group needs a value."),
            (("on", *OPTIONS, "--group", ""), "--group needs a value."),
            (("on", *OPTIONS, SECRET), "a value has no option in front of it."),
            (("on", *OPTIONS, "--client-secret", SECRET), "on: --client-secret\n"),
            (("on", *OPTIONS, f"--client-secret={SECRET}"), "on: --client-secret\n"),
            (("on", *OPTIONS, "--auto-redirect", "on"), "on: --auto-redirect\n"),
            (("redirect",), "company-login redirect takes one value: on or off."),
            (("redirect", "yes"), "company-login redirect takes one value: on or off."),
            (("off", "now"), "company-login off takes no other value."),
            (("status", "--json"), "company-login status takes no other value."),
        ):
            with self.subTest(args=args):
                result = self.host.run("company-login", *args)

                self.assertEqual(2, result.returncode, self.output(result))
                self.assertIn(message, result.stderr)
                self.assertNotIn(SECRET, self.output(result))
        self.assertEqual([], self.module_calls())


if __name__ == "__main__":
    unittest.main()
