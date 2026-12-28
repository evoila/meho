<!--
SPDX-License-Identifier: Apache-2.0
Copyright (c) 2026 evoila Group
-->

# Web console smoke of a deployed MEHO

`scripts/acceptance/web-smoke.sh` signs in to a running console in a real
browser (headless Chromium) and opens every page: the links of the side
menu and the tabs of each page. Run it
after each deploy to a test or staging install. [`smoke.md`](./smoke.md) checks
the API; this checks what a person sees.

It only reads. It opens pages and sends no form except the sign-in.

## What passes

| Check | Passes when |
| --- | --- |
| `sign-in` | The console sends the browser to the login server, its form takes the user name and the password, and the browser comes back to the console signed in. The login server must be on HTTPS. |
| each page | It answers 200. No request of the page fails or gets status 400 or higher: script, style, picture, or a part that loads later. No script fails and nothing is in the browser's error log. The page finishes loading, has a heading, and is a page of the tenant of this run. |
| `menu` | The menu and the tabs offer at least the dashboard, Approvals, Audit, Targets and Operations. |

The pages come from the menu and the tabs themselves, so a new page is checked from its first
day. Everything that is not a clear pass is `[FAIL]`, also an answer that never
comes: a page has 30 seconds to open and 20 more to load its parts. A failed
page does not stop the run, so one run shows every fault.

Exit code: 0 when all passed, 1 when something failed, 2 for a wrong setting.

## How to run it

```bash
scripts/acceptance/web-smoke.sh \
  --url https://meho.example.test \
  --username web-smoke \
  --password-file /path/to/password \
  --tenant 11111111-1111-1111-1111-111111111111 \
  --ca-file ca.pem
```

It needs `uv` and a checkout of this repository. The first run downloads the
browser. On a new computer, `playwright install-deps chromium` may be needed
once for the system libraries.

| Setting | What it is |
| --- | --- |
| `--url` | Address of the console, without a path. |
| `--username` | A login of its own for this check, in a test tenant. |
| `--password-file` | File that holds only the password. Keep it readable for one user (mode 0600). |
| `--tenant` | Optional. Id of the tenant the login must be in. Without it, all pages must be for the same tenant as the first page. |
| `--ca-file` | Optional, Linux only. PEM file of your internal CA. The browser trusts it for this run, next to the public CAs, and still checks the certificate. Needs `certutil` (package `libnss3-tools`). |

**The login.** It must be an Admin of the tenant: the console shows Policy and
Settings file to everyone, but only an Admin may open them, and a refused page
is a `[FAIL]`. It must sign in with a user name and a password only: no second
step, and no password change at the next sign-in. So use it on test and staging
installs only, never on production.

**In a nightly deploy.** Run it as the last step and use its exit code as the
result of that step. The output can go into a log: it never holds the password,
and an address in it has no query part. A page's own error text is shortened to
one line.

## How the check itself is tested

`backend/tests/browser/web_smoke_browser.py` runs it against the production app
on every menu page, and against a stand-in console on which one thing is broken
at a time: a status 500, a missing script, a script error, a page of a second
tenant, an answer that never comes, a wrong password. See "Browser tests" in
[`ui.md`](../codebase/ui.md#browser-tests).
