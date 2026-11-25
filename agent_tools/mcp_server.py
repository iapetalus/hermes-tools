"""Optional stdio MCP adapter for the agent toolbox.

The official ``mcp`` package is imported only when the CLI starts, so this
module remains importable in installations that do not have the optional SDK.
"""

from __future__ import annotations

import argparse
import inspect
import json
import logging
import sys
from contextlib import redirect_stdout
from datetime import datetime, timedelta
from importlib.metadata import version as installed_version
from pathlib import Path
from typing import Any

from .harness import Harness

logger = logging.getLogger(__name__)


def list_tools_payload(harness: Harness) -> list[dict[str, Any]]:
    """Return the registry allowlist in MCP tool form."""
    return harness.registry.to_mcp_tools()


def call_tool_payload(
    harness: Harness, name: str, arguments: dict[str, Any] | None
) -> dict[str, Any]:
    """Call one tool and wrap its compact JSON for MCP."""
    with redirect_stdout(sys.stderr):
        now = harness._now()
        idle = timedelta(
            minutes=int(harness.settings.idle_minutes_for_new_session)
        )
        last = getattr(harness, "_mcp_last_call_at", None)
        if last is None or now - last > idle:
            harness.start_session()
        harness._mcp_last_call_at = now

        result = harness.registry.call(name, arguments or {})
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(
                    result, ensure_ascii=False, separators=(",", ":")
                ),
            }
        ],
        "isError": result.get("ok") is False,
    }


def _make_server(harness: Harness) -> Any:
    from mcp import types
    from mcp.server import Server

    async def on_list_tools(
        ctx: Any, params: Any
    ) -> Any:
        return types.ListToolsResult(
            tools=[types.Tool(**item) for item in list_tools_payload(harness)]
        )

    async def on_call_tool(ctx: Any, params: Any) -> Any:
        payload = call_tool_payload(
            harness, params.name, params.arguments or {}
        )
        return types.CallToolResult(
            content=[
                types.TextContent(type="text", text=item["text"])
                for item in payload["content"]
            ],
            isError=payload["isError"],
        )

    return Server(
        "swingbot",
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
    )


def _configure_logging(data_dir: Path) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    for handler in list(root.handlers):
        if getattr(handler, "_swingbot_mcp", False):
            root.removeHandler(handler)
            handler.close()

    formatter = logging.Formatter(
        "%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    file_handler = logging.FileHandler(
        data_dir / "mcp_server.log", encoding="utf-8"
    )
    file_handler.setFormatter(formatter)
    file_handler._swingbot_mcp = True  # type: ignore[attr-defined]
    root.addHandler(file_handler)
    stream_handler = logging.StreamHandler(sys.stderr)
    stream_handler.setFormatter(formatter)
    stream_handler._swingbot_mcp = True  # type: ignore[attr-defined]
    root.addHandler(stream_handler)


def _mcp_version() -> str:
    try:
        return installed_version("mcp")
    except Exception:
        return "unknown"


def _has_v2_server_api(server_class: Any) -> bool:
    try:
        return "on_call_tool" in inspect.signature(server_class.__init__).parameters
    except (TypeError, ValueError):
        return False


def _basic_logging() -> None:
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run the paper-trading MCP server.")
    parser.add_argument("--settings", required=True, help="Path to settings.toml")
    args = parser.parse_args(argv)

    try:
        import mcp  # noqa: F401
        import anyio
        from mcp.server import Server
        from mcp.server.stdio import stdio_server
    except ImportError:
        _basic_logging()
        logger.error("the optional 'mcp' package is not installed")
        return 1

    if not _has_v2_server_api(Server):
        _basic_logging()
        logger.error(
            "needs the MCP Python SDK v2 API; installed version %s",
            _mcp_version(),
        )
        return 1

    harness: Harness | None = None
    try:
        with redirect_stdout(sys.stderr):
            harness = Harness(args.settings)
        data_dir = harness._resolve(harness.settings.audit_db).parent
        _configure_logging(data_dir)
        server = _make_server(harness)

        async def serve() -> None:
            async with stdio_server() as (read_stream, write_stream):
                await server.run(
                    read_stream,
                    write_stream,
                    server.create_initialization_options(),
                )

        anyio.run(serve)
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception:
        logger.exception("MCP server failed")
        return 1
    finally:
        if harness is not None:
            harness.close()


if __name__ == "__main__":
    raise SystemExit(main())
