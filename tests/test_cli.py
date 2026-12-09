"""CLI tests. No network: GitHub is mocked and the model is the fake client."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import respx
from typer.testing import CliRunner

from reviewer.cli import app

from .conftest import CACHE_DIFF, pr_files_payload, pr_meta_payload

API = "https://api.github.com"
runner = CliRunner()



@pytest.fixture
def local_diff(tmp_path: Path) -> Path:
    path = tmp_path / "change.patch"
    path.write_text(CACHE_DIFF, encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def _no_credentials(monkeypatch, tmp_path):
    """Every CLI test runs on the offline fake client, with a private cache."""
    for var in ("REVIEWER_PROVIDER", "REVIEWER_ENDPOINTS", "REVIEWER_BASE_URL",
                "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "REVIEWER_MODEL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("REVIEWER_CACHE_DIR", str(tmp_path / "cache"))
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)


class TestBasics:
    def test_version(self) -> None:
        result = runner.invoke(app, ["--version"])
        assert result.exit_code == 0
        assert "reviewer" in result.stdout

    def test_help_lists_the_brief_options(self) -> None:
        result = runner.invoke(app, ["review", "--help"])
        assert result.exit_code == 0
        for option in ("--concurrency", "--min-confidence", "--model", "--post"):
            assert option in result.stdout

    def test_no_args_shows_help(self) -> None:
        assert runner.invoke(app, []).exit_code != 0

    def test_providers_command_reports_the_resolution(self) -> None:
        result = runner.invoke(app, ["providers"])
        assert result.exit_code == 0
        assert "fake" in result.stdout


class TestLocalDiffReview:
    def test_reviews_a_local_diff_and_writes_both_files(self, local_diff: Path,
                                                        tmp_path: Path) -> None:
        json_out, md_out = tmp_path / "review.json", tmp_path / "review.md"
        result = runner.invoke(app, [
            "review", str(local_diff), "--json-out", str(json_out),
            "--md-out", str(md_out), "--concurrency", "2"])
        assert result.exit_code == 0, result.output
        assert json_out.exists() and md_out.exists()
        payload = json.loads(json_out.read_text())
        assert payload["stats"]["chunks"] == 1
        assert "# Code review" in md_out.read_text()

    def test_offline_fake_model_is_announced(self, local_diff: Path) -> None:
        """The user must never mistake the fake client for a real review."""
        result = runner.invoke(app, ["review", str(local_diff), "--no-files"])
        assert "not a real review" in result.output

    def test_json_format_emits_parseable_json(self, local_diff: Path) -> None:
        result = runner.invoke(app, [
            "review", str(local_diff), "--format", "json", "--no-files"])
        assert result.exit_code == 0
        start = result.stdout.index("{")
        assert json.loads(result.stdout[start:])["pr_url"]

    def test_markdown_format(self, local_diff: Path) -> None:
        result = runner.invoke(app, [
            "review", str(local_diff), "--format", "markdown", "--no-files"])
        assert "# Code review" in result.stdout

    def test_bad_format_is_rejected(self, local_diff: Path) -> None:
        result = runner.invoke(app, [
            "review", str(local_diff), "--format", "yaml", "--no-files"])
        assert result.exit_code == 2

    def test_no_files_writes_nothing(self, local_diff: Path, tmp_path: Path) -> None:
        json_out = tmp_path / "should-not-exist.json"
        runner.invoke(app, ["review", str(local_diff), "--no-files",
                            "--json-out", str(json_out)])
        assert not json_out.exists()

    def test_sequential_flag_reports_concurrency_one(self, local_diff: Path,
                                                     tmp_path: Path) -> None:
        json_out = tmp_path / "r.json"
        runner.invoke(app, ["review", str(local_diff), "--sequential",
                            "--json-out", str(json_out), "--md-out",
                            str(tmp_path / "r.md")])
        assert json.loads(json_out.read_text())["timings"]["concurrency"] == 1

    def test_post_is_refused_for_a_local_diff(self, local_diff: Path) -> None:
        result = runner.invoke(app, ["review", str(local_diff), "--post",
                                     "--yes", "--no-files"])
        assert "needs a real pull request" in result.output


class TestErrorHandling:
    def test_unparseable_target(self) -> None:
        result = runner.invoke(app, ["review", "not-a-pull-request", "--no-files"])
        assert result.exit_code == 2
        assert "cannot parse" in result.output

    @respx.mock
    def test_missing_pr_exits_two(self, respx_mock) -> None:
        respx_mock.get(f"{API}/repos/x/y/pulls/1").mock(
            return_value=httpx.Response(404, json={}))
        result = runner.invoke(app, ["review", "x/y#1", "--no-files"])
        assert result.exit_code == 2
        assert "404" in result.output

    @respx.mock
    def test_nothing_reviewable_is_not_an_error(self, respx_mock) -> None:
        """A PR of only lockfiles exits 0 with an explanation."""
        respx_mock.get(f"{API}/repos/x/y/pulls/1").mock(
            return_value=httpx.Response(200, json=pr_meta_payload()))
        respx_mock.get(url__startswith=f"{API}/repos/x/y/pulls/1/files").mock(
            return_value=httpx.Response(200, json=[
                {"filename": "uv.lock", "status": "modified", "additions": 1,
                 "deletions": 1, "patch": "@@ -1 +1 @@\n-a\n+b"}]))
        result = runner.invoke(app, ["review", "x/y#1", "--no-files"])
        assert result.exit_code == 0
        assert "Nothing reviewable" in result.output


class TestPullRequestReview:
    @staticmethod
    def _routes(respx_mock) -> None:
        respx_mock.get(f"{API}/repos/dask/dask/pulls/12224").mock(
            return_value=httpx.Response(200, json=pr_meta_payload()))
        respx_mock.get(url__startswith=f"{API}/repos/dask/dask/pulls/12224/files").mock(
            return_value=httpx.Response(200, json=pr_files_payload()))
        respx_mock.get(url__startswith=f"{API}/repos/dask/dask/contents/").mock(
            return_value=httpx.Response(404, json={}))

    def test_end_to_end_against_a_mocked_pr(self, respx_mock, tmp_path: Path) -> None:
        self._routes(respx_mock)
        json_out = tmp_path / "review.json"
        result = runner.invoke(app, [
            "review", "https://github.com/dask/dask/pull/12224",
            "--concurrency", "3", "--min-confidence", "0.6",
            "--json-out", str(json_out), "--md-out", str(tmp_path / "review.md")])
        assert result.exit_code == 0, result.output
        payload = json.loads(json_out.read_text())
        assert payload["pr_url"].endswith("/pull/12224")
        assert payload["stats"]["files_skipped"] == 4
        assert payload["timings"]["concurrency"] == 3

    def test_skip_glob_is_additive(self, respx_mock, tmp_path: Path) -> None:
        self._routes(respx_mock)
        json_out = tmp_path / "review.json"
        runner.invoke(app, [
            "review", "dask/dask#12224", "--skip-glob", "**/fetcher.py",
            "--json-out", str(json_out), "--md-out", str(tmp_path / "r.md")])
        payload = json.loads(json_out.read_text())
        assert payload["stats"]["files_skipped"] == 5

    def test_fail_on_high_is_opt_in(self, respx_mock, tmp_path: Path) -> None:
        """Without the flag a review never changes the exit code."""
        self._routes(respx_mock)
        result = runner.invoke(app, ["review", "dask/dask#12224", "--no-files"])
        assert result.exit_code == 0

    def test_post_without_a_token_does_not_post(self, respx_mock, tmp_path: Path) -> None:
        self._routes(respx_mock)
        result = runner.invoke(app, [
            "review", "dask/dask#12224", "--post", "--yes", "--no-files"])
        # No findings from the fake client, so there is nothing to post anyway;
        # what matters is that no POST was attempted.
        assert not [c for c in respx_mock.calls if c.request.method == "POST"]
        assert result.exit_code == 0
