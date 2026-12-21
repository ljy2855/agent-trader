"""MCP_DEBUG_LOG: the switch, the redaction, and the per-request /mcp lines."""

from __future__ import annotations

import asyncio
import importlib
import json
import logging
import logging.config
import sys
import types

import pytest

from src import mcp_debug_log as dbg

ACCOUNT_NO = "1234567890"
BALANCE = "12,345,678"
APP_KEY = "AK-very-secret-app-key"
SID = "9bec7b3c0f1e4d2a8b6c5d4e3f2a1b0c"


# ---------------------------------------------------------------------------
# env switch


@pytest.mark.parametrize("value", ["1", "true", "TRUE", "yes", " on "])
def test_switch_on(value):
    assert dbg.debug_log_enabled({"MCP_DEBUG_LOG": value}) is True


@pytest.mark.parametrize("value", ["", "0", "false", "off", "no", "debug"])
def test_switch_off(value):
    assert dbg.debug_log_enabled({"MCP_DEBUG_LOG": value}) is False


def test_switch_off_when_unset():
    assert dbg.debug_log_enabled({}) is False


class _FakeServer:
    def __init__(self):
        self.middleware = []

    def add_middleware(self, middleware):
        self.middleware.append(middleware)


def test_run_options_empty_and_server_untouched_when_off():
    server = _FakeServer()
    assert dbg.http_run_options(server, {}) == {}
    assert server.middleware == []


def test_run_options_add_http_and_handler_logging_when_on():
    server = _FakeServer()
    options = dbg.http_run_options(server, {"MCP_DEBUG_LOG": "1"})

    assert [m.cls for m in options["middleware"]] == [dbg.McpHttpLogMiddleware]
    assert options["middleware"][0].kwargs == {"path": "/mcp"}
    config = options["uvicorn_config"]["log_config"]
    for name in ("mcp", "sse_starlette", dbg.LOGGER_NAME):
        assert config["loggers"][name]["level"] == "DEBUG"
    assert config["loggers"]["uvicorn.error"]["level"] == "DEBUG"
    assert len(server.middleware) == 1


