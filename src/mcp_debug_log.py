"""Opt-in diagnostics for the MCP HTTP endpoint (``MCP_DEBUG_LOG``).

Agents' MCP calls sometimes come back as an empty HTTP 200 (roadmap §10.2 in
docs/ops), and the pod logged only uvicorn access lines, so the cause never
showed. With ``MCP_DEBUG_LOG=1`` the server leaves, for every request to
``/mcp``:

* one summary line (``mcp_http``): session, JSON-RPC id, method, tool, status,
  response type, bytes, SSE events and pings, whether a JSON-RPC response for
  that id went out (and for which other id, if any — an error with a null id,
  which the server sends when it cannot tell the request, e.g. a GET without a
  session, is ``unmatched_error``, not another id), how the response ended
  (complete, client gone, never finished, exception, cancelled) and timing;
* a warning the moment a second request with the same JSON-RPC id is in flight
  in one session — the SDK keys a request's response stream by that id alone,
  which is how responses got swapped on 12/04;
* one handler line (``mcp_handler``) from inside FastMCP: the same ids, the
  outcome (ok, error, cancelled) and how long the tool itself took;
* the SDK's own loggers (``mcp``, ``sse_starlette``, ``uvicorn.error``) at
  DEBUG.

Nothing from a request or response body is logged except the JSON-RPC
envelope (id, method, tool name, result or error, ``isError``, error code).
Tool arguments and results — balances, positions, account numbers — never
reach a log line. The SDK lines go through :class:`RedactingFilter`, which
drops the ones that dump bodies (``sse_starlette``'s ``chunk:``), cuts any
payload out of the rest and scrubs tokens, keys and long numbers.

Off (the default) changes nothing: no middleware, uvicorn's own log config.
"""

from __future__ import annotations

import asyncio
import copy
import json
import logging
import os
import re
import time
import traceback
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

ENV_VAR = "MCP_DEBUG_LOG"
LOGGER_NAME = "kiwoom.mcp.debug"
LIBRARY_LOGGERS = ("mcp", "sse_starlette")

log = logging.getLogger(LOGGER_NAME)

_TRUE = {"1", "true", "yes", "on"}


def debug_log_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """True when ``MCP_DEBUG_LOG`` is set to 1/true/yes/on."""

    value = (os.environ if environ is None else environ).get(ENV_VAR, "")
    return value.strip().lower() in _TRUE


# ---------------------------------------------------------------------------
# Redaction


# A library line that carries a whole body is dropped, not trimmed: the body
# is the part that matters to it and the part we must not keep.
_DROPPED_TEMPLATES: tuple[tuple[str, str], ...] = (
    ("sse_starlette", "chunk:"),  # every SSE chunk, i.e. every tool result
    ("sse_starlette", "ping:"),  # a keepalive every 15 s per open stream
    ("mcp.server.sse", "Received JSON"),
    ("mcp.server.sse", "Validated client message"),
    ("mcp.server.sse", "Sending message via SSE"),
    ("mcp.server.sse", "Sending session message to writer"),
    ("mcp.server.sse", "Sent endpoint event"),
)

_SECRET = re.compile(
    r"""(?ix)
    (?P<key>authorization|x-api-key|api[_-]?key|app[_-]?key|appkey|secret[_-]?key|
        secretkey|client[_-]?secret|secret|access[_-]?token|refresh[_-]?token|token|
        password|passwd|cookie|acnt[_-]?no|account[_-]?(?:no|number))
    (?P<sep>["']?\s*[:=]\s*["']?)
    (?P<value>(?:bearer\s+)?[^\s"',;}\]]+)
    """
)
_BEARER = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")
_SESSION_HEX = re.compile(r"\b([0-9a-f]{8})[0-9a-f]{24}\b")
# Six or more digits, commas or underscores allowed inside: account numbers,
# balances, quantities. Short numbers (status codes, ports, ids) stay.
_LONG_NUMBER = re.compile(r"(?<![\w.])\d[\d,_]{4,}\d(?![\w.])")
# Where a payload starts inside a free-text library line: a JSON key or a
# pydantic/dataclass field that holds a body. Everything from it on goes.
_PAYLOAD_START = re.compile(
    r"""(?ix)
    ["']?\b(params|result|arguments|structuredContent|structured_content|content|
        body|data|input_value|message)\b["']?\s*[:=]
    """
)
_INPUT_VALUE = re.compile(r"input_value=.*$")

