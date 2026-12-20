"""Interface en ligne de commande : ``review <URL de PR> [options]``."""

from __future__ import annotations

import asyncio
import logging
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Annotated, cast

import typer
from rich.console import Console

from .fetch import GitHubSource, LocalSource, RepoSource
from .judge import JudgeMode
from .llm import LLMClient, LLMError, make_llm
from .mock import heuristic_llm
from .models import ReviewReport
from .pipeline import review
from .report import github_comments, render_terminal, write_outputs
from .tools import mcp_code_tools

app = typer.Typer(add_completion=False, help="Revue de code agentique d'une pull request GitHub.")
console = Console()


def build_llm(provider: str, model: str | None, use_cache: bool) -> LLMClient:
    if provider == "mock":
        return heuristic_llm()
    return make_llm(provider, model, use_cache=use_cache)


@app.command()
def main(
    pr_url: Annotated[
        str | None,
        typer.Argument(help="URL de la PR (https://github.com/owner/repo/pull/N ou owner/repo#N)"),
    ] = None,
    concurrency: Annotated[
        int, typer.Option("--concurrency", "-c", min=1, max=32, help="Reviewers en parallèle")
    ] = 3,
    min_confidence: Annotated[
        float, typer.Option(min=0.0, max=1.0, help="Seuil de confiance des constats publiés")
    ] = 0.6,
    model: Annotated[
        str | None,
        typer.Option(help="Modèle des reviewers (défaut : claude-opus-5-5 ; ollama : qwen3.5:9b)"),
    ] = None,
    provider: Annotated[
        str,
        typer.Option(
            envvar="LLM_PROVIDER",
            help="anthropic | openai | ollama (modèle local) | mock (heuristique)",
        ),
    ] = "anthropic",
    out: Annotated[Path, typer.Option(help="Dossier de sortie (review.json, review.md)")] = Path(
        "out"
    ),
    diff: Annotated[
        Path | None, typer.Option(help="Mode local : fichier .diff à revoir (au lieu d'une URL)")
    ] = None,
    repo: Annotated[
        Path | None, typer.Option(help="Mode local : dossier du dépôt après changement")
    ] = None,
    judge_llm: Annotated[
        bool,
        typer.Option("--judge-llm/--no-judge-llm", help="Réévaluer les constats avec le juge LLM"),
    ] = True,
    judge_provider: Annotated[
        str | None, typer.Option(help="Fournisseur du juge (défaut : celui des reviewers)")
    ] = None,
    judge_model: Annotated[
        str | None,
        typer.Option(help="Modèle du juge, p. ex. un modèle plus grand (défaut : --model)"),
    ] = None,
    judge_context: Annotated[
        bool,
        typer.Option(
            "--judge-context/--no-judge-context",
            help="Donner au juge un extrait du fichier autour de chaque constat",
        ),
    ] = False,
    judge_mode: Annotated[
        str,
        typer.Option(
            help="filtre : le juge peut rejeter ; moyenne : confiance = moyenne relecteur/juge"
        ),
    ] = "filtre",
    mcp_tools: Annotated[
        bool,
        typer.Option(
            "--mcp-tools/--no-mcp-tools",
            help="Mode local : outils des reviewers via le serveur MCP outils-de-code",
        ),
    ] = False,
    timeout: Annotated[
        float, typer.Option(min=1.0, help="Délai maximal par appel LLM, en secondes")
    ] = 180.0,
    cache: Annotated[
        bool, typer.Option("--cache/--no-cache", help="Cache disque des réponses LLM")
    ] = True,
    post: Annotated[
        bool,
        typer.Option(
            help="Publier les constats en commentaires de revue sur la PR (demande confirmation)"
        ),
    ] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v")] = False,
) -> None:
    """Revoit une PR : orchestrateur → reviewers parallèles → juge → carte de revue."""
    logging.basicConfig(
        level=logging.INFO if verbose else logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )
    source: RepoSource
    if diff is not None:
        if repo is None:
            raise typer.BadParameter("--diff exige aussi --repo")
        source = LocalSource(diff, repo)
    elif pr_url:
        try:
            source = GitHubSource(pr_url)
        except ValueError as exc:
            raise typer.BadParameter(str(exc)) from exc
    else:
        raise typer.BadParameter("donner une URL de PR, ou --diff et --repo")
    if mcp_tools and repo is None:
        raise typer.BadParameter("--mcp-tools exige le mode local (--diff et --repo)")
    if judge_mode not in ("filtre", "moyenne"):
        raise typer.BadParameter("--judge-mode doit valoir 'filtre' ou 'moyenne'")
    if post and not isinstance(source, GitHubSource):
        raise typer.BadParameter("--post n'est possible qu'avec une URL de PR GitHub")
    try:
        llm = build_llm(provider.lower(), model, cache)
        judge = None
        if judge_provider or judge_model:
            judge = build_llm((judge_provider or provider).lower(), judge_model or model, cache)
    except LLMError as exc:
        console.print(f"[red]Configuration LLM invalide : {exc}[/red]")
        raise typer.Exit(2) from exc
    if provider.lower() == "mock":
        console.print("[yellow]Mode mock : règles heuristiques, aucun LLM n'est appelé.[/yellow]")

    report = asyncio.run(
        _run(
            source,
            llm,
            concurrency,
            min_confidence,
            judge_llm,
            judge,
            timeout,
            judge_context,
            cast(JudgeMode, judge_mode),
            repo if mcp_tools else None,
        )
    )
    render_terminal(report, console)
    json_path, md_path = write_outputs(report, out)
    console.print(f"Écrit : {json_path} et {md_path}")
    if report.stats.tasks and report.stats.tasks_failed == report.stats.tasks:
        console.print(
            "[red]Toutes les tâches de revue ont échoué (clé d'API ? réseau ?). "
            "Vérifier le fournisseur (clé d'API, ou Ollama lancé ?).[/red]"
        )
        raise typer.Exit(1)
    if post:
        assert isinstance(source, GitHubSource)
        _post(source, report)


