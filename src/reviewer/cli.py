"""Command line interface.

    reviewer review https://github.com/dask/dask/pull/12224 \
        --concurrency 3 --min-confidence 0.6 --model <name>

The target may also be `owner/repo#123` or a path to a local `.diff`/`.patch`,
which makes the tool usable with no network at all.

`--post` is the only option that writes anything to GitHub. It is off by
default and always asks for confirmation first, showing exactly what would be
posted; `--yes` skips the prompt and must be passed deliberately.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sys
from pathlib import Path
from typing import Annotated

import httpx
import typer
from rich.console import Console
from rich.logging import RichHandler

from . import __version__
from .cache import DiskCache
from .fetch import (
    DEFAULT_SKIP_GLOBS,
    DEFAULT_TOKEN_BUDGET,
    FetchError,
    GitHubFetcher,
    load_local_diff,
    parse_pr_target,
)
from .judge import DEFAULT_MIN_CONFIDENCE, Judge, JudgeConfig
from .llm import LLMError, build_client, build_provider_name, describe_provider
from .models import PullRequest, ReviewReport
from .orchestrator import Orchestrator, OrchestratorConfig
from .report import (
    build_report,
    github_review_payload,
    render_markdown,
    render_terminal,
    write_outputs,
)

app = typer.Typer(
    add_completion=False,
    no_args_is_help=True,
    help="Agentic code review: parallel reviewer agents fused by a judge agent.",
)
console = Console()
err_console = Console(stderr=True)
logger = logging.getLogger("reviewer")


def _configure_logging(verbose: int, quiet: bool) -> None:
    level = logging.WARNING
    if quiet:
        level = logging.ERROR
    elif verbose == 1:
        level = logging.INFO
    elif verbose >= 2:
        level = logging.DEBUG
    logging.basicConfig(
        level=level, format="%(message)s", datefmt="[%X]",
        handlers=[RichHandler(console=err_console, rich_tracebacks=True,
                              show_path=verbose >= 2, markup=False)],
    )
    # httpx logs every request at INFO, which drowns our own output.
    logging.getLogger("httpx").setLevel(logging.WARNING)


def _version_callback(value: bool) -> None:
    if value:
        console.print(f"reviewer {__version__}")
        raise typer.Exit()


@app.callback()
def main(
    version: Annotated[bool, typer.Option(
        "--version", callback=_version_callback, is_eager=True,
        help="Show the version and exit.")] = False,
) -> None:
    """Agentic code review."""


@app.command()
def review(
    target: Annotated[str, typer.Argument(
        help="PR URL, owner/repo#123, or a path to a .diff/.patch file.")],
    concurrency: Annotated[int, typer.Option(
        "--concurrency", "-c", min=1, max=64,
        help="Maximum reviewer agents in flight.")] = 3,
    min_confidence: Annotated[float, typer.Option(
        "--min-confidence", min=0.0, max=1.0,
        help="Drop findings the judge scores below this.")] = DEFAULT_MIN_CONFIDENCE,
    model: Annotated[str | None, typer.Option(
        "--model", help="Model name sent to the provider.")] = None,
    provider: Annotated[str | None, typer.Option(
        "--provider",
        help="anthropic | openai | course | fake. Default: inferred from the "
             "environment.")] = None,
    skip_glob: Annotated[list[str] | None, typer.Option(
        "--skip-glob",
        help="Extra path glob to skip (repeatable). Adds to the defaults.")] = None,
    only_default_skips: Annotated[bool, typer.Option(
        "--replace-skips/--add-skips",
        help="Replace the default skip list instead of adding to it.")] = False,
    token_budget: Annotated[int, typer.Option(
        "--token-budget", min=500,
        help="Approximate token budget per chunk.")] = DEFAULT_TOKEN_BUDGET,
    max_files: Annotated[int, typer.Option(
        "--max-files", min=1, help="Stop after this many changed files.")] = 300,
    sequential: Annotated[bool, typer.Option(
        "--sequential",
        help="Disable the fan-out. The baseline for the speedup table.")] = False,
    plan: Annotated[bool, typer.Option(
        "--plan/--no-plan",
        help="Let an LLM plan which chunks to review and what context to "
             "attach. --no-plan uses the deterministic planner.")] = True,
    rescore: Annotated[bool, typer.Option(
        "--rescore/--no-rescore",
        help="Let the judge re-score confidence with the diff in view.")] = True,
    attach_context: Annotated[bool, typer.Option(
        "--context/--no-context",
        help="Attach the full file or the test file when the plan asks.")] = True,
    json_out: Annotated[Path, typer.Option(
        "--json-out", help="Where to write review.json.")] = Path("review.json"),
    md_out: Annotated[Path, typer.Option(
        "--md-out", help="Where to write review.md.")] = Path("review.md"),
    no_files: Annotated[bool, typer.Option(
        "--no-files", help="Print the card only; write no files.")] = False,
    stdout_format: Annotated[str, typer.Option(
        "--format", help="card | markdown | json")] = "card",
    cache: Annotated[bool, typer.Option(
        "--cache/--no-cache",
        help="Cache GitHub and LLM responses on disk.")] = True,
    cache_dir: Annotated[Path | None, typer.Option(
        "--cache-dir", help="Override the cache location.")] = None,
    post: Annotated[bool, typer.Option(
        "--post",
        help="Post the findings as PR review comments. Asks first.")] = False,
    yes: Annotated[bool, typer.Option(
        "--yes", help="Skip the --post confirmation prompt.")] = False,
    fail_on_high: Annotated[bool, typer.Option(
        "--fail-on-high",
        help="Exit 1 when a high-severity finding survives, for CI gating.")] = False,
    verbose: Annotated[int, typer.Option(
        "--verbose", "-v", count=True, help="-v for info, -vv for debug.")] = 0,
    quiet: Annotated[bool, typer.Option("--quiet", "-q",
                                        help="Errors only.")] = False,
) -> None:
    """Review a pull request, or a local diff."""
    _configure_logging(verbose, quiet)

    if stdout_format not in {"card", "markdown", "json"}:
        err_console.print(
            f"[red]--format must be card, markdown or json, not {stdout_format!r}[/red]")
        raise typer.Exit(2)
    if post and stdout_format != "card":
        # Posting is interactive; mixing it with piped output hides the prompt.
        err_console.print("[yellow]--post is ignored with --format "
                          f"{stdout_format}[/yellow]")
        post = False

    globs = tuple(skip_glob or ())
    skip_globs = globs if (only_default_skips and globs) else DEFAULT_SKIP_GLOBS + globs

    disk_cache = DiskCache(cache_dir, enabled=cache)
    try:
        exit_code = asyncio.run(_run_review(
            target=target, concurrency=concurrency, min_confidence=min_confidence,
            model=model, provider=provider, skip_globs=skip_globs,
            token_budget=token_budget, max_files=max_files, sequential=sequential,
            plan=plan, rescore=rescore, attach_context=attach_context,
            json_out=json_out, md_out=md_out, no_files=no_files,
            stdout_format=stdout_format, disk_cache=disk_cache, post=post, yes=yes,
            fail_on_high=fail_on_high, quiet=quiet,
        ))
    except FetchError as exc:
        err_console.print(f"[red]error:[/red] {exc}")
        raise typer.Exit(2) from exc
    except LLMError as exc:
        err_console.print(f"[red]model error:[/red] {exc}")
        raise typer.Exit(3) from exc
    except KeyboardInterrupt:
        err_console.print("[yellow]interrupted[/yellow]")
        raise typer.Exit(130) from None
    raise typer.Exit(exit_code)


async def _resolve_target(target: str, *, skip_globs: tuple[str, ...],
                          max_files: int, disk_cache: DiskCache,
                          ) -> tuple[PullRequest, float, GitHubFetcher | None]:
    """A path on disk means offline mode; anything else is a GitHub PR."""
    if Path(target).exists():
        return load_local_diff(target), 0.0, None

    ref = parse_pr_target(target)
    fetcher = GitHubFetcher(cache=disk_cache, skip_globs=skip_globs,
                            max_files=max_files)
    if not fetcher.has_token:
        logger.info("GITHUB_TOKEN is unset: 60 requests/hour, public repos only")
    result = await fetcher.fetch(ref)
    return result.pr, result.elapsed_s, fetcher


async def _run_review(
    *,
    target: str, concurrency: int, min_confidence: float, model: str | None,
    provider: str | None, skip_globs: tuple[str, ...], token_budget: int,
    max_files: int, sequential: bool, plan: bool, rescore: bool,
    attach_context: bool, json_out: Path, md_out: Path, no_files: bool,
    stdout_format: str, disk_cache: DiskCache, post: bool, yes: bool,
    fail_on_high: bool, quiet: bool,
) -> int:
    pr, fetch_s, fetcher = await _resolve_target(
        target, skip_globs=skip_globs, max_files=max_files, disk_cache=disk_cache)

    if not pr.files:
        err_console.print(
            "[yellow]Nothing reviewable in this change: every file was skipped "
            "or had no patch.[/yellow]")
        return 0

    client = build_client(provider=provider, model=model, cache=disk_cache)
    resolved_provider = provider or build_provider_name()
    if not quiet:
        err_console.print(
            f"[dim]provider: {describe_provider() if provider is None else resolved_provider}"
            f"  ·  model: {client.model}[/dim]")
        if resolved_provider == "fake":
            err_console.print(
                "[yellow]No model configured, so the offline fake client is in "
                "use and the findings below are not a real review.[/yellow]")

    try:
        orchestrator = Orchestrator(
            client, fetcher=fetcher,
            config=OrchestratorConfig(
                concurrency=concurrency, token_budget=token_budget,
                plan_with_llm=plan, attach_context=attach_context,
                sequential=sequential),
        )
        orchestration = await orchestrator.run(pr)

        judgement = await Judge(
            client if rescore else None,
            config=JudgeConfig(min_confidence=min_confidence,
                               rescore_with_llm=rescore),
        ).judge(orchestration.findings, chunks=orchestration.chunks)
    finally:
        await client.aclose()
        if fetcher is not None:
            await fetcher.aclose()

    report = build_report(pr, orchestration, judgement, model=client.model,
                          min_confidence=min_confidence, fetch_s=fetch_s)

    if stdout_format == "card":
        render_terminal(report, console, show_stats=not quiet)
    elif stdout_format == "markdown":
        console.print(render_markdown(report), markup=False, highlight=False)
    else:
        console.print_json(json.dumps(report.model_dump(mode="json")))

    if not no_files:
        json_path, md_path = write_outputs(report, json_path=json_out,
                                           markdown_path=md_out)
        if not quiet:
            err_console.print(f"[dim]wrote {json_path} and {md_path}[/dim]")

    if post:
        await _maybe_post(report, target, confirmed=yes)

    if fail_on_high and report.has_high_severity:
        return 1
    return 0


async def _maybe_post(report: ReviewReport, target: str, *, confirmed: bool) -> None:
    """Post the review to GitHub, after showing exactly what will be sent.

    Writing to someone else's pull request is irreversible in practice -- the
    comments are emailed to subscribers the moment they land -- so the default
    is off, the payload is shown in full, and the confirmation is explicit.
    """
    if Path(target).exists():
        err_console.print("[yellow]--post needs a real pull request, not a local "
                          "diff; skipping.[/yellow]")
        return

    payload = github_review_payload(report)
    if not payload["comments"] and not report.findings:
        err_console.print("[dim]nothing to post: the review is empty[/dim]")
        return

    ref = parse_pr_target(target)
    console.print()
    console.print(f"[bold]About to post to {ref.slug}[/bold] as a review comment:")
    console.print(f"  {len(payload['comments'])} inline comment(s), "
                  f"event={payload['event']}")
    for comment in payload["comments"][:10]:
        line = comment.get("line")
        console.print(f"    [cyan]{comment['path']}:{line}[/cyan] "
                      f"{comment['body'].splitlines()[0]}")
    if len(payload["comments"]) > 10:
        console.print(f"    [dim]... and {len(payload['comments']) - 10} more[/dim]")

    token = os.environ.get("GITHUB_TOKEN", "")
    if not token:
        err_console.print("[red]GITHUB_TOKEN is not set; cannot post.[/red]")
        return

    if not confirmed:
        console.print()
        if not typer.confirm("Post this review to the pull request?", default=False):
            console.print("[dim]not posted[/dim]")
            return

    url = (f"https://api.github.com/repos/{ref.owner}/{ref.repo}"
           f"/pulls/{ref.number}/reviews")
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "Authorization": f"Bearer {token}",
        "User-Agent": "agentic-code-review/0.1",
    }
    async with httpx.AsyncClient(timeout=30.0) as http:
        response = await http.post(url, json=payload, headers=headers)
    if response.status_code >= 400:
        detail = response.text[:300].replace(token, "***redacted***")
        err_console.print(f"[red]GitHub returned {response.status_code}:[/red] {detail}")
        return
    posted = response.json()
    console.print(f"[green]posted:[/green] {posted.get('html_url', ref.url)}")


@app.command()
def providers() -> None:
    """Show which model provider the current environment resolves to."""
    name = build_provider_name()
    console.print(f"resolved provider: [bold]{name}[/bold] — {describe_provider()}")
    console.print()
    table_rows = [
        ("REVIEWER_PROVIDER", "force a provider: anthropic | openai | course | fake"),
        ("REVIEWER_ENDPOINTS", "comma/space separated OpenAI-compatible base URLs"),
        ("REVIEWER_BASE_URL", "a single base URL"),
        ("REVIEWER_MODEL", "model name sent to the provider"),
        ("REVIEWER_API_KEY", "bearer token for an OpenAI-compatible endpoint"),
        ("ANTHROPIC_API_KEY", "Anthropic key"),
        ("OPENAI_API_KEY", "OpenAI key"),
        ("GITHUB_TOKEN", "raises the GitHub rate limit; needed for private repos"),
        ("REVIEWER_CACHE_DIR", "where to cache GitHub and LLM responses"),
    ]
    for name_, description in table_rows:
        state = "[green]set[/green]" if os.environ.get(name_) else "[dim]unset[/dim]"
        console.print(f"  {name_:<20} {state:<18} [dim]{description}[/dim]")


if __name__ == "__main__":  # pragma: no cover
    sys.exit(app())