LIBRARY_LINE_LIMIT = 300
ERROR_LINE_LIMIT = 2000
OWN_LINE_LIMIT = 1000
TRACEBACK_LINE_LIMIT = 300
TRACEBACK_MAX_LINES = 60


def scrub_secrets(text: str) -> str:
    """Mask credential values and shorten MCP session ids."""

    text = _SECRET.sub(lambda m: f"{m.group('key')}{m.group('sep')}<redacted>", text)
    text = _BEARER.sub("Bearer <redacted>", text)
    return _SESSION_HEX.sub(r"\1…", text)


def scrub_numbers(text: str) -> str:
    return _LONG_NUMBER.sub("<num>", text)


def cut_payload(text: str) -> str:
    match = _PAYLOAD_START.search(text)
    if match is None:
        return text
    return text[: match.start()] + "<payload omitted>"


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"…(+{len(text) - limit} chars)"


def scrub_library_message(text: str, limit: int = LIBRARY_LINE_LIMIT) -> str:
    """What may be logged of a third-party log message, on one line."""

    text = " ".join(text.split())
    return _truncate(scrub_numbers(scrub_secrets(cut_payload(text))), limit)


def scrub_traceback(text: str) -> str:
    """Keep a traceback's frames and exception types, not the values in it.

    Source lines stay as they are (they are code, not data). Exception
    messages lose credentials and long numbers, and pydantic's
    ``input_value=...`` echo of the rejected input is dropped.
    """

    lines = text.splitlines()
    if len(lines) > TRACEBACK_MAX_LINES:
        skipped = len(lines) - TRACEBACK_MAX_LINES
        lines = [f"… {skipped} traceback lines skipped"] + lines[-TRACEBACK_MAX_LINES:]
    out = []
    for line in lines:
        line = _INPUT_VALUE.sub("input_value=<omitted>", line)
        out.append(_truncate(scrub_numbers(scrub_secrets(line)), TRACEBACK_LINE_LIMIT))
    return "\n".join(out)


class RedactingFilter(logging.Filter):
    """Handler filter for the debug log: drop body dumps, scrub the rest.

    Returns a scrubbed copy (Python 3.12 filters may replace the record), so
    other handlers of the same record are unaffected. Records from this
    module's own logger are built from envelope fields only; they keep their
    numbers (byte counts, durations) and only get the credential scrub.
    """

    def filter(self, record: logging.LogRecord) -> bool | logging.LogRecord:
        try:
            template = str(record.msg)
            for prefix, start in _DROPPED_TEMPLATES:
                if record.name.startswith(prefix) and template.startswith(start):
                    return False

            message = record.getMessage()
            own = record.name.startswith(LOGGER_NAME)
            if own:
                message = _truncate(scrub_secrets(message), OWN_LINE_LIMIT)
            else:
                limit = ERROR_LINE_LIMIT if record.levelno >= logging.WARNING else LIBRARY_LINE_LIMIT
                message = scrub_library_message(message, limit)

            clean = copy.copy(record)
            clean.msg = message
            clean.args = None
            if record.exc_info:
                clean.exc_text = scrub_traceback("".join(traceback.format_exception(*record.exc_info)).rstrip())
                clean.exc_info = None
            elif record.exc_text:
                clean.exc_text = scrub_traceback(record.exc_text)
            if record.stack_info:
                clean.stack_info = scrub_traceback(record.stack_info)
            return clean
        except Exception:  # never let the log filter break a request
            return False


class UtcFormatter(logging.Formatter):
    """``2026-12-04T06:41:10.123Z`` timestamps (logs are UTC, see CLAUDE.md §7)."""

    converter = time.gmtime

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:  # noqa: N802
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S", self.converter(record.created))
        return f"{stamp}.{int(record.msecs):03d}Z"


