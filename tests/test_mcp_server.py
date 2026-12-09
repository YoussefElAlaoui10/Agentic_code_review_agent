"""Hito 6 : serveur MCP (outil review_pr), sans réseau."""

from __future__ import annotations

from pathlib import Path

import pytest

from reviewer import mcp_server
from reviewer.fetch import LocalSource


@pytest.fixture
def local_pr(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.py").write_text("x = 1 / 0\n", encoding="utf-8")
    diff = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x = 1\n+x = 1 / 0\n"
    (tmp_path / "c.diff").write_text(diff, encoding="utf-8")
    monkeypatch.setenv("LLM_PROVIDER", "mock")
    monkeypatch.setattr(
        mcp_server, "_source_for", lambda _url: LocalSource(tmp_path / "c.diff", repo)
    )


async def test_tool_is_listed() -> None:
    tools = await mcp_server.server.list_tools()
    (tool,) = [t for t in tools if t.name == "review_pr"]
    assert set(tool.input_schema["properties"]) == {"pr_url", "min_confidence"}


async def test_review_pr_returns_structured_report(local_pr: None) -> None:
    result = await mcp_server.server.call_tool(
        "review_pr", {"pr_url": "https://github.com/o/r/pull/1", "min_confidence": 0.6}
    )
    data = result.structured_content
    assert data is not None
    assert [f["title"] for f in data["findings"]] == ["Division par zéro"]
    assert data["min_confidence"] == 0.6


async def test_review_pr_direct_call(local_pr: None) -> None:
    report = await mcp_server.review_pr("o/r#1", min_confidence=0.95)
    assert report.findings == [] and report.dropped
