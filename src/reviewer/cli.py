"""CLI : `review <url-de-pr> --concurrency 3 --min-confidence 0.6 --model <nom>`."""

from __future__ import annotations

import asyncio
import logging
from enum import StrEnum
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.logging import RichHandler

from reviewer.cache import DiskCache
from reviewer.fetch import (
    DEFAULT_IGNORE_GLOBS,
    GitHubClient,
    GitHubError,
    commentable_lines,
    parse_pr_url,
)
from reviewer.models import SEVERITY_RANK, ReviewReport
from reviewer.orchestrator import make_backend, run_review
from reviewer.report import build_review_payload, print_card, write_outputs

app = typer.Typer(
    add_completion=False,
    help="Revue de code agentique d'une pull request GitHub.",
    rich_markup_mode="rich",
)
console = Console()
err = Console(stderr=True)


class Provider(StrEnum):
    rules = "rules"
    fake = "fake"
    gemini = "gemini"
    groq = "groq"
    openrouter = "openrouter"
    hetzner = "hetzner"
    ollama = "ollama"
    anthropic = "anthropic"
    openai = "openai"


class Effort(StrEnum):
    low = "low"
    medium = "medium"
    high = "high"
    xhigh = "xhigh"
    max = "max"


class FailOn(StrEnum):
    none = "none"
    low = "low"
    medium = "medium"
    high = "high"


EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_FINDINGS = 0, 1, 2, 3


def should_fail(report: ReviewReport, fail_on: FailOn) -> bool:
    if fail_on is FailOn.none:
        return False
    threshold = SEVERITY_RANK[fail_on.value]
    return any(SEVERITY_RANK[f.severity] <= threshold for f in report.findings)


async def _post(
    gh: GitHubClient, report: ReviewReport, pr_url: str, head_sha: str, patches: dict[str, str]
) -> str:
    commentable = {name: commentable_lines(patch) for name, patch in patches.items()}
    body, comments = build_review_payload(report, commentable)
    return await gh.create_review(
        parse_pr_url(pr_url), commit_id=head_sha, body=body, comments=comments
    )


async def _main(
    pr_url: str,
    *,
    concurrency: int,
    min_confidence: float,
    model: str | None,
    provider: Provider | None,
    effort: Effort,
    judge: bool,
    out_dir: Path,
    use_cache: bool,
    cache_dir: Path,
    ignore: list[str],
    max_chunk_tokens: int,
    context_chars: int,
    fake_latency: float,
    post: bool,
    yes: bool,
    quiet: bool,
) -> ReviewReport:
    gh_cache = DiskCache(cache_dir, "github") if use_cache else None
    llm_cache = DiskCache(cache_dir, "llm") if use_cache else None
    llm, reviewer = make_backend(
        provider.value if provider else None,
        model,
        effort=effort.value,
        cache=llm_cache,
        fake_latency=fake_latency,
    )
    async with GitHubClient(cache=gh_cache) as gh:
        with console.status(f"Revue de {pr_url} (concurrence {concurrency})…", spinner="dots"):
            report, pr = await run_review(
                pr_url,
                llm,
                reviewer=reviewer,
                github=gh,
                concurrency=concurrency,
                min_confidence=min_confidence,
                judge_llm=judge,
                ignore_globs=[*DEFAULT_IGNORE_GLOBS, *ignore],
                max_chunk_tokens=max_chunk_tokens,
                max_context_chars=context_chars,
            )
        if not quiet:
            print_card(report, console)
        json_path, md_path = write_outputs(report, out_dir)
        console.print(f"\n[dim]Rapport écrit dans {json_path} et {md_path}[/dim]")

        if post:
            n = len(report.findings)
            console.print(
                f"\n[bold yellow]--post[/bold yellow] : publication de {n} constat(s) "
                f"en commentaires sur {pr_url} (compte associé à GITHUB_TOKEN)."
            )
            if yes or typer.confirm("Publier cette review sur GitHub ?", default=False):
                patches = {f.filename: f.patch or "" for f in pr.files}
                url = await _post(gh, report, pr_url, pr.info.head_sha, patches)
                console.print(f"[green]Review publiée[/green] : {url}")
            else:
                console.print("Publication annulée : rien n'a été écrit sur GitHub.")
    return report


