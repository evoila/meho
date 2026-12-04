# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 evoila Group

"""A made-up install of MEHO for the tests of ``policy_plan_e2e.py``.

:class:`FakeInstall` is a small HTTP server on 127.0.0.1. It answers the
routes the runner calls (health, preview, call, MCP, explain, audit rows,
approval requests, reject) as a build that equals the plan does: it reads
the answers from the plan's data file. A test breaks one thing with its
knobs. A stand-in ``meho`` program and a stand-in console driver send their
questions to the same server. Nothing here contacts a real install.

The audit rule of each answer comes from :data:`FAKE_RULES`, not from the
generator, so a wrong rule in the generator shows as a failed line.
"""

from __future__ import annotations

import json
import sys
import threading
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts/acceptance"))

import policy_plan_cases as cases_module

PLAN = cases_module.load_plan(cases_module.PLAN)

#: The tokens of the made-up logins. A test searches every output for them.
TOKENS = {
    "admin": "tok-admin-5f1e9c2a7d",
    "operator": "tok-operator-8b3d0e4f61",
    "reader": "tok-reader-2c7a9e1b55",
    "platform": "tok-platform-6e0d4b8a93",
    "agent": "tok-agent-1a4f7c9e02",
    "ruled": "tok-ruled-9d2b6e0c48",
    "granted": "tok-granted-3f8a1d7b26",
    "ruledperson": "tok-ruledperson-4b9e2a6c17",
}
#: Made up; a quote, a backslash and a letter that JSON writes escaped.
PASSWORD = 'made-up "console" w\u00f6rd\\ for tests'

LOGINS = {
    "admin": {"kind": "person", "role": "Admin"},
    "operator": {"kind": "person", "role": "Operator"},
    "reader": {"kind": "person", "role": "Reader"},
    "platform": {"kind": "person", "role": "Platform Admin"},
    "agent": {"kind": "agent", "role": "Operator"},
    "ruled": {"kind": "agent", "role": "Operator"},
    "granted": {"kind": "service", "role": "Operator"},
    "ruledperson": {"kind": "person", "role": "Operator"},
}

#: The audit rule of the fake's answers, by (level, column of the caller).
FAKE_RULES = {
    **{("safe", c): "model:safe_runs" for c in ("person", "personal_agent", "service_agent")},
    ("caution", "person"): "model:person_runs_caution",
    ("caution", "personal_agent"): "model:waits_for_person",
    ("caution", "service_agent"): "model:waits_for_person",
    **{
        ("dangerous", c): "model:waits_for_person"
        for c in ("person", "personal_agent", "service_agent")
    },
    **{
        ("destructive", c): "model:destructive_waits"
        for c in ("person", "personal_agent", "service_agent")
    },
}

#: The operation of each level, and of each rule of the rule table.
LEVEL_OPS = {level: f"demo.{level}" for level in PLAN["levels"]}
RULE_OPS = {row["rule"]: (f"demo.rule.{row['rule']}", row["level"]) for row in PLAN["rule_table"]}


def stand_in_text(url: str, cli: str | None, console: bool = True) -> str:
    """A stand-in file for the made-up install; every part filled in."""
    logins = {}
    for name, login in LOGINS.items():
        entry: dict[str, Any] = {**login, "token_env": f"PPE_{name.upper()}_TOKEN"}
        if name == "operator" and console:
            entry["console"] = {
                "username_env": "PPE_OPERATOR_USER",
                "password_env": "PPE_OPERATOR_PW",
            }
        logins[name] = entry
    data: dict[str, Any] = {
        "install": url,
        "admin": "admin",
        "logins": logins,
        "callers": {
            "personal_agent": "operator",
            "service_agent": "agent",
            "personal_agent_with_agent_rule": "ruledperson",
            "service_agent_with_agent_rule": "ruled",
            "service_agent_with_standing_grant": "granted",
        },
        "roles": {"Reader": "reader", "Operator": "operator", "Admin": "admin"},
        "levels": {
            level: {
                "connector": "demo-1.0",
                "op_id": op,
                "target": "demo-a",
                "params": {"name": "x"},
                "may_run": True,
            }
            for level, op in LEVEL_OPS.items()
        },
        "rules": {
            rule: {"connector": "demo-1.0", "op_id": op} for rule, (op, _) in RULE_OPS.items()
        },
    }
    data["roles"]["Platform Admin"] = "platform"
    if console:
        data["callers"]["person"] = "operator"
    if cli:
        data["cli"] = cli
    return json.dumps(data, indent=2)