def build_log_config() -> dict[str, Any]:
    """uvicorn ``log_config`` for debug mode.

    Starts from uvicorn's own default so access lines look as before, then
    sends ``mcp``, ``sse_starlette``, this module's logger and ``uvicorn.error``
    through :class:`RedactingFilter` at DEBUG. Passed as ``log_config`` it also
    stops FastMCP from resetting the uvicorn levels afterwards.
    """

    from uvicorn.config import LOGGING_CONFIG

    config = copy.deepcopy(LOGGING_CONFIG)
    config["disable_existing_loggers"] = False
    config.setdefault("filters", {})["mcp_redact"] = {"()": RedactingFilter}
    config["formatters"]["mcp_debug"] = {
        "()": UtcFormatter,
        "fmt": "%(asctime)s %(levelname)s %(name)s: %(message)s",
    }
    config["handlers"]["mcp_debug"] = {
        "class": "logging.StreamHandler",
        "formatter": "mcp_debug",
        "filters": ["mcp_redact"],
        "stream": "ext://sys.stderr",
    }
    config["handlers"]["default"]["filters"] = ["mcp_redact"]
    config["loggers"]["uvicorn.error"] = {"level": "DEBUG"}
    for name in (*LIBRARY_LOGGERS, LOGGER_NAME):
        config["loggers"][name] = {"handlers": ["mcp_debug"], "level": "DEBUG", "propagate": False}
    return config


# ---------------------------------------------------------------------------
# JSON-RPC envelope


_SAFE_ID = re.compile(r"[A-Za-z0-9_.:-]{1,40}")
_SAFE_NAME = re.compile(r"[A-Za-z0-9_./-]{1,64}")


def safe_rpc_id(value: Any) -> str:
    """A JSON-RPC id as it may appear in a log line."""

    if value is None:
        return "-"
    if isinstance(value, bool):
        return "<bool>"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return value if _SAFE_ID.fullmatch(value) else f"<str len={len(value)}>"
    return f"<{type(value).__name__}>"


def safe_name(value: Any) -> str | None:
    """A method or tool name as it may appear in a log line."""

    if value is None:
        return None
    if isinstance(value, str) and _SAFE_NAME.fullmatch(value):
        return value
    return f"<{type(value).__name__}>"


def short_session(session_id: str | None) -> str:
    if not session_id:
        return "-"
    head = session_id[:8]
    return head if _SAFE_ID.fullmatch(head) else "<invalid>"


@dataclass(frozen=True)
class RpcEnvelope:
    """What one client message says about itself, nothing more."""

    kind: str  # request | notification | response | batch | invalid | empty
    rpc_id: str = "-"
    key: str | None = None  # the SDK's per-session stream key, str(id)
    method: str | None = None
    tool: str | None = None

    @property
    def label(self) -> str:
        """``method=`` value: the method, else what kind of message it was."""

        if self.method:
            return self.method
        return "-" if self.kind == "empty" else self.kind


def parse_client_message(body: bytes) -> RpcEnvelope:
    if not body.strip():
        return RpcEnvelope("empty")
    try:
        message = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return RpcEnvelope("invalid")
    if isinstance(message, list):
        return RpcEnvelope("batch", method=f"<batch of {len(message)}>")
    if not isinstance(message, dict):
        return RpcEnvelope("invalid")
    method = message.get("method")
    has_id = "id" in message and message["id"] is not None
    if method is not None:
        tool = None
        params = message.get("params")
        if method == "tools/call" and isinstance(params, dict):
            tool = safe_name(params.get("name"))
        if has_id:
            return RpcEnvelope("request", safe_rpc_id(message["id"]), str(message["id"]), safe_name(method), tool)
        return RpcEnvelope("notification", method=safe_name(method), tool=tool)
    if has_id:
        return RpcEnvelope("response", safe_rpc_id(message["id"]), str(message["id"]))
    return RpcEnvelope("invalid")


def _error_code(message: dict[str, Any]) -> Any:
    error = message.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    return code if isinstance(code, int) else "?"