@pytest.mark.parametrize("env,expect_extra", [({}, False), ({"MCP_DEBUG_LOG": "1"}, True)])
def test_main_http_passes_the_options_to_fastmcp(monkeypatch, env, expect_extra):
    monkeypatch.delenv("MCP_DEBUG_LOG", raising=False)
    monkeypatch.delenv("KIWOOM_BACKGROUND_AUTO_START", raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    seen = {}

    class _Mcp(_FakeServer):
        async def run_http_async(self, **kwargs):
            seen.update(kwargs)

    # Only the wiring is under test: a stand-in for the Kiwoom server module.
    fake = types.ModuleType("src.mcp_server")
    fake.mcp_server = types.SimpleNamespace(mcp=_Mcp())
    monkeypatch.setitem(sys.modules, "src.mcp_server", fake)
    monkeypatch.delitem(sys.modules, "main_http", raising=False)
    main_http = importlib.import_module("main_http")
    monkeypatch.delitem(sys.modules, "main_http")

    asyncio.run(main_http._serve())

    assert seen["transport"] == "streamable-http" and seen["path"] == "/mcp"
    assert ("middleware" in seen) is expect_extra
    assert ("uvicorn_config" in seen) is expect_extra
    assert len(fake.mcp_server.mcp.middleware) == (1 if expect_extra else 0)


# ---------------------------------------------------------------------------
# redaction


def _record(name, msg, *args, level=logging.DEBUG, exc_info=None):
    return logging.LogRecord(name, level, __file__, 1, msg, args, exc_info)


def _filtered(record):
    out = dbg.RedactingFilter().filter(record)
    if out is False:
        return None
    return out.getMessage() + ("\n" + out.exc_text if out.exc_text else "")


def test_sse_chunk_dump_and_pings_are_dropped():
    body = f'event: message\r\ndata: {{"result":{{"acnt_no":"{ACCOUNT_NO}"}}}}\r\n\r\n'.encode()
    assert _filtered(_record("sse_starlette.sse", "chunk: %s", body)) is None
    assert _filtered(_record("sse_starlette.sse", "ping: %s", b": ping - 2026\r\n\r\n")) is None
    assert _filtered(_record("mcp.server.sse", "Received JSON: %s", body)) is None


def test_library_line_loses_credentials_numbers_and_payload():
    text = _filtered(_record(
        "mcp.server.streamable_http",
        "headers Authorization: Bearer abc.def.ghi appkey=%s acnt_no %s total %s",
        APP_KEY, ACCOUNT_NO, BALANCE,
    ))
    assert "abc.def.ghi" not in text and APP_KEY not in text
    assert ACCOUNT_NO not in text and BALANCE not in text
    assert "<redacted>" in text and "<num>" in text


@pytest.mark.parametrize("message", [
    "dropped a frame received before the first request: JSONRPCRequest(method='tools/call', "
    f"params={{'name': 'get_account_evaluation', 'arguments': {{'acnt': '{ACCOUNT_NO}'}}}})",
    f'transport yielded exception: {{"jsonrpc":"2.0","id":3,"result":{{"tot":"{BALANCE}"}}}}',
])
def test_library_payload_is_cut(message):
    text = _filtered(_record("mcp.server.runner", message))
    assert text.endswith("<payload omitted>")
    assert ACCOUNT_NO not in text and BALANCE not in text and "get_account_evaluation" not in text


def test_library_line_is_one_line_and_bounded():
    text = _filtered(_record("mcp.server.streamable_http", "Request stream 3 not found\n        for message."))
    assert text == "Request stream 3 not found for message."
    long = _filtered(_record("mcp.server.streamable_http", "x" * 1000))
    assert len(long) < 400 and long.endswith("(+700 chars)")


def test_session_ids_are_shortened():
    text = _filtered(_record("mcp.server.streamable_http_manager", "Created new transport with session ID: %s", SID))
    assert text.endswith("9bec7b3c…") and SID not in text


def test_traceback_keeps_frames_but_not_values():
    try:
        raise ValueError(f"appkey={APP_KEY} acnt_no={ACCOUNT_NO} input_value={{'tot': '{BALANCE}'}}")
    except ValueError:
        record = _record("mcp.server.streamable_http", "Error in SSE writer",
                         level=logging.ERROR, exc_info=sys.exc_info())
    text = _filtered(record)
    assert "Traceback" in text and "ValueError" in text and "test_traceback_keeps_frames" in text
    assert APP_KEY not in text and ACCOUNT_NO not in text and BALANCE not in text


def test_filter_does_not_mutate_the_original_record():
    record = _record("mcp.server.streamable_http", "acnt_no=%s", ACCOUNT_NO)
    dbg.RedactingFilter().filter(record)
    assert record.getMessage() == f"acnt_no={ACCOUNT_NO}"


def test_own_lines_keep_counts_but_not_credentials():
    text = _filtered(_record(dbg.LOGGER_NAME, "mcp_http POST bytes=%s dur_ms=%s token=%s", 1234567, 412, APP_KEY))
    assert "bytes=1234567" in text and "dur_ms=412" in text and APP_KEY not in text


@pytest.fixture
def restore_logging():
    names = ["uvicorn", "uvicorn.error", "uvicorn.access", "mcp", "sse_starlette", dbg.LOGGER_NAME]
    saved = {n: (logging.getLogger(n).level, list(logging.getLogger(n).handlers),
                 logging.getLogger(n).propagate) for n in names}
    yield
    for name, (level, handlers, propagate) in saved.items():
        logger = logging.getLogger(name)
        logger.setLevel(level)
        logger.handlers[:] = handlers
        logger.propagate = propagate


def test_log_config_applies_and_filters_on_the_way_out(restore_logging, capsys):
    logging.config.dictConfig(dbg.build_log_config())

    logging.getLogger("sse_starlette.sse").debug("chunk: %s", f'data: {{"acnt_no":"{ACCOUNT_NO}"}}'.encode())
    logging.getLogger("mcp.server.streamable_http").debug("Closing SSE writer")
    logging.getLogger("uvicorn.error").debug("appkey=%s", APP_KEY)
    logging.getLogger(dbg.LOGGER_NAME).info("mcp_http POST sid=9bec7b3c rid=3")

    err = capsys.readouterr().err
    assert "mcp.server.streamable_http: Closing SSE writer" in err
    assert "kiwoom.mcp.debug: mcp_http POST sid=9bec7b3c rid=3" in err
    assert "appkey=<redacted>" in err
    assert ACCOUNT_NO not in err and APP_KEY not in err
    assert "Z DEBUG" in err  # UTC timestamp


# ---------------------------------------------------------------------------
# envelope parsing


def test_envelope_of_a_tool_call():
    env = dbg.parse_client_message(json.dumps({
        "jsonrpc": "2.0", "id": 3, "method": "tools/call",
        "params": {"name": "get_account_evaluation", "arguments": {"acnt": ACCOUNT_NO}},
    }).encode())
    assert (env.kind, env.rpc_id, env.key, env.method, env.tool) == (
        "request", "3", "3", "tools/call", "get_account_evaluation")


@pytest.mark.parametrize("body,kind,label", [
    (b"", "empty", "-"),
    (b"{nope", "invalid", "invalid"),
    (b'[{"jsonrpc":"2.0","id":1,"method":"ping"}]', "batch", "<batch of 1>"),
    (b'{"jsonrpc":"2.0","method":"notifications/initialized"}', "notification", "notifications/initialized"),
    (b'{"jsonrpc":"2.0","id":4,"result":{}}', "response", "response"),
])
def test_envelope_kinds(body, kind, label):
    env = dbg.parse_client_message(body)
    assert env.kind == kind and env.label == label


def test_client_supplied_names_and_ids_are_sanitised():
    env = dbg.parse_client_message(json.dumps({
        "jsonrpc": "2.0", "id": "x" * 100, "method": "tools/call",
        "params": {"name": f"acnt {ACCOUNT_NO} 잔고"},
    }).encode())
    assert env.rpc_id == "<str len=100>"
    assert env.tool == "<str>"
    assert dbg.short_session(SID) == "9bec7b3c"


# ---------------------------------------------------------------------------
# HTTP middleware against fake ASGI apps


def _scope(path="/mcp", method="POST", sid=SID):
    headers = [(b"content-type", b"application/json")]
    if sid:
        headers.append((b"mcp-session-id", sid.encode()))
    return {"type": "http", "method": method, "path": path, "headers": headers}


def _call(rid=3, tool="get_account_evaluation"):
    return json.dumps({"jsonrpc": "2.0", "id": rid, "method": "tools/call",
                       "params": {"name": tool, "arguments": {"acnt": ACCOUNT_NO}}}).encode()


def _sse(message):
    return f"event: message\r\ndata: {json.dumps(message)}\r\n\r\n".encode()


def _result(rid, is_error=False):
    return {"jsonrpc": "2.0", "id": rid, "result": {
        "content": [{"type": "text", "text": json.dumps({"acnt_no": ACCOUNT_NO, "tot": BALANCE})}],
        "isError": is_error}}


SSE_START = {"type": "http.response.start", "status": 200,
             "headers": [(b"content-type", b"text/event-stream"), (b"mcp-session-id", SID.encode())]}


async def _read_all(receive):
    body = b""
    while True:
        message = await receive()
        body += message.get("body", b"")
        if not message.get("more_body"):
            return body


def _sse_app(*chunks, finish=True):
    async def app(scope, receive, send):
        await _read_all(receive)
        await send(SSE_START)
        for chunk in chunks:
            await send({"type": "http.response.body", "body": chunk, "more_body": True})
        if finish:
            await send({"type": "http.response.body", "body": b"", "more_body": False})
    return app


def _client(body, *, disconnect_after_body=False):
    queue = [{"type": "http.request", "body": body, "more_body": False}]

    async def receive():
        if queue:
            return queue.pop(0)
        if disconnect_after_body:
            return {"type": "http.disconnect"}
        await asyncio.sleep(3600)

    sent = []

    async def send(message):
        sent.append(message)

    return receive, send, sent


def _run(middleware, scope, body, **kwargs):
    receive, send, sent = _client(body, **kwargs)
    asyncio.run(middleware(scope, receive, send))
    return sent


def _summaries(caplog):
    return [r for r in caplog.records if r.name == dbg.LOGGER_NAME and r.getMessage().startswith("mcp_http POST")]


@pytest.fixture
def debug_caplog(caplog):
    caplog.set_level(logging.DEBUG, logger=dbg.LOGGER_NAME)
    return caplog


def _all_text(caplog):
    return "\n".join(r.getMessage() for r in caplog.records if r.name == dbg.LOGGER_NAME)


def test_normal_tool_call_is_one_info_line_with_metadata_only(debug_caplog):
    seen_body = {}

    async def app(scope, receive, send):
        seen_body["body"] = await _read_all(receive)
        await _sse_app(_sse(_result(3)))(scope, _replay(seen_body["body"]), send)

    sent = _run(dbg.McpHttpLogMiddleware(app), _scope(), _call())

    assert seen_body["body"] == _call()  # the app gets the exact body
    assert sent[0] is SSE_START and len(sent) == 3
    [line] = _summaries(debug_caplog)
    text = line.getMessage()
    assert line.levelno == logging.INFO
    for part in ("sid=9bec7b3c", "rid=3", "method=tools/call", "tool=get_account_evaluation",
                 "status=200", "type=sse", "events=1", "pings=0", "rpc=result", "tool_error=no",
                 "end=complete", "dur_ms=", "first_byte_ms=", "inflight=1"):
        assert part in text
    assert "problem=" not in text
    assert ACCOUNT_NO not in _all_text(debug_caplog) and BALANCE not in _all_text(debug_caplog)


def _replay(body):
    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}
    return receive