def stand_in_env() -> dict[str, str]:
    env = {f"PPE_{name.upper()}_TOKEN": token for name, token in TOKENS.items()}
    env["PPE_OPERATOR_USER"] = "operator@example.test"
    env["PPE_OPERATOR_PW"] = PASSWORD
    return env


def _answer(level: str, column: str) -> str:
    row = next(r for r in PLAN["default_policy"] if r["level"] == level)
    return row[column]["answer"]


def _relation_kind(column: str) -> str:
    return {"person": "other_person"}.get(column, "any_agent")


class FakeInstall:
    """The made-up install. Each knob below breaks one thing."""

    def __init__(self) -> None:
        self.health: dict[str, Any] = {"status": "ok", "sandbox_mode": "off", "yolo_mode": "on"}
        #: (level, column) whose REST call answers the other way.
        self.wrong_rest_answer: tuple[str, str] | None = None
        #: A text that the wrong answer echoes in its error.
        self.echo: str = ""
        #: (level, column) whose audit row names a wrong rule.
        self.wrong_rule: tuple[str, str] | None = None
        #: (level, column) whose REST call stores its request and then gives no answer.
        self.no_reply: tuple[str, str] | None = None
        #: (code, address): every route answers with this redirect.
        self.redirect: tuple[int, str] | None = None
        #: Logins whose previews answer HTTP 500.
        self.preview_fails: set[str] = set()
        #: Logins in several tenants: without Meho-Tenant, health says so.
        self.several_tenants: set[str] = set()
        self.no_approvers = False
        self.no_may_approve = False
        #: Someone approved every request before the end: a reject answers 409.
        self.approved_first = False
        self.log: list[dict[str, Any]] = []
        self.requests: dict[str, dict[str, Any]] = {}
        self.rows: dict[str, dict[str, Any]] = {}
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.url = f"http://127.0.0.1:{self._server.server_address[1]}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> FakeInstall:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._server.shutdown()
        self._server.server_close()

    # --- who calls ----------------------------------------------------------

    def login_of(self, headers: Any) -> str | None:
        auth = headers.get("Authorization", "")
        token = auth.removeprefix("Bearer ")
        return next((name for name, t in TOKENS.items() if t == token), None)

    @staticmethod
    def column_of(login: str) -> str:
        return "personal_agent" if LOGINS[login]["kind"] == "person" else "service_agent"

    # --- answers ------------------------------------------------------------

    def level_of(self, op_id: str) -> str | None:
        for level, op in LEVEL_OPS.items():
            if op == op_id:
                return level
        return next((lvl for op, lvl in RULE_OPS.values() if op == op_id), None)

    def approvers(self, level: str, column: str) -> list[str]:
        return cases_module._approvers(PLAN, level, _relation_kind(column))

    def preview(self, body: dict[str, Any], login: str) -> dict[str, Any]:
        level = self.level_of(body.get("op_id", ""))
        if level is None:
            return {"status": "error", "extras": {"error_code": "unknown_op"}}
        answer = _answer(level, self.column_of(login)) if level in LEVEL_OPS else "run"
        verdict = {"run": "auto-execute", "wait": "needs-approval"}[answer]
        reply = {
            "status": "ok",
            "safety_level": level,
            "policy_verdict": verdict,
            "preview_hash": f"hash-{level}",
            "approvers": self.approvers(level, self.column_of(login)) if answer == "wait" else [],
        }
        if self.no_approvers:
            del reply["approvers"]
        return reply

    def call(
        self, body: dict[str, Any], login: str, ref: str, column: str, way: str
    ) -> dict[str, Any]:
        level = self.level_of(body.get("op_id", ""))
        if level is None:
            return {"status": "error", "extras": {"error_code": "unknown_op"}}
        if level == "destructive" and way != "console" and not body.get("preview_hash"):
            return {"status": "error", "extras": {"error_code": "preview_required"}}
        answer, rule = _answer(level, column), FAKE_RULES[(level, column)]
        wrong = way == "rest" and self.wrong_rest_answer == (level, column)
        if wrong:
            answer, rule = ("run", "model:agent_cell_runs") if answer == "wait" else ("wait", "")
        row_id = str(uuid.uuid4())
        self.rows[row_id] = {
            "id": row_id,
            "op_id": body["op_id"],
            "work_ref": ref,
            "policy_decision": answer,
            "policy_rule": "model:wrong" if self.wrong_rule == (level, column) else rule,
            "caller_kind": column,
        }
        reply: dict[str, Any] = {"status": "ok" if answer == "run" else "awaiting_approval"}
        if wrong and self.echo:
            reply["error"] = self.echo
        reply["audit_id"] = row_id if way != "console" else None
        if answer == "wait":
            request = str(uuid.uuid4())
            self.requests[request] = {
                "id": request,
                "status": "pending",
                "level": level,
                "login": login,
                "via": "console" if way == "console" else "token",
                "column": column,
                "work_ref": ref,
            }
            reply["extras"] = {"approval_request_id": request}
        return reply

    def explain(self, body: dict[str, Any]) -> dict[str, Any]:
        level = self.level_of(body.get("op_id", ""))
        if level is None:
            return {"status": "error"}
        principal, via = body.get("principal", "person"), body.get("via")
        column = (
            "service_agent"
            if principal != "person"
            else ("person" if via == "web" else "personal_agent")
        )
        answer = _answer(level, column)
        reply: dict[str, Any] = {"status": "ok", "answer": answer}
        if answer == "wait":
            groups = [f"MEHO-{g}" for g in self.approvers(level, column)]
            reply["approvers"] = {"groups": groups, "rule": "default"}
        return reply

    def approval(self, request: str, reader: str) -> tuple[int, Any]:
        found = self.requests.get(request)
        if found is None:
            return 404, {"detail": "approval_request_not_found"}
        role = LOGINS[reader]["role"]
        if role == "Reader":
            return 403, {"detail": "insufficient_role"}
        if found["login"] == reader:
            relation = "own" if found["via"] == "console" else "own_agent"
        elif LOGINS[found["login"]]["kind"] != "person":
            relation = "any_agent"
        else:
            relation = "other_person" if found["via"] == "console" else "any_agent"
        row = next(r for r in PLAN["approve"] if r["role"] == role and r["level"] == found["level"])
        may = found["status"] == "pending" and row[relation] == "yes"
        reply = {**found, "may_approve": may, "may_approve_reason": "ok" if may else "role_too_low"}
        if self.no_may_approve:
            del reply["may_approve"]
        return 200, reply

    # --- the HTTP side --------------------------------------------------------

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        install = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_: Any) -> None:
                return

            def _send(self, code: int, body: Any, extra: dict[str, str] | None = None) -> None:
                data = json.dumps(body).encode()
                kind = "application/json"
                if (extra or {}).pop("X-Fake-Sse", None):
                    # The MCP server may answer as server-sent events.
                    data = b"event: message\ndata: " + data + b"\n\n"
                    kind = "text/event-stream"
                self.send_response(code)
                self.send_header("Content-Type", kind)
                for key, value in (extra or {}).items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _body(self) -> Any:
                size = int(self.headers.get("Content-Length") or 0)
                return json.loads(self.rfile.read(size) or b"null")

            def do_GET(self) -> None:
                install.route(self, "GET", None)

            def do_POST(self) -> None:
                install.route(self, "POST", self._body())

        return Handler

    def route(self, h: Any, method: str, body: Any) -> None:
        parts = urlsplit(h.path)
        path, query = parts.path, parse_qs(parts.query)
        login = self.login_of(h.headers)
        ref = h.headers.get("Meho-Work-Ref", "")
        tenant = h.headers.get("Meho-Tenant")
        self.log.append({"method": method, "path": path, "login": login, "tenant": tenant})
        if self.redirect:
            h.send_response(self.redirect[0])
            h.send_header("Location", self.redirect[1])
            h.send_header("Content-Length", "0")
            h.end_headers()
            return
        if path == "/fake/console":
            h._send(200, self.call(body["body"], body["login"], body["ref"], "person", "console"))
            return
        if path == "/api/v1/policy/explain" and h.headers.get("X-Fake-Cli") == "1":
            h._send(200, self.explain(body))
            return
        if login is None:
            h._send(401, {"detail": "not signed in"})
            return
        if path == "/api/v1/health" and login in self.several_tenants and not tenant:
            h._send(200, {"vault": {"detail": "tenant_not_chosen"}, "yolo_mode": "on"})
            return
        if path == "/api/v1/operations/preview" and login in self.preview_fails:
            h._send(500, {"detail": "internal error"})
            return
        if path == "/api/v1/operations/call" and self.no_reply:
            level = self.level_of(body.get("op_id", ""))
            if (level, self.column_of(login)) == self.no_reply:
                # The request is stored, but the caller gets no answer.
                self.call(body, login, ref, self.column_of(login), "rest")
                h.close_connection = True
                return
        h._send(*self._answer(method, path, query, body, login, ref, h))

    def _answer(
        self, method: str, path: str, query: Any, body: Any, login: str, ref: str, h: Any
    ) -> tuple[Any, ...]:
        if path == "/api/v1/health":
            return 200, self.health
        if path == "/api/v1/operations/preview":
            return 200, self.preview(body, login)
        if path == "/api/v1/operations/call":
            return 200, self.call(body, login, ref, self.column_of(login), "rest")
        if path == "/api/v1/policy/explain":
            return 200, self.explain(body)
        if path == "/mcp":
            return self.mcp(body, login, ref)
        if path.startswith("/api/v1/audit/show/"):
            row = self.rows.get(path.rsplit("/", 1)[1])
            return (200, row) if row else (404, {})
        if path.startswith("/api/v1/audit/by-work-ref/"):
            wanted = unquote(path.removeprefix("/api/v1/audit/by-work-ref/"))
            return 200, {"rows": [r for r in self.rows.values() if r["work_ref"] == wanted]}
        if path == "/api/v1/approvals":
            wanted = query.get("work_ref", [None])[0]
            status = query.get("status", ["pending"])[0]
            return 200, [
                r
                for r in self.requests.values()
                if status in ("all", r["status"]) and r["work_ref"] == wanted
            ]
        if path.endswith("/reject"):
            request = self.requests.get(path.split("/")[-2])
            if request is None:
                return 404, {}
            if self.approved_first:
                request["status"] = "approved"
                return 409, {"detail": "approval_request_already_approved"}
            request["status"] = "rejected"
            request["reason"] = body["reason"]
            return 200, {"decision": "rejected"}
        if path.startswith("/api/v1/approvals/"):
            return self.approval(path.rsplit("/", 1)[1], login)
        return 404, {"detail": "no such route"}

    def mcp(self, body: Any, login: str, ref: str) -> tuple[Any, ...]:
        if body.get("method") == "initialize":
            return 200, {"jsonrpc": "2.0", "id": 1, "result": {}}, {"Mcp-Session-Id": "s-1"}
        if body.get("method") != "tools/call":
            return 202, {}
        args = body["params"]["arguments"]
        if body["params"]["name"] == "preview_operation":
            result = self.preview(args, login)
        else:
            result = self.call(args, login, ref, self.column_of(login), "mcp")
        message = {"jsonrpc": "2.0", "id": 2, "result": {"structuredContent": result}}
        return 200, message, {"X-Fake-Sse": "1"}


