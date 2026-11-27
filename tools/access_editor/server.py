"""A local editor for the access-control files: ``make access-editor``.

It serves a page on 127.0.0.1 for editing ``config/access-control.<env>.json``,
the one file per environment that says who gets which subagents and tools. The
editor has no rules of its own: it checks with the backend's model and name
check, and lists what can be granted from the backend's catalog, so the page and
the running agent cannot disagree.

    make access-editor
    python tools/access_editor/server.py --port 8800 --no-browser

Only this machine can reach it, and it writes nothing but those files. A saved
file reaches an environment with that environment's next image deploy: the file
is baked into the image.
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import os
import re
import secrets
import sys
import tempfile
import threading
import traceback
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[2]
CONFIG_DIR = ROOT / "config"
STATIC_DIR = Path(__file__).resolve().parent / "static"
FILE_RE = re.compile(r"\Aaccess-control\.([a-z0-9][a-z0-9_-]*)\.json\Z")
# Environments listed first, in this order; the rest follow by name, the example last.
ENV_ORDER = ("dev", "stage", "prod")
DEFAULT_PORT = 8765
MAX_BODY = 4 * 1024 * 1024
STATIC = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/app.css": ("app.css", "text/css; charset=utf-8"),
}
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Content-Security-Policy": "default-src 'self'; script-src 'self'; style-src 'self'; "
    "img-src 'self' data:; connect-src 'self'; base-uri 'none'; form-action 'none'; "
    "frame-ancestors 'none'",
}
# Importing the backend builds its tool objects but calls nothing; these keep it
# offline whatever the local .env says. The editor never runs the agent.
OFFLINE_ENV = {
    "SERVICENOW_MODE": "mock",
    "PERSISTENCE_BACKEND": "memory",
    "AGENT_USE_MANAGED_IDENTITY": "false",
}


def dump(data: Any) -> str:
    """A file's text as the editor writes it: two-space indent, a final newline."""

    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def etag(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def write_atomically(path: Path, raw: bytes) -> None:
    """Replace ``path`` in one step, keeping its permissions: never half-written."""

    mode = path.stat().st_mode & 0o777
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


class ApiError(Exception):
    """A request the editor refuses, with the status and body to answer it with."""

    def __init__(self, status: HTTPStatus, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.status = status
        self.body = {"error": message, **extra}


def _issue(where: str, msg: str) -> dict[str, str]:
    return {"where": where, "msg": msg}


class Editor:
    """What the page asks for, answered with the backend's own code."""

    def __init__(self, config_dir: Path = CONFIG_DIR) -> None:
        os.environ.update(OFFLINE_ENV)
        if str(ROOT / "src") not in sys.path:
            sys.path.insert(0, str(ROOT / "src"))
        try:
            from pydantic import ValidationError

            from v1.core.access_catalog import FILE_TOOLS, access_catalog
            from v1.core.middlewares import access_control
        except ImportError as exc:
            raise SystemExit(
                f"Cannot import the backend with {sys.executable}: {exc}\n"
                "Run `uv sync` first, or point PY= at a synced virtualenv."
            ) from exc
        self.config_dir = config_dir
        self.token = secrets.token_urlsafe(24)
        self._ac = access_control
        self._invalid = ValidationError
        self._catalog = access_catalog()
        self._file_tools = list(FILE_TOOLS)
        self._lock = threading.Lock()

    # -- the files ---------------------------------------------------------------

    def _path(self, env: Any) -> Path:
        if not isinstance(env, str) or not FILE_RE.match(f"access-control.{env}.json"):
            raise ApiError(HTTPStatus.BAD_REQUEST, f"{env!r} is not an environment name.")
        path = self.config_dir / f"access-control.{env}.json"
        if not path.is_file():
            raise ApiError(HTTPStatus.NOT_FOUND, f"config/{path.name} does not exist.")
        return path

    def envs(self) -> list[dict[str, str]]:
        """Each ``config/access-control.<env>.json``, by environment."""

        found = [
            match.group(1)
            for path in self.config_dir.glob("access-control.*.json")
            if (match := FILE_RE.match(path.name))
        ]
        found.sort(
            key=lambda env: (
                env == "example",
                ENV_ORDER.index(env) if env in ENV_ORDER else len(ENV_ORDER),
                env,
            )
        )
        return [{"env": env, "file": f"config/access-control.{env}.json"} for env in found]

    def policy(self, env: Any) -> dict[str, Any]:
        """One environment's file: its data, or why it is not JSON."""

        path = self._path(env)
        raw = path.read_bytes()
        text = raw.decode("utf-8", errors="replace")
        loaded: dict[str, Any] = {"env": env, "file": f"config/{path.name}", "etag": etag(raw)}
        try:
            data = json.loads(text)
        except ValueError as exc:
            return {**loaded, "data": None, "parse_error": str(exc), "text": text}
        return {**loaded, "data": data, "parse_error": None, "canonical": dump(data) == text}

    # -- the backend's checks --------------------------------------------------------

    def catalog(self) -> dict[str, Any]:
        """Every agent, the orchestrator first, with every tool it can be given."""

        ac = self._ac
        return {
            "orchestrator": ac.ORCHESTRATOR,
            "search_tool": ac.SEARCH_TOOL_NAME,
            "file_tools": self._file_tools,
            "agents": [
                {
                    "name": name,
                    "description": entry.description,
                    "tools": [
                        {"name": tool, "description": text} for tool, text in entry.tools.items()
                    ],
                }
                for name, entry in self._catalog.items()
            ],
        }

    def _validate(self, data: Any) -> Any:
        """The policy exactly as the backend would load the saved file."""

        return self._ac.AccessPolicy.model_validate_json(dump(data))

    def check(self, env: Any, data: Any) -> dict[str, Any]:
        """What startup would refuse (errors), what it would allow but is likely a
        mistake (warnings), and the change against the file on disk (diff)."""

        result: dict[str, Any] = {"errors": [], "warnings": []}
        try:
            policy = self._validate(data)
        except self._invalid as exc:
            for error in exc.errors(include_url=False):
                message = str(error["msg"]).removeprefix("Value error, ")
                result["errors"].append(_issue(".".join(map(str, error["loc"])), message))
        else:
            tools = {agent: entry.tools for agent, entry in self._catalog.items()}
            for problem in self._ac.policy_name_problems(policy, tools):
                where, _, message = problem.partition(": ")
                result["errors"].append(_issue(where, message))
            if not result["errors"]:
                result["warnings"] = self._warnings(policy)
        if env is not None:
            path = self._path(env)
            before = path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
            after = dump(data).splitlines(keepends=True)
            name = f"config/{path.name}"
            result["diff"] = "".join(difflib.unified_diff(before, after, f"a/{name}", f"b/{name}"))
        return result

    def _warnings(self, policy: Any) -> list[dict[str, str]]:
        """Allowed by the backend, but most likely not what the author meant.

        A grant of a subagent that is off, or of a tool blocked for everyone, is
        not one: switching a subagent or tool off for one environment while the
        groups keep it is how the files are meant to differ.
        """

        orchestrator = self._ac.ORCHESTRATOR
        on = policy.subagents_on
        blocked = set(policy.global_policy.blocked_tools)
        grants = policy.grants()
        warnings = []
        granted = {name for grant in grants.values() for name in grant.subagents}
        for name in self._catalog:
            if name in on and name not in granted:
                warnings.append(
                    _issue(f"global.subagents.{name}", f"{name} is on, but no group grants it")
                )
        if "read_file" in blocked:
            warnings.append(
                _issue(
                    "global.blocked_tools",
                    "read_file is blocked for everyone: no agent can open its skills, the "
                    "earlier part of a long conversation, or a large tool result",
                )
            )
        for place, grant in grants.items():
            for agent, tools in grant.tool_grants().items():
                if agent not in self._catalog:
                    continue  # an error already
                section = orchestrator if agent == orchestrator else f"subagents.{agent}"
                where = f"{place}.{section}"
                if agent != orchestrator and not tools.tools:
                    warnings.append(_issue(where, f"grants {agent} without any of its tools"))
                elif "read_file" not in tools.tools and "read_file" not in blocked:
                    cannot = (
                        "its skills (the formatting rules), the earlier part of a long "
                        "conversation, or a large tool result saved to a file"
                        if agent == orchestrator
                        else "a large tool result saved to a file"
                    )
                    warnings.append(
                        _issue(where, f"{agent} lacks read_file: it cannot open {cannot}")
                    )
        return warnings

    def save(self, env: Any, data: Any, expected_etag: Any, force: bool) -> dict[str, Any]:
        """Write ``data`` to the environment's file, unless the backend would refuse
        it or the file changed since the page read it (``force`` writes anyway)."""

        path = self._path(env)
        checked = self.check(None, data)
        if checked["errors"]:
            raise ApiError(
                HTTPStatus.UNPROCESSABLE_ENTITY,
                "The backend would refuse this file. Fix its errors first.",
                errors=checked["errors"],
            )
        with self._lock:
            current = etag(path.read_bytes())
            if not force and current != expected_etag:
                raise ApiError(
                    HTTPStatus.CONFLICT,
                    f"config/{path.name} changed on disk after you opened it.",
                    etag=current,
                )
            write_atomically(path, dump(data).encode("utf-8"))
        return self.policy(env)


class EditorServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port: int, editor: Editor) -> None:
        super().__init__(("127.0.0.1", port), Handler)
        self.editor = editor
        port = self.server_address[1]
        self.hosts = frozenset({f"127.0.0.1:{port}", f"localhost:{port}"})
        self.origins = frozenset(f"http://{host}" for host in self.hosts)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}/"


