"""Review-card tests: assembly, grouping, files, and the GitHub payload."""

from __future__ import annotations

import json

from rich.console import Console

from reviewer.judge import JudgeOutcome
from reviewer.models import (
    ChangedFile,
    Chunk,
    Finding,
    Hunk,
    PRRef,
    PullRequest,
    ReviewReport,
    Timings,
)
from reviewer.orchestrator import OrchestrationResult, TaskWindow
from reviewer.report import (
    build_report,
    github_review_payload,
    render_markdown,
    render_terminal,
    write_outputs,
)
from reviewer.reviewer import ReviewTask


def finding(file: str = "app/cache.py", line: int = 12, end: int | None = None,
            severity: str = "high", category: str = "bug",
            title: str = "Lock released outside a finally",
            confidence: float = 0.92, suggestion: str | None = "use `with`",
            agreed_by: tuple[str, ...] = ()) -> Finding:
    return Finding(file=file, line_start=line, line_end=end if end is not None else line,
                   severity=severity, category=category, title=title,
                   justification="acquire() has no matching finally",
                   suggestion=suggestion, confidence=confidence, agreed_by=agreed_by)


def make_pr() -> PullRequest:
    hunk = Hunk(old_start=10, old_count=1, new_start=10, new_count=3,
                lines=(" ctx", "+    self._lock.acquire()", "+    pass"))
    return PullRequest(
        ref=PRRef(owner="dask", repo="dask", number=12224), title="t", head_sha="h",
        files=(ChangedFile(filename="app/cache.py", additions=2, hunks=(hunk,)),),
        skipped=(("uv.lock", "matches skip pattern"),))


def make_orchestration(pr: PullRequest, tasks: list[ReviewTask] | None = None,
                       ) -> OrchestrationResult:
    hunk = pr.files[0].hunks[0]
    chunk = Chunk(file=pr.files[0], hunks=(hunk,))
    tasks = tasks if tasks is not None else [
        ReviewTask(chunk_id=chunk.chunk_id, file="app/cache.py", attempts=1,
                   prompt_tokens=100, completion_tokens=50)
    ]
    return OrchestrationResult(
        tasks=tasks, chunks=[chunk],
        reviewed_chunks=len(tasks),
        windows=[TaskWindow(chunk.chunk_id, 0.0, 0.5, True)],
        timings=Timings(orchestrate_s=0.1, review_s=0.5, total_s=0.6,
                        concurrency=3, peak_overlap=2, sum_reviewer_s=1.2),
    )


class TestBuildReport:
    def test_stats_are_collected_from_every_stage(self) -> None:
        pr = make_pr()
        orchestration = make_orchestration(pr)
        judgement = JudgeOutcome(findings=[finding()], raw_count=3, after_merge=2,
                                 merged_groups=1, dropped_low_confidence=1,
                                 elapsed_s=0.05)
        report = build_report(pr, orchestration, judgement, model="m",
                              min_confidence=0.6, fetch_s=0.4)
        assert report.pr_url.endswith("/pull/12224")
        assert report.stats.raw_findings == 3
        assert report.stats.after_merge == 2
        assert report.stats.published == 1
        assert report.stats.merged_groups == 1
        assert report.stats.dropped_low_confidence == 1
        assert report.stats.files_skipped == 1
        assert report.stats.prompt_tokens == 100
        assert report.stats.by_category == {"bug": 1}
        assert report.stats.by_severity == {"high": 1}

    def test_timings_are_summed_across_stages(self) -> None:
        pr = make_pr()
        report = build_report(pr, make_orchestration(pr),
                              JudgeOutcome(elapsed_s=0.05), model="m",
                              min_confidence=0.6, fetch_s=0.4)
        assert report.timings.fetch_s == 0.4
        assert report.timings.review_s == 0.5
        assert report.timings.judge_s == 0.05
        assert report.timings.total_s > 0.9
        assert report.timings.parallel_gain > 2.0

    def test_failures_are_counted(self) -> None:
        pr = make_pr()
        tasks = [
            ReviewTask(chunk_id="a#1/1", file="app/cache.py", error="boom"),
            ReviewTask(chunk_id="b#1/1", file="app/cache.py", repaired=True),
            ReviewTask(chunk_id="c#1/1", file="app/cache.py",
                       dropped_invalid_json=True, error="bad json"),
        ]
        report = build_report(pr, make_orchestration(pr, tasks), JudgeOutcome(),
                              model="m", min_confidence=0.6)
        assert report.stats.reviewer_failures == 2
        assert report.stats.invalid_json_repaired == 1
        assert report.stats.invalid_json_dropped == 1

    def test_generated_at_is_set(self) -> None:
        pr = make_pr()
        report = build_report(pr, make_orchestration(pr), JudgeOutcome(),
                              model="m", min_confidence=0.6)
        assert report.generated_at.endswith("+00:00")


