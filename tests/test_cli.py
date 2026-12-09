"""Tests de la CLI (GitHub simulé avec respx, LLM factice) et de la publication."""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from typer.testing import CliRunner

import reviewer.cli as cli
from reviewer.fetch import API_ROOT, commentable_lines
from reviewer.llm import LLMError
from reviewer.models import Finding, ReviewReport
from reviewer.report import build_review_payload
from reviewer.reviewer import Reviewer

from .fakes import FakeLLM, finding, findings_json

PR_URL = "https://github.com/o/r/pull/7"
PATCH = "@@ -1,2 +1,3 @@\n def mean(total, count):\n+    return total / count\n x = 1"
runner = CliRunner()


def judge_keep_all(system: str, user: str) -> str:
    n = user.count('"id":')
    return json.dumps(
        {
            "verdicts": [
                {
                    "id": i,
                    "keep": True,
                    "duplicate_of": None,
                    "confidence": 0.9,
                    "severity": "high",
                    "reason": "ok",
                }
                for i in range(n)
            ]
        }
    )


def mock_github() -> respx.Route:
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
    return respx.post(f"{API_ROOT}/repos/o/r/pulls/7/reviews").mock(
        return_value=httpx.Response(200, json={"html_url": f"{PR_URL}#review-1"})
    )


@pytest.fixture
def fake_llm(monkeypatch: pytest.MonkeyPatch) -> FakeLLM:
    llm = FakeLLM([findings_json(finding(line_start=2, line_end=2)), judge_keep_all])
    monkeypatch.setattr(cli, "make_backend", lambda *a, **kw: (llm, Reviewer(llm)))
    return llm


def run(tmp_path: Path, *args: str, input: str | None = None) -> Any:
    return runner.invoke(
        cli.app, [PR_URL, "--out", str(tmp_path), "--no-cache", *args], input=input
    )


def test_url_invalide() -> None:
    result = runner.invoke(cli.app, ["https://gitlab.com/x/y/-/merge_requests/1"])
    assert result.exit_code == cli.EXIT_USAGE


@respx.mock
def test_revue_complete(tmp_path: Path, fake_llm: FakeLLM) -> None:
    post = mock_github()
    result = run(tmp_path, "--concurrency", "2", "--min-confidence", "0.7")
    assert result.exit_code == 0, result.output
    assert "Review Card" in result.output and "Division par zéro possible" in result.output
    report = ReviewReport.model_validate_json((tmp_path / "review.json").read_text("utf-8"))
    assert report.timings.concurrency == 2 and len(report.findings) == 1
    assert (tmp_path / "review.md").is_file()
    assert not post.called  # rien n'est publié sans --post


@respx.mock
def test_fail_on(tmp_path: Path, fake_llm: FakeLLM) -> None:
    mock_github()
    assert run(tmp_path, "--fail-on", "high", "-q").exit_code == cli.EXIT_FINDINGS


@respx.mock
def test_tous_les_reviewers_echouent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    mock_github()
    llm = FakeLLM([LLMError("HTTP 401 identifiants invalides")])
    monkeypatch.setattr(cli, "make_backend", lambda *a, **kw: (llm, Reviewer(llm)))
    result = run(tmp_path, "-q")
    assert result.exit_code == cli.EXIT_ERROR
    assert "Tous les reviewers ont échoué" in result.output


@respx.mock
def test_post_refuse_par_defaut(tmp_path: Path, fake_llm: FakeLLM) -> None:
    post = mock_github()
    result = run(tmp_path, "--post", "-q", input="n\n")
    assert result.exit_code == 0
    assert "Publication annulée" in result.output and not post.called


@respx.mock
def test_post_confirme(tmp_path: Path, fake_llm: FakeLLM) -> None:
    post = mock_github()
    result = run(tmp_path, "--post", "--yes", "-q")
    assert result.exit_code == 0, result.output
    assert post.called and "Review publiée" in result.output
    payload = json.loads(post.calls[0].request.content)
    assert payload["commit_id"] == "abc" and payload["event"] == "COMMENT"
    assert payload["comments"][0]["path"] == "pkg/core.py"
    assert payload["comments"][0]["line"] == 2 and payload["comments"][0]["side"] == "RIGHT"


# --------------------------------------------------------------- publication


def test_lignes_commentables() -> None:
    assert commentable_lines(PATCH) == {1, 2, 3}
    assert commentable_lines("@@ -5,2 +4,1 @@\n-a\n-b\n+c") == {4}


def test_payload_inline_ou_corps() -> None:
    inline = Finding.model_validate(finding(line_start=2, line_end=3))
    outside = Finding.model_validate(finding(line_start=40, line_end=40, title="Hors diff"))
    no_line = Finding.model_validate(finding(line_start=None, line_end=None, title="Test manquant"))
    report = ReviewReport(pr_url=PR_URL, findings=[inline, outside, no_line])
    body, comments = build_review_payload(report, {"pkg/core.py": {1, 2, 3}})
    assert len(comments) == 1
    assert comments[0]["start_line"] == 2 and comments[0]["line"] == 3
    assert "Hors diff" in body and "Test manquant" in body
