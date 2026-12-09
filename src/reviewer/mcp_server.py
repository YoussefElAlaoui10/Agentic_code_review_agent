"""MCP server exposing the reviewer as a tool an editor or agent can call.

    reviewer-mcp                      # stdio, the usual transport for editors
    python -m reviewer.mcp_server

One tool, `review_pr`, as the brief specifies. It returns the `ReviewReport` as
structured output plus a markdown rendering, so a host can either display the
text or read the fields.

**There is deliberately no posting tool.** An MCP tool is invoked by an agent,
and the human does not see or approve each call; exposing a GitHub write here
would mean comments could land on a pull request without anyone deciding to send
them. Posting stays in the CLI, behind `--post` and a confirmation prompt.

On the SDK name: the brief says FastMCP, which is what this class was called in
`mcp` 1.x. In 2.x it is `MCPServer` with the same decorator API. The import
below accepts either, so the module works against both majors.
"""

from __future__ import annotations

import logging
import os
from typing import Annotated, Any

from pydantic import Field

try:  # mcp >= 2.0
    from mcp.server.mcpserver import MCPServer as _Server
except ModuleNotFoundError:  # pragma: no cover - mcp 1.x
    from mcp.server.fastmcp import FastMCP as _Server  # type: ignore[no-redef]

from . import __version__
from .cache import DiskCache
from .fetch import DEFAULT_SKIP_GLOBS, FetchError, GitHubFetcher, parse_pr_target
from .judge import DEFAULT_MIN_CONFIDENCE, Judge, JudgeConfig
from .llm import LLMError, build_client, build_provider_name, describe_provider
from .orchestrator import Orchestrator, OrchestratorConfig
from .report import build_report, render_markdown

logger = logging.getLogger(__name__)

MAX_CONCURRENCY = 12

server = _Server(
    name="reviewer",
    version=__version__,
    instructions=(
        "Reviews a GitHub pull request with parallel reviewer agents and a "
        "judge agent that merges duplicates, re-scores confidence against the "
        "diff, and drops findings below a confidence threshold. Read-only: it "
        "never writes to GitHub."
    ),
)


@server.tool(
    name="review_pr",
    title="Review a pull request",
    description=(
        "Review a GitHub pull request and return structured findings. Each "
        "finding has a file, a line range, a severity (high/medium/low), a "
        "category (bug/style/test/perf), a justification quoting the diff, an "
        "optional suggestion, and a confidence in [0, 1]. Findings the judge "
        "scores below min_confidence are omitted. This tool only reads: it "
        "never posts to GitHub."
    ),
)
async def review_pr(
    pr_url: Annotated[str, Field(
        description="Pull request URL, or the short form owner/repo#123.")],
    min_confidence: Annotated[float, Field(
        ge=0.0, le=1.0,
        description="Drop findings the judge scores below this. Default 0.6.",
    )] = DEFAULT_MIN_CONFIDENCE,
    concurrency: Annotated[int, Field(
        ge=1, le=MAX_CONCURRENCY,
        description="Maximum reviewer agents in flight. Default 3.",
    )] = 3,
    model: Annotated[str | None, Field(
        description="Override the model name. Default: from the environment.",
    )] = None,
) -> dict[str, Any]:
    """Review a pull request and return the report."""
    try:
        ref = parse_pr_target(pr_url)
    except FetchError as exc:
        return _error("invalid_target", str(exc))

    cache = DiskCache()
    fetcher = GitHubFetcher(cache=cache, skip_globs=DEFAULT_SKIP_GLOBS)
    client = build_client(model=model, cache=cache)

    try:
        fetch_result = await fetcher.fetch(ref)
        pr = fetch_result.pr
        if not pr.files:
            return {
                "ok": True,
                "pr_url": ref.url,
                "findings": [],
                "markdown": (f"# Code review of {ref.url}\n\n"
                             "Nothing reviewable: every changed file was skipped "
                             "or had no patch in the API response."),
                "note": "no reviewable file",
            }

        orchestration = await Orchestrator(
            client, fetcher=fetcher,
            config=OrchestratorConfig(concurrency=concurrency),
        ).run(pr)

        judgement = await Judge(
            client, config=JudgeConfig(min_confidence=min_confidence),
        ).judge(orchestration.findings, chunks=orchestration.chunks)

    except FetchError as exc:
        return _error("fetch_failed", str(exc))
    except LLMError as exc:
        return _error("model_failed", str(exc))
    except Exception as exc:  # a tool must not take the server down
        logger.exception("review_pr failed")
        return _error("unexpected", f"{type(exc).__name__}: {exc}")
    finally:
        await client.aclose()
        await fetcher.aclose()

    report = build_report(pr, orchestration, judgement, model=client.model,
                          min_confidence=min_confidence,
                          fetch_s=fetch_result.elapsed_s)
    payload = report.model_dump(mode="json")
    payload["ok"] = True
    payload["markdown"] = render_markdown(report)
    payload["provider"] = build_provider_name()
    if payload["provider"] == "fake":
        payload["warning"] = (
            "No model is configured, so an offline stand-in produced this "
            "result. It is not a real review."
        )
    return payload


def _error(kind: str, message: str) -> dict[str, Any]:
    """Return a failure as data.

    Raising would surface as a transport error and tell the calling agent
    nothing it can act on; a typed payload lets it retry or ask the user.
    """
    return {"ok": False, "error": kind, "message": message, "findings": []}


@server.tool(
    name="reviewer_status",
    title="Check the reviewer's configuration",
    description=(
        "Report which model provider the server resolves to and whether a "
        "GitHub token is available, without revealing any secret value. Call "
        "this first when review_pr returns a configuration error."
    ),
)
async def reviewer_status() -> dict[str, Any]:
    """Which provider and credentials are configured. No values are returned."""
    provider = build_provider_name()
    return {
        "ok": True,
        "version": __version__,
        "provider": provider,
        "provider_detail": describe_provider(),
        "model": build_client().model if provider != "fake" else "fake-model",
        "github_token_present": bool(os.environ.get("GITHUB_TOKEN")),
        "cache_dir": str(DiskCache().directory),
        "posts_to_github": False,
        "note": (
            "This server is read-only. Posting a review to GitHub is available "
            "in the CLI only, behind --post and an explicit confirmation."
            if provider != "fake" else
            "No model configured: review_pr would use an offline stand-in and "
            "its output would not be a real review. Set REVIEWER_ENDPOINTS, "
            "ANTHROPIC_API_KEY or OPENAI_API_KEY."
        ),
    }


def main() -> None:
    """Entry point for the `reviewer-mcp` script."""
    # stderr only: stdout carries the JSON-RPC stream, and a stray log line
    # there corrupts the protocol.
    logging.basicConfig(level=os.environ.get("REVIEWER_LOG_LEVEL", "WARNING"))
    server.run("stdio")


if __name__ == "__main__":  # pragma: no cover
    main()