@dataclass
class ResponseSeen:
    """JSON-RPC traffic the server wrote back on one HTTP response."""

    events: int = 0
    pings: int = 0
    notifications: int = 0
    own_response: str | None = None  # "result" | "error"
    tool_error: bool | None = None
    error_code: Any = None
    foreign_ids: list[str] = field(default_factory=list)
    # error codes of JSON-RPC errors with a null/absent id: the server could not
    # tell which request it was answering (no session, bad session, parse error),
    # so they belong to no request, this one or another, and are not a crossing.
    unmatched_errors: list[Any] = field(default_factory=list)
    unparsed: int = 0

    def record(self, message: Any, request_key: str | None) -> None:
        if not isinstance(message, dict):
            self.unparsed += 1
            return
        if "result" in message or "error" in message:
            if "error" in message and message.get("id") is None:
                self.unmatched_errors.append(_error_code(message))
            elif request_key is not None and str(message.get("id")) == request_key:
                if "error" in message:
                    self.own_response = "error"
                    self.error_code = _error_code(message)
                else:
                    self.own_response = "result"
                    result = message.get("result")
                    if isinstance(result, dict) and "isError" in result:
                        self.tool_error = bool(result.get("isError"))
            else:
                self.foreign_ids.append(safe_rpc_id(message.get("id")))
        elif "method" in message:
            self.notifications += 1
        else:
            self.unparsed += 1


class SseScanner:
    """Counts SSE events in response chunks and reads their JSON-RPC envelope."""

    def __init__(self) -> None:
        self._pending = ""

    def feed(self, chunk: bytes, seen: ResponseSeen, request_key: str | None) -> None:
        self._pending += chunk.decode("utf-8", errors="replace").replace("\r\n", "\n")
        *blocks, self._pending = self._pending.split("\n\n")
        for block in blocks:
            self._event(block, seen, request_key)

    def finish(self, seen: ResponseSeen, request_key: str | None) -> None:
        if self._pending.strip():
            self._event(self._pending, seen, request_key)
        self._pending = ""

    @staticmethod
    def _event(block: str, seen: ResponseSeen, request_key: str | None) -> None:
        lines = [line for line in block.split("\n") if line]
        if not lines:
            return
        if all(line.startswith(":") for line in lines):
            seen.pings += 1
            return
        data = "\n".join(line[5:].lstrip(" ") for line in lines if line.startswith("data:"))
        if not data:
            return  # e.g. the priming event (id only)
        seen.events += 1
        try:
            seen.record(json.loads(data), request_key)
        except ValueError:
            seen.unparsed += 1


# ---------------------------------------------------------------------------
# HTTP side: one line per request to /mcp


_JSON_PARSE_LIMIT = 4 * 1024 * 1024


@dataclass
class _InFlight:
    method: str | None
    tool: str | None
    started: float


def _ms(start: float, end: float | None) -> str:
    return "-" if end is None else str(int(round((end - start) * 1000)))


def _exception_name(exc: BaseException) -> str:
    if isinstance(exc, asyncio.CancelledError):
        return "cancelled"
    name = type(exc).__name__
    inner = getattr(exc, "exceptions", None)
    if isinstance(inner, tuple) and inner:
        name += "[" + ",".join(sorted({type(e).__name__ for e in inner})) + "]"
    return name


def _header(scope: Mapping[str, Any], name: bytes) -> str | None:
    for key, value in scope.get("headers") or ():
        if key.lower() == name:
            return value.decode("latin-1")
    return None


class McpHttpLogMiddleware:
    """Pure ASGI wrapper that logs each request to the MCP endpoint.

    It never logs a body: it reads the request body only to learn the JSON-RPC
    envelope, then hands the same bytes to the app, and it counts the SSE
    events the app writes back. It does not change what the app sends or
    receives; a failure in its own bookkeeping is swallowed.
    """

    def __init__(self, app: Any, path: str = "/mcp") -> None:
        self.app = app
        self.path = path.rstrip("/") or "/"
        self._in_flight: dict[tuple[str, str], list[_InFlight]] = {}

    async def __call__(self, scope: dict, receive: Any, send: Any) -> None:
        if scope.get("type") != "http" or (scope.get("path") or "").rstrip("/") != self.path:
            await self.app(scope, receive, send)
            return
        await _McpExchange(self, scope, receive, send).run()