class Handler(BaseHTTPRequestHandler):
    server: EditorServer
    server_version = "access-editor"

    def log_message(self, format: str, *args: Any) -> None:
        pass  # quiet: the page shows what happened

    # -- answering ---------------------------------------------------------------

    def _send(self, status: HTTPStatus, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, body: Any, status: HTTPStatus = HTTPStatus.OK) -> None:
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self._send(status, raw, "application/json; charset=utf-8")

    def _static(self, route: str) -> None:
        name, content_type = STATIC[route]
        body = (STATIC_DIR / name).read_bytes()
        if name == "index.html":
            body = body.replace(b"__EDITOR_TOKEN__", self.server.editor.token.encode("ascii"))
        self._send(HTTPStatus.OK, body, content_type)

    # -- who may ask -------------------------------------------------------------

    def _local(self) -> bool:
        """Only this machine's pages: a page from elsewhere that resolves its own
        host name to 127.0.0.1 still sends that name, and is refused."""

        if self.headers.get("Host", "") in self.server.hosts:
            return True
        self._json({"error": "This editor answers only on 127.0.0.1."}, HTTPStatus.FORBIDDEN)
        return False

    def _from_the_page(self) -> bool:
        """A change must come from the editor's own page: same origin, JSON, its token."""

        origin = self.headers.get("Origin")
        content_type = self.headers.get("Content-Type", "").split(";")[0].strip().lower()
        token = self.headers.get("X-Editor-Token", "")
        if (
            (origin is None or origin in self.server.origins)
            and content_type == "application/json"
            and secrets.compare_digest(token, self.server.editor.token)
        ):
            return True
        self._json({"error": "Refused: not from the editor's page."}, HTTPStatus.FORBIDDEN)
        return False

    def _body(self) -> dict[str, Any]:
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError as exc:
            raise ApiError(HTTPStatus.LENGTH_REQUIRED, "Content-Length is required.") from exc
        if length < 0 or length > MAX_BODY:
            raise ApiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "The request is too large.")
        try:
            body = json.loads(self.rfile.read(length))
        except ValueError as exc:
            raise ApiError(HTTPStatus.BAD_REQUEST, "The request is not JSON.") from exc
        if not isinstance(body, dict):
            raise ApiError(HTTPStatus.BAD_REQUEST, "The request must be a JSON object.")
        return body

    # -- routes ------------------------------------------------------------------

    def do_GET(self) -> None:
        if not self._local():
            return
        url = urlsplit(self.path)
        editor = self.server.editor
        try:
            if url.path in STATIC:
                return self._static(url.path)
            if url.path == "/api/envs":
                return self._json(editor.envs())
            if url.path == "/api/catalog":
                return self._json(editor.catalog())
            if url.path == "/api/policy":
                return self._json(editor.policy(parse_qs(url.query).get("env", [""])[0]))
            raise ApiError(HTTPStatus.NOT_FOUND, "Not found.")
        except ApiError as exc:
            self._json(exc.body, exc.status)
        except Exception as exc:  # noqa: BLE001 - answer the page, log the rest
            self._failed(exc)

    def do_POST(self) -> None:
        if not self._local() or not self._from_the_page():
            return
        editor = self.server.editor
        try:
            body = self._body()
            route = urlsplit(self.path).path
            if route == "/api/check":
                result = editor.check(body.get("env"), body.get("data"))
            elif route == "/api/save":
                result = editor.save(
                    body.get("env"), body.get("data"), body.get("etag"), body.get("force") is True
                )
            else:
                raise ApiError(HTTPStatus.NOT_FOUND, "Not found.")
        except ApiError as exc:
            return self._json(exc.body, exc.status)
        except Exception as exc:  # noqa: BLE001 - answer the page, log the rest
            return self._failed(exc)
        self._json(result)

    def _failed(self, exc: Exception) -> None:
        traceback.print_exception(exc, file=sys.stderr)
        self._json(
            {"error": f"The editor failed: {type(exc).__name__}: {exc}"},
            HTTPStatus.INTERNAL_SERVER_ERROR,
        )


def _bind(port: int | None, editor: Editor) -> EditorServer:
    """The requested port, or the first free one from :data:`DEFAULT_PORT`."""

    candidates = [port] if port is not None else range(DEFAULT_PORT, DEFAULT_PORT + 20)
    for candidate in candidates:
        try:
            return EditorServer(candidate, editor)
        except OSError as exc:
            last = exc
    raise SystemExit(f"Cannot listen on 127.0.0.1 port {port or DEFAULT_PORT}: {last}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--port", type=int, help=f"default: the first free from {DEFAULT_PORT}")
    parser.add_argument("--no-browser", action="store_true", help="do not open a browser tab")
    args = parser.parse_args(argv)

    server = _bind(args.port, Editor())
    print(f"Access-control editor: {server.url}  (Ctrl-C stops it)", flush=True)
    if not args.no_browser:
        threading.Timer(0.3, webbrowser.open, (server.url,)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
