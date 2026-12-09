"""Carte de revue : terminal (rich), ``review.json``, ``review.md`` et commentaires GitHub."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from .models import Finding, ReviewReport

CATEGORIES: tuple[tuple[str, str], ...] = (
    ("bug", "Bugs"),
    ("test", "Tests"),
    ("perf", "Performance"),
    ("style", "Style"),
)
SEVERITY_STYLE = {"high": "bold red", "medium": "yellow", "low": "cyan"}
SEVERITY_FR = {"high": "haute", "medium": "moyenne", "low": "basse"}


def location(f: Finding) -> str:
    if f.line_start is None:
        return f.file
    if f.line_end in (None, f.line_start):
        return f"{f.file}:{f.line_start}"
    return f"{f.file}:{f.line_start}-{f.line_end}"


def render_terminal(report: ReviewReport, console: Console | None = None) -> None:
    console = console or Console()
    s, t = report.stats, report.timings
    console.print(
        Panel.fit(
            f"[bold]{report.title or report.pr_url}[/bold]\n{report.pr_url}\n"
            f"modèle : {report.model} · prompts : {report.prompt_version} · "
            f"seuil de confiance : {report.min_confidence:.2f}\n"
            f"{s.files_changed} fichier(s) modifié(s), {s.files_skipped} ignoré(s), "
            f"{s.tasks} tâche(s) ({s.tasks_failed} en échec) · {s.raw_findings} constat(s) bruts → "
            f"{s.final_findings} publié(s), {s.dropped} écarté(s)\n"
            f"durée {t.total_s:.1f}s (récupération {t.fetch_s:.1f}s, revue {t.review_s:.1f}s, "
            f"juge {t.judge_s:.1f}s) · concurrence {t.concurrency} · "
            f"{s.llm_calls} appel(s) LLM, {s.input_tokens}+{s.output_tokens} tokens",
            title="Carte de revue",
            border_style="blue",
        )
    )
    if not report.findings:
        console.print("[green]Aucun constat au-dessus du seuil.[/green]")
    for cat, label in CATEGORIES:
        items = [f for f in report.findings if f.category == cat]
        if not items:
            continue
        table = Table(title=f"{label} ({len(items)})", show_lines=True, expand=True)
        table.add_column("Sév.", no_wrap=True)
        table.add_column("Emplacement", overflow="fold")
        table.add_column("Constat", ratio=3)
        table.add_column("Conf.", justify="right", no_wrap=True)
        for f in items:
            body = f"[bold]{f.title}[/bold]\n{f.justification}"
            if f.suggestion:
                body += f"\n[dim]Suggestion : {f.suggestion}[/dim]"
            table.add_row(
                f"[{SEVERITY_STYLE[f.severity]}]{SEVERITY_FR[f.severity]}[/]",
                location(f),
                body,
                f"{f.confidence:.2f}",
            )
        console.print(table)
    for w in report.warnings:
        console.print(f"[yellow]⚠ {w}[/yellow]")


def to_markdown(report: ReviewReport) -> str:
    s, t = report.stats, report.timings
    lines = [
        f"# Revue de code : {report.title or report.pr_url}",
        "",
        f"- PR : {report.pr_url}",
        f"- Modèle : `{report.model}`, prompts `{report.prompt_version}`, "
        f"seuil de confiance {report.min_confidence:.2f}",
        f"- {s.files_changed} fichier(s) modifié(s), {s.files_skipped} ignoré(s), "
        f"{s.tasks} tâche(s) de revue ({s.tasks_failed} en échec)",
        f"- {s.raw_findings} constat(s) bruts, {s.final_findings} publié(s), {s.dropped} écarté(s)",
        f"- Durée {t.total_s:.1f}s (revue {t.review_s:.1f}s avec concurrence {t.concurrency}), "
        f"{s.llm_calls} appel(s) LLM",
        "",
    ]
    if not report.findings:
        lines += ["Aucun constat au-dessus du seuil.", ""]
    for cat, label in CATEGORIES:
        items = [f for f in report.findings if f.category == cat]
        if not items:
            continue
        lines += [f"## {label} ({len(items)})", ""]
        for f in items:
            lines += [
                f"### [{SEVERITY_FR[f.severity]}] {f.title}",
                "",
                f"`{location(f)}` · confiance {f.confidence:.2f}",
                "",
                f.justification,
                "",
            ]
            if f.suggestion:
                lines += [f"**Suggestion :** {f.suggestion}", ""]
    if report.dropped:
        lines += ["## Constats écartés", ""]
        lines += [
            f"- `{location(d.finding)}` {d.finding.title} : {d.reason}" for d in report.dropped
        ]
        lines.append("")
    if report.skipped_files:
        lines += ["## Fichiers ignorés", ""]
        lines += [f"- `{s_.filename}` : {s_.reason}" for s_ in report.skipped_files]
        lines.append("")
    if report.warnings:
        lines += ["## Avertissements", ""] + [f"- {w}" for w in report.warnings] + [""]
    return "\n".join(lines)


def write_outputs(report: ReviewReport, out_dir: Path) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path, md_path = out_dir / "review.json", out_dir / "review.md"
    json_path.write_text(report.model_dump_json(indent=2), encoding="utf-8")
    md_path.write_text(to_markdown(report), encoding="utf-8")
    return json_path, md_path


def github_comments(report: ReviewReport) -> list[dict[str, Any]]:
    """Commentaires en ligne pour ``POST /pulls/{n}/reviews`` (constats localisés seulement)."""
    comments: list[dict[str, Any]] = []
    for f in report.findings:
        if f.line_start is None:
            continue
        body = (
            f"**[{f.category} · {SEVERITY_FR[f.severity]}] {f.title}**\n\n{f.justification}"
            + (f"\n\n**Suggestion :** {f.suggestion}" if f.suggestion else "")
            + f"\n\n_confiance {f.confidence:.2f}_"
        )
        c: dict[str, Any] = {
            "path": f.file,
            "line": f.line_end or f.line_start,
            "side": "RIGHT",
            "body": body,
        }
        if f.line_end and f.line_end != f.line_start:
            c["start_line"], c["start_side"] = f.line_start, "RIGHT"
        comments.append(c)
    return comments