def test_empty_200_is_a_warning(debug_caplog):
    _run(dbg.McpHttpLogMiddleware(_sse_app()), _scope(), _call())
    [line] = _summaries(debug_caplog)
    assert line.levelno == logging.WARNING
    text = line.getMessage()
    assert "status=200" in text and "bytes=0" in text and "rpc=none" in text
    assert "end=complete" in text and "problem=no_rpc_response" in text


def test_only_pings_is_a_warning(debug_caplog):
    _run(dbg.McpHttpLogMiddleware(_sse_app(b": ping - 2026-12-04 06:41:28\r\n\r\n")), _scope(), _call())
    text = _summaries(debug_caplog)[0].getMessage()
    assert "events=0 pings=1" in text and "problem=no_rpc_response" in text


def test_client_disconnect_before_the_response(debug_caplog):
    async def app(scope, receive, send):
        await _read_all(receive)
        await send(SSE_START)
        message = await receive()  # what sse_starlette's disconnect listener does
        assert message["type"] == "http.disconnect"

    _run(dbg.McpHttpLogMiddleware(app), _scope(), _call(), disconnect_after_body=True)
    text = _summaries(debug_caplog)[0].getMessage()
    assert "end=client_gone" in text and "client_gone_ms=" in text
    assert "problem=client_gone,no_rpc_response" in text


