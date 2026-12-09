"""Serveur MCP (SDK officiel ``mcp`` 2.x : ``MCPServer``, ex-FastMCP) exposant la revue.

Outil : ``review_pr(pr_url, min_confidence)`` → ``ReviewReport`` (sortie structurée).
Lancement : ``uv run review-mcp`` (transport stdio). Le fournisseur LLM est choisi par
``LLM_PROVIDER`` comme pour la CLI. Rien n'est écrit sur stdout hors protocole.
"""

from __future__ import annotations

import os

from mcp.server.mcpserver import MCPServer

from .fetch import GitHubSource, RepoSource
from .llm import LLMClient, make_llm
from .mock import heuristic_llm
from .models import ReviewReport
from .pipeline import review

server = MCPServer(
    name="revue-de-code",
    instructions=(
        "Revue de code agentique d'une pull request GitHub : reviewers parallèles puis juge. "
        "Renvoie des constats structurés (bug, style, test, perf) avec sévérité et confiance."
    ),
)


def _source_for(pr_url: str) -> RepoSource:
    return GitHubSource(pr_url)


def _llm() -> LLMClient:
    provider = os.environ.get("LLM_PROVIDER", "anthropic").lower()
    return (
        heuristic_llm()
        if provider == "mock"
        else make_llm(provider, os.environ.get("REVIEWER_MODEL"))
    )


@server.tool(
    description=(
        "Revoit une pull request GitHub (URL https://github.com/owner/repo/pull/N) et renvoie "
        "le rapport : constats publiés au-dessus de min_confidence, constats écartés avec "
        "leur motif, statistiques et temps."
    )
)
async def review_pr(pr_url: str, min_confidence: float = 0.6) -> ReviewReport:
    if not 0.0 <= min_confidence <= 1.0:
        raise ValueError("min_confidence doit être entre 0 et 1")
    source = _source_for(pr_url)
    concurrency = int(os.environ.get("REVIEWER_CONCURRENCY", "3"))
    try:
        return await review(source, _llm(), concurrency=concurrency, min_confidence=min_confidence)
    finally:
        if isinstance(source, GitHubSource):
            await source.client.aclose()


def main() -> None:
    server.run()


if __name__ == "__main__":  # pragma: no cover
    main()
