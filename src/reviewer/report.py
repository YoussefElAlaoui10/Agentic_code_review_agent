"""The review card: terminal (rich), `review.json`, `review.md`.

`build_report` assembles the `ReviewReport` from the pipeline's pieces, so the
CLI stays a thin shell around it and the benchmark can reuse the same assembly.

`github_review_payload` produces the body for
`POST /repos/{owner}/{repo}/pulls/{n}/reviews`. It is produced here and posted
nowhere: writing to someone's pull request is a side effect that belongs to the
CLI, behind `--post` and an explicit confirmation.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .judge import JudgeOutcome
from .models import CATEGORIES, Finding, PullRequest, ReviewReport, ReviewStats, Timings
from .orchestrator import OrchestrationResult

SEVERITY_STYLE = {"high": "bold red", "medium": "yellow", "low": "dim"}
SEVERITY_MARK = {"high": "!!", "medium": " !", "low": "  "}
CATEGORY_TITLE = {
    "bug": "Bugs", "style": "Style", "test": "Tests", "perf": "Performance",
}


def build_report(
    pr: PullRequest,
    orchestration: OrchestrationResult,
    judgement: JudgeOutcome,
    *,
    model: str,
    min_confidence: float,
    fetch_s: float = 0.0,
) -> ReviewReport:
    """Collect stats and timings from every stage into one artefact."""
    stats = ReviewStats(
        files_total=len(pr.files) + len(pr.skipped),
        files_reviewed=len({t.file for t in orchestration.tasks}),
        files_skipped=len(pr.skipped),
        chunks=len(orchestration.chunks),
        raw_findings=judgement.raw_count,
        after_merge=judgement.after_merge,
        published=len(judgement.findings),
        dropped_low_confidence=judgement.dropped_low_confidence,
        merged_groups=judgement.merged_groups,
        reviewer_failures=len(orchestration.failures),
        invalid_json_repaired=sum(1 for t in orchestration.tasks if t.repaired),
        invalid_json_dropped=sum(
            1 for t in orchestration.tasks if t.dropped_invalid_json),
        prompt_tokens=sum(t.prompt_tokens for t in orchestration.tasks),
        completion_tokens=sum(t.completion_tokens for t in orchestration.tasks),
        cache_hits=sum(1 for t in orchestration.tasks if t.from_cache),
        llm_calls=sum(max(1, t.attempts) for t in orchestration.tasks),
    )
    for finding in judgement.findings:
        stats.by_category[finding.category] = stats.by_category.get(finding.category, 0) + 1
        stats.by_severity[finding.severity] = stats.by_severity.get(finding.severity, 0) + 1

    timings = Timings(
        fetch_s=fetch_s,
        orchestrate_s=orchestration.timings.orchestrate_s,
        review_s=orchestration.timings.review_s,
        judge_s=judgement.elapsed_s,
        total_s=fetch_s + orchestration.timings.total_s + judgement.elapsed_s,
        concurrency=orchestration.timings.concurrency,
        peak_overlap=orchestration.timings.peak_overlap,
        sum_reviewer_s=orchestration.timings.sum_reviewer_s,
    )

    return ReviewReport(
        pr_url=pr.ref.url,
        findings=judgement.findings,
        stats=stats,
        timings=timings,
        model=model,
        min_confidence=min_confidence,
        generated_at=datetime.now(UTC).isoformat(timespec="seconds"),
    )


# --------------------------------------------------------------------------- #
# Terminal
# --------------------------------------------------------------------------- #

def render_terminal(report: ReviewReport, console: Console | None = None, *,
                    show_stats: bool = True) -> None:
    """Print the review card, grouped by category as the brief requires."""
    console = console or Console()
    stats = report.stats

    header = Text()
    header.append(f"{report.pr_url}\n", style="bold")
    header.append(
        f"{stats.published} finding(s) from {stats.raw_findings} candidates  "
        f"·  {stats.files_reviewed} file(s), {stats.chunks} chunk(s)  "
        f"·  model {report.model or 'n/a'}",
        style="dim",
    )
    console.print(Panel(header, title="Code review", border_style="blue"))

    if not report.findings:
        console.print(
            f"\n[green]No finding above the confidence threshold "
            f"({report.min_confidence:.2f}).[/green]\n"
        )
    for category, findings in report.by_category().items():
        console.print()
        console.print(f"[bold]{CATEGORY_TITLE.get(category, category)}[/bold] "
                      f"[dim]({len(findings)})[/dim]")
        for finding in findings:
            _print_finding(console, finding)

    if stats.reviewer_failures or stats.invalid_json_dropped:
        console.print()
        console.print(
            f"[yellow]{stats.reviewer_failures} reviewer task(s) failed, "
            f"{stats.invalid_json_dropped} dropped for invalid JSON. "
            f"The review is incomplete.[/yellow]"
        )

    if show_stats:
        console.print()
        console.print(_stats_table(report))


def _print_finding(console: Console, finding: Finding) -> None:
    style = SEVERITY_STYLE.get(finding.severity, "")
    span = finding.line_span
    where = f"{finding.file}:{span[0]}" if span else finding.file
    if span and span[0] != span[1]:
        where = f"{finding.file}:{span[0]}-{span[1]}"

    line = Text("  ")
    line.append(SEVERITY_MARK.get(finding.severity, "  "), style=style)
    line.append(f" {where}  ", style="cyan")
    line.append(f"{finding.severity}", style=style)
    line.append(f"  conf {finding.confidence:.2f}", style="dim")
    if finding.agreed_by:
        line.append(f"  +{len(finding.agreed_by)} agree", style="dim")
    console.print(line)
    console.print(Text(f"      {finding.title}", style="bold"))
    console.print(Text(f"      {finding.justification}", style="dim"))
    if finding.suggestion:
        console.print(Text(f"      -> {finding.suggestion}", style="green"))


def _stats_table(report: ReviewReport) -> Table:
    timings = report.timings
    table = Table(title="Pipeline", show_header=True, header_style="dim",
                  title_style="dim", border_style="dim")
    table.add_column("stage")
    table.add_column("time", justify="right")
    table.add_column("detail", style="dim")
    table.add_row("fetch", f"{timings.fetch_s:.2f}s",
                  f"{report.stats.files_total} file(s), "
                  f"{report.stats.files_skipped} skipped")
    table.add_row("plan", f"{timings.orchestrate_s:.2f}s",
                  f"{report.stats.chunks} chunk(s)")
    table.add_row("review", f"{timings.review_s:.2f}s",
                  f"concurrency {timings.concurrency}, peak overlap "
                  f"{timings.peak_overlap}, summed "
                  f"{timings.sum_reviewer_s:.2f}s ({timings.parallel_gain:.1f}x)")
    table.add_row("judge", f"{timings.judge_s:.2f}s",
                  f"{report.stats.raw_findings} -> {report.stats.after_merge} merged "
                  f"-> {report.stats.published} published")
    table.add_row("total", f"{timings.total_s:.2f}s",
                  f"{report.stats.prompt_tokens + report.stats.completion_tokens} tokens")
    return table


# --------------------------------------------------------------------------- #
# Files
# --------------------------------------------------------------------------- #

def render_markdown(report: ReviewReport) -> str:
    """`review.md`: a summary table, then the findings grouped by category."""
    stats = report.stats
    timings = report.timings
    out: list[str] = [
        f"# Code review of {report.pr_url}", "",
        f"- Model: `{report.model or 'n/a'}`",
        f"- Generated: {report.generated_at or 'n/a'}",
        f"- Confidence threshold: {report.min_confidence:.2f}",
        f"- {stats.files_reviewed} file(s) reviewed in {stats.chunks} chunk(s), "
        f"{stats.files_skipped} skipped",
        f"- {stats.raw_findings} candidate findings -> {stats.after_merge} after "
        f"merging -> **{stats.published} published**",
        f"- Wall clock {timings.total_s:.2f}s "
        f"(review {timings.review_s:.2f}s at concurrency {timings.concurrency}, "
        f"peak overlap {timings.peak_overlap})",
        "",
    ]
    if stats.reviewer_failures or stats.invalid_json_dropped:
        out += [
            f"> **Incomplete review.** {stats.reviewer_failures} reviewer task(s) "
            f"failed and {stats.invalid_json_dropped} answer(s) were dropped as "
            f"invalid JSON.", "",
        ]

    if not report.findings:
        out += ["No finding above the confidence threshold.", ""]
        return "\n".join(out)

    out += ["| Severity | Category | Location | Conf. | Finding |",
            "|---|---|---|---:|---|"]
    for finding in report.sorted_findings():
        out.append(
            f"| {finding.severity} | {finding.category} | "
            f"`{_location(finding)}` | {finding.confidence:.2f} | "
            f"{_escape_pipes(finding.title)} |"
        )
    out.append("")

    for category, findings in report.by_category().items():
        out += [f"## {CATEGORY_TITLE.get(category, category)}", ""]
        for finding in findings:
            out += [
                f"### `{_location(finding)}` — {finding.title}", "",
                f"**{finding.severity}**, confidence {finding.confidence:.2f}"
                + (f", corroborated by {', '.join(finding.agreed_by)}"
                   if finding.agreed_by else ""),
                "", finding.justification, "",
            ]
            if finding.suggestion:
                out += [f"*Suggestion:* {finding.suggestion}", ""]
    return "\n".join(out)


def _location(finding: Finding) -> str:
    span = finding.line_span
    if span is None:
        return finding.file
    if span[0] == span[1]:
        return f"{finding.file}:{span[0]}"
    return f"{finding.file}:{span[0]}-{span[1]}"


def _escape_pipes(text: str) -> str:
    return text.replace("|", "\\|")


def write_outputs(report: ReviewReport, *, json_path: Path | str = "review.json",
                  markdown_path: Path | str = "review.md") -> tuple[Path, Path]:
    """Write both files and return their paths."""
    json_file = Path(json_path)
    md_file = Path(markdown_path)
    json_file.parent.mkdir(parents=True, exist_ok=True)
    md_file.parent.mkdir(parents=True, exist_ok=True)
    json_file.write_text(
        json.dumps(report.model_dump(mode="json"), indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8")
    md_file.write_text(render_markdown(report) + "\n", encoding="utf-8")
    return json_file, md_file


# --------------------------------------------------------------------------- #
# GitHub payload (produced, never posted from here)
# --------------------------------------------------------------------------- #

def github_review_payload(report: ReviewReport, *,
                          event: str = "COMMENT") -> dict[str, Any]:
    """A `POST /pulls/{n}/reviews` body.

    `event` stays COMMENT: this tool does not approve or request changes on a
    human's behalf.
    """
    comments: list[dict[str, Any]] = []
    for finding in report.sorted_findings():
        span = finding.line_span
        if span is None:
            continue  # the API requires a line; file-level remarks go in the body
        body = (f"**{finding.severity.upper()} / {finding.category}** "
                f"(confidence {finding.confidence:.2f})\n\n"
                f"**{finding.title}**\n\n{finding.justification}")
        if finding.suggestion:
            body += f"\n\n*Suggestion:* {finding.suggestion}"
        comment: dict[str, Any] = {"path": finding.file, "body": body, "side": "RIGHT"}
        if span[0] == span[1]:
            comment["line"] = span[0]
        else:
            comment["start_line"] = span[0]
            comment["line"] = span[1]
            comment["start_side"] = "RIGHT"
        comments.append(comment)

    file_level = [f for f in report.sorted_findings() if f.line_span is None]
    summary = (
        f"Automated review: **{report.stats.published} finding(s)** from "
        f"{report.stats.raw_findings} candidates across "
        f"{report.stats.files_reviewed} file(s), filtered at confidence "
        f"{report.min_confidence:.2f} by a judge agent."
    )
    if file_level:
        summary += "\n\n" + "\n".join(
            f"- `{f.file}` — **{f.title}** ({f.severity}): {f.justification}"
            for f in file_level
        )
    return {"event": event, "body": summary, "comments": comments}


def category_counts(findings: Sequence[Finding]) -> dict[str, int]:
    return {c: sum(1 for f in findings if f.category == c) for c in CATEGORIES}