@app.command()
def review(
    pr_url: Annotated[
        str, typer.Argument(help="URL de la PR, ex. https://github.com/dask/dask/pull/12800")
    ],
    concurrency: Annotated[
        int, typer.Option("--concurrency", "-c", min=1, max=32, help="Reviewers en parallèle.")
    ] = 3,
    min_confidence: Annotated[
        float,
        typer.Option("--min-confidence", min=0.0, max=1.0, help="Seuil de confiance du juge."),
    ] = 0.6,
    model: Annotated[
        str | None,
        typer.Option(
            "--model",
            "-m",
            help="Modèle du LLM (défaut : selon le fournisseur).",
        ),
    ] = None,
    provider: Annotated[
        Provider | None,
        typer.Option(
            "--provider",
            help="Moteur : rules (sans LLM, défaut), fake (simulé), ou un LLM "
            "(gemini, groq, openrouter, hetzner, ollama gratuits ; anthropic, openai payants).",
        ),
    ] = None,
    effort: Annotated[Effort, typer.Option("--effort", help="Effort (Anthropic).")] = Effort.medium,
    judge: Annotated[
        bool, typer.Option("--judge/--no-judge", help="Re-notation par le juge LLM.")
    ] = True,
    out_dir: Annotated[
        Path, typer.Option("--out", "-o", help="Dossier de review.json / review.md.")
    ] = Path("."),
    use_cache: Annotated[
        bool, typer.Option("--cache/--no-cache", help="Cache disque GitHub + LLM.")
    ] = True,
    cache_dir: Annotated[Path, typer.Option("--cache-dir", help="Dossier du cache.")] = Path(
        ".cache"
    ),
    ignore: Annotated[
        list[str] | None,
        typer.Option("--ignore", help="Motif glob supplémentaire à ignorer (répétable)."),
    ] = None,
    max_chunk_tokens: Annotated[
        int, typer.Option("--max-chunk-tokens", min=200, help="Budget par morceau de diff.")
    ] = 3000,
    context_chars: Annotated[
        int,
        typer.Option(
            "--context-chars",
            min=0,
            help="Contexte joint par morceau (fichier, test), en caractères ; 0 = diff seul.",
        ),
    ] = 12_000,
    fake_latency: Annotated[
        float,
        typer.Option(
            "--fake-latency", min=0.0, help="Latence simulée par appel (--provider fake)."
        ),
    ] = 0.5,
    post: Annotated[
        bool,
        typer.Option(
            "--post", help="Publier la review en commentaires sur la PR (demande confirmation)."
        ),
    ] = False,
    yes: Annotated[
        bool, typer.Option("--yes", "-y", help="Ne pas demander confirmation pour --post.")
    ] = False,
    fail_on: Annotated[
        FailOn,
        typer.Option("--fail-on", help="Code de sortie 3 si un constat atteint cette sévérité."),
    ] = FailOn.none,
    quiet: Annotated[bool, typer.Option("--quiet", "-q", help="Pas de carte terminal.")] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Journal détaillé.")] = False,
) -> None:
    """Relit une pull request GitHub et produit une Review Card.

    Variables d'environnement : GITHUB_TOKEN (lecture des PR), LLM_PROVIDER et la clé gratuite
    du fournisseur (GEMINI_API_KEY, GROQ_API_KEY, OPENROUTER_API_KEY, HETZNER_API_KEY).
    """
    logging.basicConfig(
        level=logging.INFO if verbose else logging.WARNING,
        format="%(message)s",
        handlers=[RichHandler(console=err, show_path=False)],
    )
    try:
        parse_pr_url(pr_url)
    except ValueError as exc:
        err.print(f"[red]{exc}[/red]")
        raise typer.Exit(EXIT_USAGE) from exc

    try:
        report = asyncio.run(
            _main(
                pr_url,
                concurrency=concurrency,
                min_confidence=min_confidence,
                model=model,
                provider=provider,
                effort=effort,
                judge=judge,
                out_dir=out_dir,
                use_cache=use_cache,
                cache_dir=cache_dir,
                ignore=ignore or [],
                max_chunk_tokens=max_chunk_tokens,
                context_chars=context_chars,
                fake_latency=fake_latency,
                post=post,
                yes=yes,
                quiet=quiet,
            )
        )
    except ValueError as exc:  # fournisseur / modèle mal configuré
        err.print(f"[red]Configuration : {exc}[/red]")
        raise typer.Exit(EXIT_USAGE) from exc
    except GitHubError as exc:
        err.print(f"[red]GitHub : {exc}[/red]")
        raise typer.Exit(EXIT_ERROR) from exc

    s = report.stats
    if s.chunks_total and s.chunks_failed == s.chunks_total:
        err.print(
            "[red]Tous les reviewers ont échoué.[/red] Vérifier l'accès au LLM "
            "(clé du fournisseur, ex. GEMINI_API_KEY ; Ollama : serveur lancé) "
            "et le détail dans review.md."
        )
        raise typer.Exit(EXIT_ERROR)
    if should_fail(report, fail_on):
        raise typer.Exit(EXIT_FINDINGS)


def main() -> None:  # pragma: no cover
    app()


if __name__ == "__main__":  # pragma: no cover
    main()
