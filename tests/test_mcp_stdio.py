"""End-to-end stdio handshake against the MCP server, as an editor would do.

Spawns the real `reviewer-mcp` process and speaks MCP to it with the official
client. No network: the server resolves to the offline fake model and the tool
called here (`reviewer_status`) touches neither GitHub nor a model.

Marked `subprocess` and excluded from the default run, because spawning an
interpreter is an order of magnitude slower than the rest of the suite:

    pytest -m subprocess
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.subprocess

try:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
except ImportError:  # pragma: no cover - older SDK layout
    pytest.skip("MCP client transport unavailable", allow_module_level=True)

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _server_command() -> tuple[str, list[str]]:
    """Prefer the installed console script; fall back to `python -m`."""
    script = shutil.which("reviewer-mcp") or str(
        Path(sys.executable).parent / "reviewer-mcp")
    if Path(script).exists():
        return script, []
    return sys.executable, ["-m", "reviewer.mcp_server"]


@pytest.fixture
def server_env(tmp_path: Path) -> dict[str, str]:
    env = dict(os.environ)
    for var in ("REVIEWER_PROVIDER", "REVIEWER_ENDPOINTS", "REVIEWER_BASE_URL",
                "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GITHUB_TOKEN"):
        env.pop(var, None)
    env["REVIEWER_CACHE_DIR"] = str(tmp_path / "cache")
    env["PYTHONPATH"] = str(PROJECT_ROOT / "src")
    return env


async def test_editor_can_initialise_and_list_tools(server_env: dict[str, str]) -> None:
    command, args = _server_command()
    params = StdioServerParameters(command=command, args=args, env=server_env)

    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        init = await session.initialize()
        assert init.server_info.name == "reviewer"

        listing = await session.list_tools()
        names = {tool.name for tool in listing.tools}
        assert names == {"review_pr", "reviewer_status"}

        review_tool = next(t for t in listing.tools if t.name == "review_pr")
        schema = review_tool.input_schema
        assert schema["required"] == ["pr_url"]
        assert schema["properties"]["min_confidence"]["default"] == 0.6

        result = await session.call_tool("reviewer_status", {})
        assert not result.is_error
        payload = result.structured_content
        assert payload is not None
        assert payload["posts_to_github"] is False
        assert payload["provider"] == "fake"


async def test_stdout_carries_only_protocol(server_env: dict[str, str]) -> None:
    """A stray print on stdout would corrupt the JSON-RPC stream.

    Logging is configured to stderr for exactly this reason; this test fails if
    anything ever writes to stdout outside the protocol.
    """
    command, args = _server_command()
    server_env["REVIEWER_LOG_LEVEL"] = "DEBUG"
    params = StdioServerParameters(command=command, args=args, env=server_env)

    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        result = await session.call_tool("reviewer_status", {})
        assert not result.is_error