def test_closing_a_standalone_get_stream_is_not_a_problem(debug_caplog):
    async def app(scope, receive, send):
        await send(SSE_START)
        while (await receive())["type"] != "http.disconnect":
            pass

    _run(dbg.McpHttpLogMiddleware(app), _scope(method="GET"), b"", disconnect_after_body=True)
    [line] = [r for r in debug_caplog.records if r.getMessage().startswith("mcp_http GET")]
    assert line.levelno == logging.INFO
    assert "end=client_gone" in line.getMessage() and "problem=" not in line.getMessage()


def test_disconnect_after_a_complete_response_is_not_the_client_leaving(debug_caplog):
    async def app(scope, receive, send):
        await _sse_app(_sse(_result(3)))(scope, receive, send)
        await receive()  # uvicorn answers http.disconnect once the response is done

    _run(dbg.McpHttpLogMiddleware(app), _scope(), _call(), disconnect_after_body=True)
    text = _summaries(debug_caplog)[0].getMessage()
    assert "end=complete" in text and "client_gone" not in text


@pytest.mark.parametrize("exc,end", [(RuntimeError("acnt " + ACCOUNT_NO), "end=exception exc=RuntimeError"),
                                     (asyncio.CancelledError(), "end=cancelled")])
def test_exception_or_cancel_is_logged_and_re_raised(debug_caplog, exc, end):
    async def app(scope, receive, send):
        await _read_all(receive)
        await send(SSE_START)
        raise exc

    with pytest.raises(type(exc)):
        _run(dbg.McpHttpLogMiddleware(app), _scope(), _call())
    line = _summaries(debug_caplog)[0]
    assert line.levelno == logging.WARNING and end in line.getMessage()
    assert ACCOUNT_NO not in _all_text(debug_caplog)


def test_response_for_another_id_is_flagged(debug_caplog):
    _run(dbg.McpHttpLogMiddleware(_sse_app(_sse(_result(3)))), _scope(), _call(rid=4))
    text = _summaries(debug_caplog)[0].getMessage()
    assert "rpc=none" in text and "foreign_ids=3" in text
    assert "no_rpc_response,foreign_rpc_response" in text


