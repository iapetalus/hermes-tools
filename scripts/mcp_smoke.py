#!/usr/bin/env python3
"""Smoke-test the stdio MCP server with the official MCP client.

Run from the project root:

    python scripts/mcp_smoke.py --settings /ABSOLUTE/PATH/settings.toml

The script initializes a client session, lists the tools, and calls
``get_briefing``, ``get_quote`` (AAPL) and ``get_risk_status``.  It exits 0
only when all three calls report ``isError`` as false.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

_TOOL_CALLS = (
    ("get_briefing", {}),
    ("get_quote", {"symbol": "AAPL"}),
    ("get_risk_status", {}),
)


def _result_text(result: Any) -> str:
    parts: list[str] = []
    for item in getattr(result, "content", None) or []:
        if isinstance(item, dict):
            text = item.get("text")
        else:
            text = getattr(item, "text", None)
        if text is not None:
            parts.append(str(text))
    return "".join(parts)


def _is_error(result: Any) -> bool:
    """Read the flag from either SDK generation (is_error or isError)."""
    missing = object()
    value = getattr(result, "is_error", missing)
    if value is missing:
        value = getattr(result, "isError", True)
    return bool(value)


async def _run(settings_path: Path) -> bool:
    from mcp import ClientSession, StdioServerParameters, stdio_client

    env = os.environ.copy()
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = (
        str(PROJECT_ROOT)
        + (os.pathsep + existing if existing else "")
    )
    params = StdioServerParameters(
        command=sys.executable,
        args=[
            "-m",
            "agent_tools.mcp_server",
            "--settings",
            str(settings_path),
        ],
        cwd=str(PROJECT_ROOT),
        env=env,
    )

    async with stdio_client(params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()

            listed = await session.list_tools()
            print("tools:")
            for tool in listed.tools:
                print(f"  {tool.name}")

            all_ok = True
            for name, arguments in _TOOL_CALLS:
                result = await session.call_tool(name, arguments)
                is_error = _is_error(result)
                all_ok = all_ok and not is_error
                print(f"\n{name}:")
                print(f"  isError={is_error}")
                print(f"  text={_result_text(result)[:400]}")
            return all_ok


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Smoke-test the stdio MCP server with the official client."
    )
    parser.add_argument("--settings", required=True, help="Path to settings.toml")
    args = parser.parse_args(argv)
    settings_path = Path(args.settings).expanduser().resolve()

    try:
        import anyio
        import mcp  # noqa: F401
    except ImportError:
        print(
            "the optional 'mcp' package is not installed; install it with "
            'pip install "mcp==2.3.0"',
            file=sys.stderr,
        )
        return 1

    try:
        return 0 if anyio.run(_run, settings_path) else 1
    except Exception as exc:
        print(
            f"MCP smoke test failed: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
