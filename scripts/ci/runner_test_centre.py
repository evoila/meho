# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A small stand-in for a central MEHO, for the CI test of the runner packages.

It has the four calls a runner makes: enroll, login, fetch the list and send
results. It is strict where a broken package would show: the enrollment code
works for one key only, the login must be signed with that key, and the list
and the results need the token of that login. So a runner that lost its key
at a restart cannot come back.

It runs in the MEHO image, because it uses the runner's own wire models::

    python runner_test_centre.py --cert tls.crt --key tls.key \\
        --url https://centre:8443 --runner edge-1 --code <code>

Each accepted call prints one line. The workflow ``runner-packages.yml`` reads
these lines. A refused call prints ``refused`` and the reason.
"""

from __future__ import annotations

import argparse
import json
import secrets
import ssl
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

import jwt

from meho_backplane.runner import wire
from meho_backplane.runner.key_id import ec_key_id

CHECK_REF = "ci-check"


class RefusedError(Exception):
    """The call is not allowed. The message says why and holds no secret."""

    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status = status


class Centre:
    """What the stand-in knows: one runner, its code, its key and its token."""

    def __init__(self, url: str, runner: str, code: str) -> None:
        self.url = url
        self.runner = runner
        self._code = code
        self._jwk: dict[str, str] | None = None
        self._token: str | None = None

    def enroll(self, body: dict[str, Any]) -> dict[str, Any]:
        if body["enrollment_code"] != self._code or body["runner_name"] != self.runner:
            raise RefusedError(403, "wrong code or runner name")
        jwk = body["public_key"]
        if self._jwk is not None and self._jwk != jwk:
            raise RefusedError(403, "the code was used with another key")
        self._jwk = jwk
        return {
            "client_id": f"runner:{self.runner}",
            "issuer": self.url,
            "token_endpoint": f"{self.url}/token",
            "signing_alg": "ES256",
            "key_id": ec_key_id(jwk),
        }

    def login(self, form: dict[str, list[str]]) -> dict[str, Any]:
        if self._jwk is None:
            raise RefusedError(401, "no key is enrolled")
        try:
            jwt.decode(
                form["client_assertion"][0],
                jwt.PyJWK({**self._jwk, "alg": "ES256"}).key,
                algorithms=["ES256"],
                audience=self.url,
                issuer=f"runner:{self.runner}",
            )
        except (KeyError, jwt.PyJWTError) as exc:
            raise RefusedError(401, f"login: {type(exc).__name__}") from exc
        self._token = secrets.token_urlsafe(16)
        return {"access_token": self._token, "expires_in": 300}

    def check_token(self, header: str | None) -> None:
        if self._token is None or header != f"Bearer {self._token}":
            raise RefusedError(401, "no valid token")

    def work_list(self) -> dict[str, Any]:
        """One read that needs no target: the certificate of this server."""
        item = wire.RunnerWorkItem(
            check_ref=CHECK_REF,
            op_id="net.tls_inspect",
            product="net",
            version="1.x",
            impl_id="net-probe",
            handler_ref="meho_backplane.connectors.net.tls.net_tls_inspect",
            params={"host": urlsplit(self.url).hostname, "port": urlsplit(self.url).port},
            safety_level="safe",
            principal=wire.RunnerPrincipal(
                sub="ci", tenant_id=uuid.UUID(int=1), tenant_role="operator"
            ),
        )
        return wire.RunnerAssignment(assignment_version="1", items=[item]).model_dump(mode="json")


class Handler(BaseHTTPRequestHandler):
    centre: Centre

    def _answer(self, status: int, body: dict[str, Any]) -> None:
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _route(self, method: str) -> dict[str, Any]:
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        call = (method, urlsplit(self.path).path)
        if call == ("POST", "/api/v1/runner-principals/enroll"):
            answer = self.centre.enroll(json.loads(raw))
            print(f"enrolled {answer['key_id']}", flush=True)
            return answer
        if call == ("POST", "/token"):
            answer = self.centre.login(parse_qs(raw.decode()))
            print("logged-in", flush=True)
            return answer
        self.centre.check_token(self.headers.get("Authorization"))
        if call == ("GET", "/api/v1/checks/assignment"):
            print("list-fetched", flush=True)
            return self.centre.work_list()
        if call == ("POST", "/api/v1/checks/results"):
            batch = wire.RunnerResultBatch.model_validate_json(raw)
            for result in batch.results:
                print(f"result {result.check_ref} {result.status}", flush=True)
            return {"refused": []}
        raise RefusedError(404, f"unknown call {method} {urlsplit(self.path).path}")

    def _handle(self, method: str) -> None:
        try:
            self._answer(200, self._route(method))
        except RefusedError as exc:
            print(f"refused {exc}", flush=True)
            self._answer(exc.status, {"detail": str(exc)})

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")

    def log_message(self, *_args: object) -> None:
        """No access log: the workflow reads only the lines above."""


def main() -> None:
    parser = argparse.ArgumentParser()
    for name in ("cert", "key", "url", "runner", "code"):
        parser.add_argument(f"--{name}", required=True)
    args = parser.parse_args()
    Handler.centre = Centre(args.url, args.runner, args.code)
    server = ThreadingHTTPServer(("0.0.0.0", urlsplit(args.url).port or 443), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(args.cert, args.key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    print("ready", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