class _McpExchange:
    """Book-keeping for one HTTP request to /mcp."""

    def __init__(self, owner: McpHttpLogMiddleware, scope: dict, receive: Any, send: Any) -> None:
        self.owner = owner
        self.scope = scope
        self.receive = receive
        self.send = send
        self.http_method = str(scope.get("method", "?"))
        self.session_id = _header(scope, b"mcp-session-id")
        self.envelope = RpcEnvelope("empty")
        self.started = time.monotonic()
        self.replay: list[dict] = []
        self.status: int | None = None
        self.content_type = "-"
        self.response_session: str | None = None
        self.headers_at: float | None = None
        self.first_byte_at: float | None = None
        self.finished_at: float | None = None
        self.client_gone_at: float | None = None
        self.bytes = 0
        self.seen = ResponseSeen()
        self.scanner = SseScanner()
        self.json_body: list[bytes] | None = None
        self.json_size = 0
        self.in_flight_key: tuple[str, str] | None = None
        self.in_flight_entry: _InFlight | None = None
        self.in_flight_count = 0
        self.duplicate_of: _InFlight | None = None

    async def run(self) -> None:
        if self.http_method == "POST":
            await self._read_body()
        self._start()
        outcome: str | None = None
        try:
            await self.owner.app(self.scope, self._receive, self._send)
        except BaseException as exc:
            outcome = _exception_name(exc)
            raise
        finally:
            self._finish(outcome)

    async def _read_body(self) -> None:
        chunks: list[bytes] = []
        while True:
            message = await self.receive()
            self.replay.append(message)
            if message.get("type") != "http.request":
                self._note_disconnect(message)
                break
            chunks.append(message.get("body", b""))
            if not message.get("more_body"):
                break
        body = b"".join(chunks)
        try:
            if len(body) <= _JSON_PARSE_LIMIT:
                self.envelope = parse_client_message(body)
            else:
                self.envelope = RpcEnvelope("invalid", method=f"<body {len(body)} bytes>")
        except Exception:
            self.envelope = RpcEnvelope("invalid")

    async def _receive(self) -> dict:
        if self.replay:
            return self.replay.pop(0)
        message = await self.receive()
        self._note_disconnect(message)
        return message

    def _note_disconnect(self, message: Mapping[str, Any]) -> None:
        # uvicorn also answers receive() with http.disconnect once the
        # response is complete; only one before that means the client left.
        if (
            message.get("type") == "http.disconnect"
            and self.finished_at is None
            and self.client_gone_at is None
        ):
            self.client_gone_at = time.monotonic()

    async def _send(self, message: dict) -> None:
        try:
            self._observe(message)
        except Exception:  # pragma: no cover - book-keeping must not break the response
            log.debug("mcp_http could not inspect a response message", exc_info=True)
        await self.send(message)

    def _observe(self, message: Mapping[str, Any]) -> None:
        now = time.monotonic()
        kind = message.get("type")
        if kind == "http.response.start":
            self.headers_at = now
            self.status = int(message.get("status", 0))
            headers = {k.lower(): v for k, v in (message.get("headers") or ())}
            content_type = headers.get(b"content-type", b"").decode("latin-1").split(";")[0].strip()
            self.content_type = {"text/event-stream": "sse", "application/json": "json"}.get(
                content_type, content_type or "-"
            )
            sid = headers.get(b"mcp-session-id")
            if sid is not None:
                self.response_session = sid.decode("latin-1")
            if self.content_type == "json":
                self.json_body = []
            return
        if kind != "http.response.body":
            return
        body = message.get("body", b"") or b""
        if body:
            self.bytes += len(body)
            if self.first_byte_at is None:
                self.first_byte_at = now
            if self.content_type == "sse":
                self.scanner.feed(body, self.seen, self.envelope.key)
            elif self.json_body is not None:
                self.json_size += len(body)
                if self.json_size <= _JSON_PARSE_LIMIT:
                    self.json_body.append(body)
                else:
                    self.json_body = None
        if not message.get("more_body", False):
            self.finished_at = now
            if self.content_type == "sse":
                self.scanner.finish(self.seen, self.envelope.key)
            elif self.json_body:
                try:
                    payload = json.loads(b"".join(self.json_body))
                except ValueError:
                    self.seen.unparsed += 1
                else:
                    for item in payload if isinstance(payload, list) else [payload]:
                        self.seen.record(item, self.envelope.key)

    # -- in-flight registry --------------------------------------------------

    def _start(self) -> None:
        env = self.envelope
        try:
            if env.kind == "request" and self.session_id and env.key is not None:
                self.in_flight_key = (self.session_id, env.key)
                registry = self.owner._in_flight
                others = registry.setdefault(self.in_flight_key, [])
                if others:
                    self.duplicate_of = others[0]
                self.in_flight_entry = _InFlight(env.method, env.tool, self.started)
                others.append(self.in_flight_entry)
                self.in_flight_count = sum(
                    len(v) for (sid, _), v in registry.items() if sid == self.session_id
                )
            log.debug(
                "mcp_http start %s sid=%s rid=%s method=%s tool=%s inflight=%s",
                self.http_method, short_session(self.session_id), env.rpc_id,
                env.label, env.tool or "-", self.in_flight_count or "-",
            )
            if self.duplicate_of is not None:
                other = self.duplicate_of
                log.warning(
                    "mcp_http duplicate in-flight id sid=%s rid=%s method=%s tool=%s "
                    "other_method=%s other_tool=%s other_age_ms=%s inflight=%s",
                    short_session(self.session_id), env.rpc_id, env.method, env.tool or "-",
                    other.method, other.tool or "-", _ms(other.started, self.started),
                    self.in_flight_count,
                )
        except Exception:  # pragma: no cover
            log.debug("mcp_http could not record a request start", exc_info=True)

    def _release(self) -> None:
        if self.in_flight_key is None or self.in_flight_entry is None:
            return
        registry = self.owner._in_flight
        entries = registry.get(self.in_flight_key, [])
        if self.in_flight_entry in entries:
            entries.remove(self.in_flight_entry)
        if not entries:
            registry.pop(self.in_flight_key, None)

    # -- summary -------------------------------------------------------------

    def _finish(self, outcome: str | None) -> None:
        try:
            self._release()
            ended = time.monotonic()
            env = self.envelope
            seen = self.seen
            problems: list[str] = []

            if outcome is not None:
                end = "cancelled" if outcome == "cancelled" else "exception"
                problems.append(end)
            elif self.status is None:
                end = "no_response"
                problems.append(end)
            elif self.finished_at is None:
                end = "client_gone" if self.client_gone_at is not None else "unfinished"
                problems.append(end)
            else:
                end = "complete"

            if self.client_gone_at is not None and "client_gone" not in problems:
                problems.append("client_gone")

            expects_response = (
                self.http_method == "POST" and env.kind == "request" and self.status is not None
                and 200 <= self.status < 300
            )
            if expects_response and seen.own_response is None:
                problems.append("no_rpc_response")
            if seen.foreign_ids:
                problems.append("foreign_rpc_response")
            if self.duplicate_of is not None:
                problems.append("duplicate_id")
            if self.status is not None and self.status >= 500:
                problems.append(f"http_{self.status}")
            if self.http_method == "GET" and problems == ["client_gone"]:
                problems = []  # a standalone SSE stream ends when the client closes it

            fields = [
                f"sid={short_session(self.session_id or self.response_session)}",
                f"rid={env.rpc_id}",
                f"method={env.label}",
                f"tool={env.tool or '-'}",
                f"status={self.status if self.status is not None else '-'}",
                f"type={self.content_type}",
                f"bytes={self.bytes}",
            ]
            if self.content_type == "sse" or seen.events or seen.pings:
                fields += [f"events={seen.events}", f"pings={seen.pings}"]
            if seen.notifications:
                fields.append(f"notifications={seen.notifications}")
            if env.kind == "request":
                fields.append(f"rpc={seen.own_response or 'none'}")
            if seen.tool_error is not None:
                fields.append(f"tool_error={'yes' if seen.tool_error else 'no'}")
            if seen.error_code is not None:
                fields.append(f"rpc_error_code={seen.error_code}")
            if seen.foreign_ids:
                fields.append(f"foreign_ids={','.join(seen.foreign_ids[:5])}")
            if seen.unmatched_errors:
                fields.append(f"unmatched_error={','.join(str(c) for c in seen.unmatched_errors[:5])}")
            if seen.unparsed:
                fields.append(f"unparsed={seen.unparsed}")
            fields.append(f"end={end}")
            if outcome is not None and outcome != "cancelled":
                fields.append(f"exc={outcome}")
            if self.client_gone_at is not None:
                fields.append(f"client_gone_ms={_ms(self.started, self.client_gone_at)}")
            fields += [
                f"dur_ms={_ms(self.started, ended)}",
                f"headers_ms={_ms(self.started, self.headers_at)}",
                f"first_byte_ms={_ms(self.started, self.first_byte_at)}",
            ]
            if self.in_flight_count:
                fields.append(f"inflight={self.in_flight_count}")
            if problems:
                fields.append(f"problem={','.join(problems)}")

            level = logging.WARNING if problems else logging.INFO
            log.log(level, "mcp_http %s %s", self.http_method, " ".join(fields))
        except Exception:  # pragma: no cover
            log.debug("mcp_http could not write the summary", exc_info=True)


