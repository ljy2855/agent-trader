"""Smoke-test a freshly built image before anything is pushed or deployed.

Runs inside the image with no network and dummy broker keys:
``docker run --rm --network none -v <this file>:/smoke.py:ro <image> python /smoke.py``.
The deployments use Recreate, so an image that cannot start would take the
service down until a rollback; this catches import errors, a broken CLI and a
changed MCP tool surface first.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys

APP = os.environ.get("SMOKE_APP_DIR", "/app")
sys.path.insert(0, APP)
os.chdir(APP)
os.environ.update(KIWOOM_APPKEY="dummy", KIWOOM_SECRETKEY="dummy", KIWOOM_USE_MOCK="false")

READ_TOOLS = {
    "get_account_current_status", "get_account_evaluation", "get_order_execution_status",
    "get_market_snapshot", "get_unexecuted_orders", "get_stock_quote",
    "get_stock_daily_bars", "get_order_ledger",
}
ORDER_TOOLS = {
    "place_stock_buy_order", "place_stock_sell_order", "modify_stock_order", "cancel_stock_order",
}


def run(*cmd: str) -> None:
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if result.returncode != 0:
        sys.exit(f"FAIL {' '.join(cmd)} exited {result.returncode}:\n{result.stderr[-2000:]}")
    print(f"ok   {' '.join(cmd)}")


async def tool_names() -> set[str]:
    from fastmcp import Client

    from src import mcp_server

    server = mcp_server.create_mcp_server()
    try:
        async with Client(server.mcp) as client:
            return {tool.name for tool in await client.list_tools()}
    finally:
        await server.close()


def main() -> None:
    run(sys.executable, "main_watcher.py", "--help")
    run(sys.executable, "automation/watcher_health_check.py", "--help")
    # The Multica CronJobs share automation/multica_auth.py; a missing module
    # would only show at 08:40. The digest has no --help, so import it.
    run(sys.executable, "automation/forward_autopilot_brief.py", "--help")
    run(sys.executable, "automation/autopilot_calendar_gate.py", "--help")
    run(sys.executable, "-c", "import sys; sys.path.insert(0, 'automation'); import daily_ops_digest")
    run(os.environ.get("MULTICA_BIN", "/usr/local/bin/multica"), "--version")
    for module in ("main_http", "main_watcher", "src.dashboard", "src.agent_overview"):
        run(sys.executable, "-c", f"import {module}")
    names = asyncio.run(tool_names())
    missing, exposed = READ_TOOLS - names, ORDER_TOOLS & names
    if missing or exposed:
        sys.exit(f"FAIL MCP tools: missing {sorted(missing)}, order tools exposed {sorted(exposed)}")
    print(f"ok   MCP lists {len(names)} tools, no order tools")


if __name__ == "__main__":
    main()
