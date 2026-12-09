"""Tests du serveur MCP via un vrai client MCP connecté en mémoire (GitHub et LLM simulés)."""

import json

import httpx
import pytest
import respx
from mcp import Client

import reviewer.mcp_server as srv
from reviewer.fetch import API_ROOT, GitHubClient
from reviewer.llm import LLMError
from reviewer.models import ReviewReport
from reviewer.reviewer import Reviewer

from .fakes import FakeLLM, finding, findings_json

PR_URL = "https://github.com/o/r/pull/7"
PATCH = "@@ -1,2 +1,3 @@\n def mean(total, count):\n+    return total / count\n x = 1"


def judge_reply(system: str, user: str) -> str:
    return json.dumps(
        {
            "verdicts": [
                {
                    "id": 0,
                    "keep": True,
                    "duplicate_of": None,
                    "confidence": 0.9,
                    "severity": "high",
                    "reason": "ok",
                },
                {
                    "id": 1,
                    "keep": True,
                    "duplicate_of": None,
                    "confidence": 0.55,
                    "severity": "low",
                    "reason": "douteux",
                },
            ]
        }
    )


def mock_github() -> None:
    respx.get(f"{API_ROOT}/repos/o/r/pulls/7").mock(
        return_value=httpx.Response(
            200, json={"title": "T", "body": "", "head": {"sha": "abc"}, "base": {"sha": "b"}}
        )
    )
    respx.get(f"{API_ROOT}/repos/o/r/pulls/7/files").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "filename": "pkg/core.py",
                    "status": "modified",
                    "additions": 1,
                    "deletions": 0,
                    "patch": PATCH,
                }
            ],
        )
    )
    respx.get(url__startswith=f"{API_ROOT}/repos/o/r/contents/").mock(
        return_value=httpx.Response(404)
    )


@pytest.fixture(autouse=True)
def no_disk_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(srv, "github_factory", lambda: GitHubClient(token="t"))


def use_llm(monkeypatch: pytest.MonkeyPatch, llm: FakeLLM) -> None:
    monkeypatch.setattr(srv, "backend_factory", lambda: (llm, Reviewer(llm)))


async def test_outil_expose() -> None:
    async with Client(srv.server) as client:
        tools = (await client.list_tools()).tools
    tool = next(t for t in tools if t.name == "review_pr")
    assert set(tool.input_schema["properties"]) >= {"pr_url", "min_confidence"}
    assert tool.input_schema["required"] == ["pr_url"]
    assert tool.annotations is not None and tool.annotations.read_only_hint is True
    assert tool.output_schema is not None and "findings" in tool.output_schema["properties"]


@respx.mock
async def test_review_pr_renvoie_le_rapport(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_github()
    reviewer_reply = findings_json(
        finding(line_start=2, line_end=2),
        finding(
            line_start=3,
            line_end=3,
            category="style",
            title="Nom x vague",
            justification="`x = 1` ne dit rien.",
            confidence=0.7,
        ),
    )
    use_llm(monkeypatch, FakeLLM([reviewer_reply, judge_reply]))
    async with Client(srv.server) as client:
        result = await client.call_tool("review_pr", {"pr_url": PR_URL, "min_confidence": 0.6})
    assert not result.is_error
    report = ReviewReport.model_validate(result.structured_content)
    assert report.pr_url == PR_URL
    assert [f.title for f in report.findings] == ["Division par zéro possible"]
    assert "seuil" in report.dropped[0].reason


async def test_url_invalide_signalee() -> None:
    async with Client(srv.server) as client:
        result = await client.call_tool("review_pr", {"pr_url": "pas-une-url"})
    assert result.is_error
    assert "invalide" in json.dumps([c.model_dump() for c in result.content], ensure_ascii=False)


@respx.mock
async def test_echec_total_signale(monkeypatch: pytest.MonkeyPatch) -> None:
    mock_github()
    use_llm(monkeypatch, FakeLLM([LLMError("Anthropic : aucun identifiant")]))
    async with Client(srv.server) as client:
        result = await client.call_tool("review_pr", {"pr_url": PR_URL})
    assert result.is_error
    text = json.dumps([c.model_dump() for c in result.content], ensure_ascii=False)
    assert "Tous les reviewers ont échoué" in text and "aucun identifiant" in text