class TestGrouping:
    def test_categories_follow_the_brief_order(self) -> None:
        """The brief fixes the order: bug / style / test / perf."""
        report = ReviewReport(pr_url="u", findings=[
            finding(category="perf", severity="low", title="p", line=40),
            finding(category="style", severity="low", title="s", line=20),
            finding(category="bug", severity="high", title="b", line=10),
            finding(category="test", severity="medium", title="t", line=30),
        ])
        assert list(report.by_category()) == ["bug", "style", "test", "perf"]

    def test_findings_within_a_category_are_sorted_by_severity(self) -> None:
        report = ReviewReport(pr_url="u", findings=[
            finding(category="bug", severity="low", title="minor", line=10),
            finding(category="bug", severity="high", title="major", line=40),
        ])
        assert [f.title for f in report.by_category()["bug"]] == ["major", "minor"]

    def test_empty_categories_are_omitted(self) -> None:
        report = ReviewReport(pr_url="u", findings=[finding(category="perf")])
        assert list(report.by_category()) == ["perf"]


class TestTerminalRendering:
    @staticmethod
    def _render(report: ReviewReport) -> str:
        console = Console(record=True, width=100, no_color=True)
        render_terminal(report, console)
        return console.export_text()

    def test_findings_appear_with_location_and_confidence(self) -> None:
        text = self._render(ReviewReport(pr_url="u", findings=[finding()]))
        assert "app/cache.py:12" in text
        assert "conf 0.92" in text
        assert "Lock released outside a finally" in text
        assert "use `with`" in text

    def test_line_range_is_shown(self) -> None:
        text = self._render(ReviewReport(pr_url="u", findings=[finding(line=12, end=15)]))
        assert "app/cache.py:12-15" in text

    def test_clean_review_says_so(self) -> None:
        text = self._render(ReviewReport(pr_url="u", findings=[], min_confidence=0.6))
        assert "No finding above the confidence threshold" in text

    def test_corroboration_is_shown(self) -> None:
        text = self._render(ReviewReport(
            pr_url="u", findings=[finding(agreed_by=("r2", "r3"))]))
        assert "+2 agree" in text

    def test_incomplete_review_is_flagged(self) -> None:
        pr = make_pr()
        tasks = [ReviewTask(chunk_id="a#1/1", file="app/cache.py", error="boom")]
        report = build_report(pr, make_orchestration(pr, tasks), JudgeOutcome(),
                              model="m", min_confidence=0.6)
        assert "incomplete" in self._render(report).lower()

    def test_category_headings_use_friendly_names(self) -> None:
        text = self._render(ReviewReport(pr_url="u", findings=[
            finding(category="perf"), finding(category="test", line=40)]))
        assert "Performance" in text
        assert "Tests" in text