class FakeConsole:
    """The console driver of the tests: it asks the made-up install as a person."""

    def __init__(self, url: str) -> None:
        self.url = url
        self.calls: list[str] = []

    def call(self, login: Any, op: Any, work_ref: str) -> dict[str, str]:
        import urllib.request

        self.calls.append(login.name)
        data = json.dumps({"login": login.name, "body": op.body(), "ref": work_ref}).encode()
        request = urllib.request.Request(f"{self.url}/fake/console", data=data, method="POST")
        with urllib.request.urlopen(request, timeout=10) as answer:
            reply = json.loads(answer.read())
        found = {"status": reply["status"]}
        request_id = (reply.get("extras") or {}).get("approval_request_id")
        if request_id:
            found["approval_request_id"] = request_id
        return found

    def close(self) -> None:
        return


#: The stand-in meho program. It asks the made-up install's explain route.
CLI_SCRIPT = """#!{python}
import json, os, sys, urllib.request
args = sys.argv[1:]
def flag(name):
    return args[args.index(name) + 1] if name in args else None
body = {{"connector_id": args[2], "op_id": args[3], "groups": [flag("--groups")],
        "principal": flag("--principal")}}
if flag("--via"):
    body["via"] = flag("--via")
request = urllib.request.Request(flag("--backplane") + "/api/v1/policy/explain",
    data=json.dumps(body).encode(), method="POST",
    headers={{"X-Fake-Cli": "1", "Content-Type": "application/json",
             "Meho-Tenant": os.environ.get("MEHO_TENANT", "")}})
print(urllib.request.urlopen(request, timeout=10).read().decode())
"""


def write_cli(folder: Path) -> Path:
    path = folder / "meho"
    path.write_text(CLI_SCRIPT.format(python=sys.executable), encoding="utf-8")
    path.chmod(0o755)
    return path