MISSING_SESSION = b'{"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Bad Request: Missing session ID"}}'


def _json_error_app(status, body):
    async def app(scope, receive, send):
        await _read_all(receive)
        await send({"type": "http.response.start", "status": status,
                    "headers": [(b"content-type", b"application/json"), (b"mcp-session-id", SID.encode())]})
        await send({"type": "http.response.body", "body": body})
    return app


def test_sessionless_get_400_is_not_a_crossed_response(debug_caplog):
    # what the SDK answers a standalone GET that carries no mcp-session-id (95 bytes, id null)
    assert len(MISSING_SESSION) == 95
    _run(dbg.McpHttpLogMiddleware(_json_error_app(400, MISSING_SESSION)), _scope(method="GET", sid=None), b"")
    [line] = [r for r in debug_caplog.records if r.getMessage().startswith("mcp_http GET")]
    text = line.getMessage()
    assert "status=400" in text and "type=json" in text and "bytes=95" in text
    assert "unmatched_error=-32600" in text
    assert "foreign" not in text and "problem=" not in text
    assert line.levelno == logging.INFO


def test_id_null_error_on_a_request_is_unmatched_not_foreign(debug_caplog):
    # e.g. a tools/call on an expired session: the server answers before it reads the request id
    expired = b'{"jsonrpc":"2.0","id":null,"error":{"code":-32600,"message":"Not Found: Invalid or expired session ID"}}'
    _run(dbg.McpHttpLogMiddleware(_json_error_app(404, expired)), _scope(), _call(rid=3))
    text = _summaries(debug_caplog)[0].getMessage()
    assert "status=404" in text and "rpc=none" in text and "unmatched_error=-32600" in text
    assert "foreign" not in text


def test_id_null_error_is_not_taken_for_a_request_whose_id_is_the_string_none(debug_caplog):
    body = json.dumps({"jsonrpc": "2.0", "id": "None", "method": "tools/list"}).encode()
    _run(dbg.McpHttpLogMiddleware(_json_error_app(400, MISSING_SESSION)), _scope(), body)
    text = _summaries(debug_caplog)[0].getMessage()
    assert "rpc=none" in text and "unmatched_error=-32600" in text and "rpc_error_code" not in text


def test_a_real_id_on_a_standalone_get_stream_is_still_foreign(debug_caplog):
    _run(dbg.McpHttpLogMiddleware(_sse_app(_sse(_result(3)))), _scope(method="GET"), b"")
    [line] = [r for r in debug_caplog.records if r.getMessage().startswith("mcp_http GET")]
    assert "foreign_ids=3" in line.getMessage() and "problem=foreign_rpc_response" in line.getMessage()


def test_tool_error_and_rpc_error_are_reported(debug_caplog):
    error = {"jsonrpc": "2.0", "id": 5, "error": {"code": -32800, "message": f"acnt {ACCOUNT_NO}"}}
    middleware = dbg.McpHttpLogMiddleware(_sse_app(_sse(_result(3, is_error=True))))
    _run(middleware, _scope(), _call(rid=3))
    _run(dbg.McpHttpLogMiddleware(_sse_app(_sse(error))), _scope(), _call(rid=5))
    first, second = (r.getMessage() for r in _summaries(debug_caplog))
    assert "rpc=result tool_error=yes" in first
    assert "rpc=error rpc_error_code=-32800" in second
    assert ACCOUNT_NO not in _all_text(debug_caplog)


def test_json_response_mode(debug_caplog):
    async def app(scope, receive, send):
        await _read_all(receive)
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": json.dumps(_result(7)).encode()})

    _run(dbg.McpHttpLogMiddleware(app), _scope(), _call(rid=7))
    text = _summaries(debug_caplog)[0].getMessage()
    assert "type=json" in text and "rpc=result" in text and "events=" not in text


def test_notification_is_plain_info(debug_caplog):
    async def app(scope, receive, send):
        await _read_all(receive)
        await send({"type": "http.response.start", "status": 202,
                    "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": b""})

    _run(dbg.McpHttpLogMiddleware(app), _scope(),
         b'{"jsonrpc":"2.0","method":"notifications/initialized"}')
    line = _summaries(debug_caplog)[0]
    assert line.levelno == logging.INFO
    assert "method=notifications/initialized" in line.getMessage() and "rpc=" not in line.getMessage()