# ---------------------------------------------------------------------------
# Handler side: FastMCP middleware


def _handler_ids(context: Any) -> tuple[str, str]:
    ctx = getattr(context, "fastmcp_context", None)
    sid = rid = None
    if ctx is not None:
        try:
            rid = ctx.request_id
        except Exception:
            rid = None
        try:
            request = ctx.request_context.request if ctx.request_context is not None else None
            headers = getattr(request, "headers", None)
            sid = headers.get("mcp-session-id") if headers is not None else None
        except Exception:
            sid = None
    return short_session(sid), safe_rpc_id(rid)


def make_handler_middleware() -> Any:
    """FastMCP middleware that logs each request's handler outcome and time."""

    from fastmcp.server.middleware import Middleware

    class McpHandlerLogMiddleware(Middleware):
        async def on_request(self, context: Any, call_next: Any) -> Any:
            started = time.monotonic()
            method = safe_name(getattr(context, "method", None)) or "-"
            tool = safe_name(getattr(context.message, "name", None)) if method == "tools/call" else None
            sid, rid = _handler_ids(context)
            try:
                result = await call_next(context)
            except BaseException as exc:
                name = _exception_name(exc)
                outcome = "cancelled" if name == "cancelled" else "error"
                log.warning(
                    "mcp_handler sid=%s rid=%s method=%s tool=%s outcome=%s%s dur_ms=%s",
                    sid, rid, method, tool or "-", outcome,
                    "" if outcome == "cancelled" else f" exc={name}", _ms(started, time.monotonic()),
                )
                raise
            is_error = getattr(result, "isError", None)
            if is_error is None:
                is_error = getattr(result, "is_error", None)
            log.info(
                "mcp_handler sid=%s rid=%s method=%s tool=%s outcome=%s dur_ms=%s",
                sid, rid, method, tool or "-", "tool_error" if is_error else "ok",
                _ms(started, time.monotonic()),
            )
            return result

    return McpHandlerLogMiddleware()


def http_run_options(server: Any, environ: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Extra ``run_http_async`` arguments for the debug log, empty when off.

    When on, also installs the handler middleware on ``server`` (a FastMCP).
    """

    if not debug_log_enabled(environ):
        return {}
    from starlette.middleware import Middleware

    server.add_middleware(make_handler_middleware())
    return {
        "middleware": [Middleware(McpHttpLogMiddleware, path="/mcp")],
        "uvicorn_config": {"log_config": build_log_config()},
    }