async def _run(
    source: RepoSource,
    llm: LLMClient,
    concurrency: int,
    min_confidence: float,
    use_judge_llm: bool,
    judge: LLMClient | None = None,
    timeout: float = 180.0,
    judge_context: bool = False,
    judge_mode: JudgeMode = "filtre",
    mcp_root: Path | None = None,
) -> ReviewReport:
    try:
        async with AsyncExitStack() as stack:
            tools = await stack.enter_async_context(mcp_code_tools(mcp_root)) if mcp_root else None
            return await review(
                source,
                llm,
                concurrency=concurrency,
                min_confidence=min_confidence,
                use_judge_llm=use_judge_llm,
                judge_llm=judge,
                timeout=timeout,
                judge_context=judge_context,
                judge_mode=judge_mode,
                tools=tools,
            )
    finally:
        if isinstance(source, GitHubSource):
            await source.client.aclose()


def _post(source: GitHubSource, report: ReviewReport) -> None:
    comments = github_comments(report)
    if not comments:
        console.print("Rien à publier (aucun constat localisé).")
        return
    if not source.client.has_token:
        console.print("[red]--post exige GITHUB_TOKEN.[/red]")
        raise typer.Exit(2)
    if not typer.confirm(
        f"Publier {len(comments)} commentaire(s) sur {source.url} ?", default=False
    ):
        console.print("Publication annulée.")
        return
    body = (
        f"Revue automatique ({report.model}) : {len(report.findings)} constat(s) au-dessus "
        f"du seuil {report.min_confidence:.2f}."
    )

    async def go() -> str:
        try:
            return await source.post_review(body, comments)
        finally:
            await source.client.aclose()

    from .fetch import GitHubClient

    source.client = GitHubClient()  # le client précédent est fermé
    console.print(f"Publié : {asyncio.run(go())}")


if __name__ == "__main__":  # pragma: no cover
    app()