def test_other_paths_pass_through_unlogged(debug_caplog):
    calls = []

    async def app(scope, receive, send):
        calls.append(scope["path"])

    _run(dbg.McpHttpLogMiddleware(app), _scope(path="/api/dashboard", method="GET"), b"")
    assert calls == ["/api/dashboard"]
    assert not [r for r in debug_caplog.records if r.name == dbg.LOGGER_NAME]


def test_duplicate_in_flight_id_in_one_session_is_warned_at_once(debug_caplog):
    gate = asyncio.Event()

    async def app(scope, receive, send):
        await _read_all(receive)
        await send(SSE_START)
        await gate.wait()
        await send({"type": "http.response.body", "body": b"", "more_body": False})

    async def scenario():
        middleware = dbg.McpHttpLogMiddleware(app)

        def request(scope, body):
            receive, send, _ = _client(body)
            return asyncio.create_task(middleware(scope, receive, send))

        tasks = [
            request(_scope(), _call(rid=3, tool="get_order_ledger")),
            request(_scope(), _call(rid=3, tool="get_account_evaluation")),
            request(_scope(), _call(rid=4, tool="get_unexecuted_orders")),  # other id
            request(_scope(sid="f" * 32), _call(rid=3, tool="get_execution_info")),  # other session
        ]
        await asyncio.sleep(0.01)
        warnings = [r.getMessage() for r in debug_caplog.records if "duplicate in-flight" in r.getMessage()]
        gate.set()
        await asyncio.gather(*tasks)
        return middleware, warnings

    middleware, warnings = asyncio.run(scenario())
    assert len(warnings) == 1
    assert "rid=3 method=tools/call tool=get_account_evaluation" in warnings[0]
    assert "other_tool=get_order_ledger" in warnings[0] and "inflight=2" in warnings[0]
    assert middleware._in_flight == {}
    flagged = [r.getMessage() for r in _summaries(debug_caplog) if "duplicate_id" in r.getMessage()]
    assert len(flagged) == 1 and "tool=get_account_evaluation" in flagged[0]


# ---------------------------------------------------------------------------
# against the real FastMCP streamable HTTP app


def test_real_fastmcp_request_leaves_http_and_handler_lines(debug_caplog):
    from fastmcp import FastMCP
    from starlette.middleware import Middleware
    from starlette.testclient import TestClient

    server = FastMCP("debug-log-test")

    @server.tool
    def get_account_evaluation() -> dict:
        return {"acnt_no": ACCOUNT_NO, "tot_evlt_amt": BALANCE}

    server.add_middleware(dbg.make_handler_middleware())
    app = server.http_app(path="/mcp", transport="streamable-http",
                          middleware=[Middleware(dbg.McpHttpLogMiddleware, path="/mcp")])
    headers = {"content-type": "application/json", "accept": "application/json, text/event-stream"}

    with TestClient(app, base_url="http://localhost") as client:
        init = client.post("/mcp", headers=headers, json={
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {},
                       "clientInfo": {"name": "test", "version": "1"}}})
        assert init.status_code == 200
        session = init.headers["mcp-session-id"]
        headers.update({"mcp-session-id": session, "mcp-protocol-version": "2025-06-18"})
        client.post("/mcp", headers=headers, json={"jsonrpc": "2.0", "method": "notifications/initialized"})
        call = client.post("/mcp", headers=headers, json={
            "jsonrpc": "2.0", "id": 2, "method": "tools/call",
            "params": {"name": "get_account_evaluation", "arguments": {}}})
        assert ACCOUNT_NO in call.text  # the client still gets the data

    short = session[:8]
    lines = [r.getMessage() for r in debug_caplog.records if r.name == dbg.LOGGER_NAME]
    [http] = [m for m in lines if m.startswith("mcp_http POST") and "rid=2" in m]
    assert f"sid={short}" in http and "tool=get_account_evaluation" in http
    assert "rpc=result" in http and "end=complete" in http and "problem=" not in http
    [handler] = [m for m in lines if m.startswith("mcp_handler") and "rid=2" in m]
    assert f"sid={short}" in handler and "outcome=ok" in handler
    assert any(m.startswith("mcp_http POST") and f"sid={short} rid=1 method=initialize" in m for m in lines)
    assert ACCOUNT_NO not in "\n".join(lines) and BALANCE not in "\n".join(lines)
