# Security baseline of the console

<!-- Made by backend/tests/browser/security_baseline.py. Do not edit by hand. -->

One person signs in to the console in a real browser. Each line below is one
check of what the browser got. The check only measures; it changes nothing.

Run it with `./scripts/browser-tests.sh -k security_baseline`. It fails when a
line changes. `MEHO_UPDATE_SECURITY_BASELINE=1` in front of the command writes
the new list to this file.

| Result | Check | What the browser got |
|---|---|---|
| PASS | Cookie `__Host-meho_session` | Secure: yes, HttpOnly: yes, SameSite: Strict, path: `/` |
| PASS | Cookie `meho_csrf` | Secure: yes, HttpOnly: no (a script of the page must read it), SameSite: Strict, path: `/ui` |
| PASS | Cookie `meho_ob_<sign-in id>` | Secure: yes, HttpOnly: yes, SameSite: Lax, path: `/ui/auth` |
| PASS | A form without a CSRF token is refused | HTTP 403, reason `missing_token` |
| PASS | A form with a wrong CSRF token is refused | HTTP 403, reason `value_mismatch` |
| PASS | A form with the right CSRF token gets past this check | HTTP 409, reason not sent |
| PASS | Framing, a page | `frame-ancestors`: `'none'`, `X-Frame-Options`: `DENY` |
| FAIL | Content-type guessing, a page | `X-Content-Type-Options`: not sent |
| FAIL | Referrer policy, a page | `Referrer-Policy`: not sent |
| PASS | Framing, the sign-in answer | `frame-ancestors`: `'none'`, `X-Frame-Options`: `DENY` |
| FAIL | Content-type guessing, the sign-in answer | `X-Content-Type-Options`: not sent |
| FAIL | Referrer policy, the sign-in answer | `Referrer-Policy`: not sent |
| PASS | Framing, a script file | `frame-ancestors`: `'none'`, `X-Frame-Options`: `DENY` |
| FAIL | Content-type guessing, a script file | `X-Content-Type-Options`: not sent |
| FAIL | Referrer policy, a script file | `Referrer-Policy`: not sent |