class TestMarkdown:
    def test_summary_and_table(self) -> None:
        report = ReviewReport(pr_url="https://example/pull/1", findings=[finding()],
                              model="m", min_confidence=0.6)
        text = render_markdown(report)
        assert "# Code review of https://example/pull/1" in text
        assert "| high | bug | `app/cache.py:12` | 0.92 |" in text
        assert "## Bugs" in text

    def test_pipes_in_titles_are_escaped(self) -> None:
        report = ReviewReport(pr_url="u", findings=[finding(title="a | b")])
        assert "a \\| b" in render_markdown(report)

    def test_clean_review(self) -> None:
        text = render_markdown(ReviewReport(pr_url="u", findings=[]))
        assert "No finding above the confidence threshold." in text

    def test_file_level_finding_renders_without_a_line(self) -> None:
        whole_file = Finding(file="app/cache.py", severity="low", category="style",
                             title="module is too long", justification="j",
                             confidence=0.7)
        text = render_markdown(ReviewReport(pr_url="u", findings=[whole_file]))
        assert "`app/cache.py`" in text


class TestWriteOutputs:
    def test_both_files_are_written_and_parse(self, tmp_path) -> None:
        report = ReviewReport(pr_url="u", findings=[finding()], model="m")
        json_path, md_path = write_outputs(
            report, json_path=tmp_path / "out" / "review.json",
            markdown_path=tmp_path / "out" / "review.md")
        assert json_path.exists() and md_path.exists()
        payload = json.loads(json_path.read_text(encoding="utf-8"))
        assert payload["findings"][0]["file"] == "app/cache.py"
        assert "# Code review" in md_path.read_text(encoding="utf-8")

    def test_json_round_trips_through_the_model(self, tmp_path) -> None:
        report = ReviewReport(pr_url="u", findings=[finding(), finding(line=40)],
                              model="m")
        json_path, _ = write_outputs(report, json_path=tmp_path / "review.json",
                                     markdown_path=tmp_path / "review.md")
        restored = ReviewReport.model_validate_json(json_path.read_text())
        assert len(restored.findings) == 2
        assert restored.findings[0].severity == "high"


class TestGitHubPayload:
    def test_single_line_comment(self) -> None:
        payload = github_review_payload(ReviewReport(pr_url="u", findings=[finding()]))
        comment = payload["comments"][0]
        assert comment["path"] == "app/cache.py"
        assert comment["line"] == 12
        assert comment["side"] == "RIGHT"
        assert "start_line" not in comment

    def test_multi_line_comment_uses_start_line(self) -> None:
        payload = github_review_payload(
            ReviewReport(pr_url="u", findings=[finding(line=12, end=15)]))
        comment = payload["comments"][0]
        assert comment["start_line"] == 12
        assert comment["line"] == 15

    def test_event_is_comment_not_approval(self) -> None:
        """The tool must never approve or request changes on a human's behalf."""
        payload = github_review_payload(ReviewReport(pr_url="u", findings=[finding()]))
        assert payload["event"] == "COMMENT"

    def test_file_level_findings_move_to_the_body(self) -> None:
        """The API requires a line, so a file-level remark cannot be inline."""
        whole_file = Finding(file="app/cache.py", severity="low", category="style",
                             title="module too long", justification="j",
                             confidence=0.7)
        payload = github_review_payload(
            ReviewReport(pr_url="u", findings=[whole_file, finding()]))
        assert len(payload["comments"]) == 1
        assert "module too long" in payload["body"]

    def test_body_states_the_threshold_and_counts(self) -> None:
        report = ReviewReport(pr_url="u", findings=[finding()], min_confidence=0.75)
        report.stats.published = 1
        report.stats.raw_findings = 4
        report.stats.files_reviewed = 2
        body = github_review_payload(report)["body"]
        assert "1 finding" in body
        assert "4 candidates" in body
        assert "0.75" in body

    def test_suggestion_is_included(self) -> None:
        payload = github_review_payload(ReviewReport(pr_url="u", findings=[finding()]))
        assert "Suggestion:" in payload["comments"][0]["body"]
