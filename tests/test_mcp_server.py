"""MCP server tests: schema, tool behaviour, and failure as data not crashes."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from reviewer.mcp_server import review_pr, reviewer_status, server

from .conftest import pr_files_payload, pr_meta_payload

API = "https://api.github.com"


@pytest.fixture(autouse=True)
def _offline(monkeypatch, tmp_path):
    """No credentials, private cache: the fake client, never the network."""
    for var in ("REVIEWER_PROVIDER", "REVIEWER_ENDPOINTS", "REVIEWER_BASE_URL",
                "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "REVIEWER_MODEL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("REVIEWER_CACHE_DIR", str(tmp_path / "cache"))


def _routes(respx_mock) -> None:
    respx_mock.get(f"{API}/repos/dask/dask/pulls/12224").mock(
        return_value=httpx.Response(200, json=pr_meta_payload()))
    respx_mock.get(url__startswith=f"{API}/repos/dask/dask/pulls/12224/files").mock(
        return_value=httpx.Response(200, json=pr_files_payload()))
    respx_mock.get(url__startswith=f"{API}/repos/dask/dask/contents/").mock(
        return_value=httpx.Response(404, json={}))


class TestToolSchema:
    async def test_review_pr_matches_the_brief_signature(self, respx_mock) -> None:
        tools = {t.name: t for t in await server.list_tools()}
        assert "review_pr" in tools
        schema = tools["review_pr"].input_schema
        assert schema["required"] == ["pr_url"]
        assert schema["properties"]["min_confidence"]["default"] == 0.6

    async def test_confidence_is_bounded_in_the_schema(self, respx_mock) -> None:
        tools = {t.name: t for t in await server.list_tools()}
        spec = tools["review_pr"].input_schema["properties"]["min_confidence"]
        assert spec["minimum"] == 0.0
        assert spec["maximum"] == 1.0

    async def test_no_tool_can_write_to_github(self, respx_mock) -> None:
        """An MCP tool runs without a human approving each call."""
        names = {t.name for t in await server.list_tools()}
        assert names == {"review_pr", "reviewer_status"}
        for tool in await server.list_tools():
            text = f"{tool.name} {tool.description or ''}".lower()
            assert "post" not in text or "never post" in text or "read-only" in text

    async def test_descriptions_state_the_read_only_contract(self, respx_mock) -> None:
        tools = {t.name: t for t in await server.list_tools()}
        assert "never post" in (tools["review_pr"].description or "").lower()


class TestStatusTool:
    async def test_reports_the_resolved_provider_without_secrets(self, respx_mock) -> None:
        result = await reviewer_status()
        assert result["ok"] is True
        assert result["provider"] == "fake"
        assert result["posts_to_github"] is False
        assert result["github_token_present"] is False
        blob = json.dumps(result)
        assert "sk-" not in blob and "ghp_" not in blob

    async def test_warns_when_no_model_is_configured(self, respx_mock) -> None:
        result = await reviewer_status()
        assert "not be a real review" in result["note"]

    async def test_reports_a_configured_provider(self, respx_mock, monkeypatch) -> None:
        monkeypatch.setenv("REVIEWER_ENDPOINTS", "http://ep1:8000")
        monkeypatch.setenv("REVIEWER_MODEL", "gemma-4-26b-a4b")
        result = await reviewer_status()
        assert result["provider"] == "course"
        assert result["model"] == "gemma-4-26b-a4b"
        assert "read-only" in result["note"]


class TestReviewTool:
    async def test_returns_a_report_and_markdown(self, respx_mock) -> None:
        _routes(respx_mock)
        result = await review_pr("https://github.com/dask/dask/pull/12224")
        assert result["ok"] is True
        assert result["pr_url"].endswith("/pull/12224")
        assert "# Code review" in result["markdown"]
        assert "stats" in result and "timings" in result
        assert isinstance(result["findings"], list)

    async def test_short_form_target_is_accepted(self, respx_mock) -> None:
        _routes(respx_mock)
        result = await review_pr("dask/dask#12224")
        assert result["ok"] is True

    async def test_offline_result_is_labelled_as_not_a_review(self, respx_mock) -> None:
        _routes(respx_mock)
        result = await review_pr("dask/dask#12224")
        assert result["provider"] == "fake"
        assert "not a real review" in result["warning"]

    async def test_min_confidence_is_recorded(self, respx_mock) -> None:
        _routes(respx_mock)
        result = await review_pr("dask/dask#12224", min_confidence=0.9)
        assert result["min_confidence"] == 0.9

    async def test_concurrency_reaches_the_timings(self, respx_mock) -> None:
        _routes(respx_mock)
        result = await review_pr("dask/dask#12224", concurrency=4)
        assert result["timings"]["concurrency"] == 4

    async def test_structured_output_round_trips_through_the_model(self, respx_mock) -> None:
        _routes(respx_mock)
        from reviewer.models import ReviewReport
        result = await review_pr("dask/dask#12224")
        payload = {k: v for k, v in result.items()
                   if k not in {"ok", "markdown", "provider", "warning"}}
        assert ReviewReport.model_validate(payload).pr_url.endswith("/pull/12224")


class TestFailureIsData:
    async def test_invalid_target_returns_an_error_payload(self, respx_mock) -> None:
        """Raising would surface as a transport error the agent cannot act on."""
        result = await review_pr("not a pull request")
        assert result["ok"] is False
        assert result["error"] == "invalid_target"
        assert "cannot parse" in result["message"]
        assert result["findings"] == []
    async def test_missing_pr_returns_an_error_payload(self, respx_mock) -> None:
        respx_mock.get(f"{API}/repos/x/y/pulls/1").mock(
            return_value=httpx.Response(404, json={}))
        result = await review_pr("x/y#1")
        assert result["ok"] is False
        assert result["error"] == "fetch_failed"
        assert "404" in result["message"]
    async def test_nothing_reviewable_is_a_success_with_a_note(self, respx_mock) -> None:
        respx_mock.get(f"{API}/repos/x/y/pulls/1").mock(
            return_value=httpx.Response(200, json=pr_meta_payload()))
        respx_mock.get(url__startswith=f"{API}/repos/x/y/pulls/1/files").mock(
            return_value=httpx.Response(200, json=[
                {"filename": "uv.lock", "status": "modified", "additions": 1,
                 "deletions": 1, "patch": "@@ -1 +1 @@\n-a\n+b"}]))
        result = await review_pr("x/y#1")
        assert result["ok"] is True
        assert result["findings"] == []
        assert result["note"] == "no reviewable file"
    async def test_rate_limit_is_explained(self, respx_mock) -> None:
        respx_mock.get(f"{API}/repos/x/y/pulls/1").mock(
            return_value=httpx.Response(403, text="API rate limit exceeded"))
        result = await review_pr("x/y#1")
        assert result["ok"] is False
        assert "GITHUB_TOKEN" in result["message"]


class TestThroughTheServerDispatcher:
    async def test_call_tool_returns_structured_content(self, respx_mock) -> None:
        _routes(respx_mock)
        result = await server.call_tool(
            "review_pr", {"pr_url": "dask/dask#12224", "min_confidence": 0.6})
        payload: Any = result.structured_content
        assert payload is not None
        assert payload["ok"] is True
        assert payload["pr_url"].endswith("/pull/12224")

    async def test_unknown_tool_is_rejected(self, respx_mock) -> None:
        """The SDK raises for an unknown tool rather than returning a result."""
        from mcp.server.mcpserver.exceptions import ToolError
        with pytest.raises(ToolError):
            await server.call_tool("delete_everything", {})

    async def test_missing_required_argument_is_rejected(self, respx_mock) -> None:
        from mcp.server.mcpserver.exceptions import ToolError
        with pytest.raises(ToolError):
            await server.call_tool("review_pr", {})

    async def test_out_of_range_confidence_is_rejected_by_the_schema(
            self, respx_mock) -> None:
        """Validation happens before our code runs, so no review is performed."""
        from mcp.server.mcpserver.exceptions import ToolError
        with pytest.raises(ToolError):
            await server.call_tool(
                "review_pr", {"pr_url": "dask/dask#12224", "min_confidence": 5.0})
