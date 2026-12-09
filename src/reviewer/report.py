"""Review Card : sortie terminal (rich), `review.json` et `review.md`, groupées par catégorie."""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

from rich.console import Console, Group
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from reviewer.models import Category, Finding, ReviewReport
from reviewer.rules import RULES_MODEL
from reviewer.simulated import is_simulated

CATEGORY_ORDER: tuple[Category, ...] = ("bug", "test", "perf", "style")
CATEGORY_LABEL: dict[str, str] = {
    "bug": "Bugs",
    "test": "Tests",
    "perf": "Performance",
    "style": "Style",
}
SEVERITY_LABEL = {"high": "élevée", "medium": "moyenne", "low": "faible"}
SEVERITY_ICON = {"high": "🔴", "medium": "🟠", "low": "🟡"}
SEVERITY_STYLE = {"high": "bold red", "medium": "yellow", "low": "cyan"}


def engine_notice(report: ReviewReport) -> str | None:
    """Avertissement à afficher selon le moteur utilisé (simulé, règles)."""
    if is_simulated(report.model):
        return (
            "RÉSULTATS SIMULÉS : aucun LLM n'a relu ce code. Les constats ci-dessous sont "
            "générés pour la démonstration et ne disent rien de la qualité de la PR."
        )
    if report.model == RULES_MODEL:
        return (
            "Relecteur à règles, sans LLM : seuls des motifs connus sont détectés "
            "(ruff, débogage oublié, exceptions, secrets, tests manquants…) ; "
            "les erreurs de logique lui échappent."
        )
    return None


def location(f: Finding) -> str:
    if f.line_start is None:
        return f.file
    if f.line_end is None or f.line_end == f.line_start:
        return f"{f.file}:{f.line_start}"
    return f"{f.file}:{f.line_start}-{f.line_end}"


def by_category(findings: Iterable[Finding]) -> dict[str, list[Finding]]:
    groups: dict[str, list[Finding]] = {c: [] for c in CATEGORY_ORDER}
    for f in findings:
        groups[f.category].append(f)
    return groups


# --------------------------------------------------------------------------- Markdown


def _md_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", " ")


def render_markdown(report: ReviewReport) -> str:
    s, t = report.stats, report.timings
    groups = by_category(report.findings)
    out: list[str] = [
        "# Revue de code automatisée",
        "",
        *([f"> ⚠️ **{notice}**", ""] if (notice := engine_notice(report)) else []),
        f"**PR :** {report.pr_url}  ",
        f"**Modèle :** `{report.model or '?'}` · prompts `{report.prompt_version or '?'}`  ",
        f"**Constats retenus :** {s.findings_final} (sur {s.findings_raw} proposés, "
        f"{s.findings_dropped} écartés par le juge)",
        "",
        "| Catégorie | 🔴 élevée | 🟠 moyenne | 🟡 faible |",
        "|---|---|---|---|",
    ]
    for cat in CATEGORY_ORDER:
        counts = [sum(1 for f in groups[cat] if f.severity == sev) for sev in SEVERITY_LABEL]
        out.append(f"| {CATEGORY_LABEL[cat]} | {counts[0]} | {counts[1]} | {counts[2]} |")
    out.append("")

    if not report.findings:
        out += ["Aucun problème retenu. ✅", ""]
    for cat in CATEGORY_ORDER:
        if not groups[cat]:
            continue
        out += [f"## {CATEGORY_LABEL[cat]} ({len(groups[cat])})", ""]
        for f in groups[cat]:
            out += [
                f"### {SEVERITY_ICON[f.severity]} {f.title}",
                "",
                f"`{location(f)}` · sévérité **{SEVERITY_LABEL[f.severity]}** · "
                f"confiance {f.confidence:.2f}",
                "",
                f.justification,
                "",
            ]
            if f.suggestion:
                out += [f"**Suggestion :** {f.suggestion}", ""]

    if report.dropped:
        out += [
            "<details>",
            f"<summary>Constats écartés ({len(report.dropped)})</summary>",
            "",
            "| Constat | Emplacement | Motif |",
            "|---|---|---|",
        ]
        out += [
            f"| {_md_cell(d.finding.title)} | `{location(d.finding)}` | {_md_cell(d.reason)} |"
            for d in report.dropped
        ]
        out += ["", "</details>", ""]

    if report.skipped_files:
        out += [
            "<details>",
            f"<summary>Fichiers non relus ({len(report.skipped_files)})</summary>",
            "",
        ]
        out += [f"- `{sk.filename}` : {sk.reason}" for sk in report.skipped_files]
        out += ["", "</details>", ""]

    if report.errors:
        out += ["### Avertissements", ""]
        out += [f"- {_md_cell(e)}" for e in report.errors]
        out.append("")

    speedup = t.review_sum_s / t.review_s if t.review_s else 0.0
    out += [
        "---",
        f"_{s.files_total} fichiers ({s.files_skipped} ignorés), {s.chunks_total} morceaux "
        f"({s.chunks_failed} en échec) · récupération {t.fetch_s:.1f}s, "
        f"reviewers {t.review_s:.1f}s "
        f"(concurrence {t.concurrency}, accélération ×{speedup:.1f}), juge {t.judge_s:.1f}s, "
        f"total {t.total_s:.1f}s · {s.input_tokens} tokens en entrée, "
        f"{s.output_tokens} en sortie._",
        "",
    ]
    return "\n".join(out)


def write_outputs(report: ReviewReport, out_dir: Path | str = ".") -> tuple[Path, Path]:
    """Écrit `review.json` et `review.md` ; renvoie leurs chemins."""
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    json_path = out / "review.json"
    md_path = out / "review.md"
    json_path.write_text(report.model_dump_json(indent=2), encoding="utf-8")
    md_path.write_text(render_markdown(report), encoding="utf-8")
    return json_path, md_path


# --------------------------------------------------------------------------- terminal


def print_card(report: ReviewReport, console: Console | None = None) -> None:
    console = console or Console()
    s, t = report.stats, report.timings

    summary = Text()
    summary.append(f"{report.pr_url}\n", style="bold")
    summary.append(
        f"{s.findings_final} constat(s) retenu(s) sur {s.findings_raw} · "
        f"{s.findings_dropped} écarté(s) · {s.chunks_total} morceau(x), "
        f"{s.chunks_failed} en échec · {t.total_s:.1f}s"
    )
    notice = engine_notice(report)
    if notice:
        style = "bold red" if is_simulated(report.model) else "yellow"
        summary.append(f"\n{notice}", style=style)
    console.print(Panel(summary, title="Review Card", border_style="blue"))

    if not report.findings:
        console.print("[green]Aucun problème retenu.[/green]")
    groups = by_category(report.findings)
    for cat in CATEGORY_ORDER:
        if not groups[cat]:
            continue
        table = Table(show_header=True, header_style="bold", expand=True, show_lines=True)
        table.add_column("Sév.", width=8, no_wrap=True)
        table.add_column("Emplacement", ratio=2, overflow="fold")
        table.add_column("Constat", ratio=5)
        table.add_column("Conf.", width=5, justify="right")
        for f in groups[cat]:
            body = Text(f.title, style="bold")
            body.append(f"\n{f.justification}")
            if f.suggestion:
                body.append(f"\n→ {f.suggestion}", style="green")
            table.add_row(
                Text(SEVERITY_LABEL[f.severity], style=SEVERITY_STYLE[f.severity]),
                location(f),
                body,
                f"{f.confidence:.2f}",
            )
        console.print(
            Group(Text(f"\n{CATEGORY_LABEL[cat]} ({len(groups[cat])})", style="bold"), table)
        )

    if report.errors:
        console.print(f"\n[yellow]{len(report.errors)} avertissement(s)[/yellow] (voir review.md)")


# --------------------------------------------------------------------------- publication


def format_comment(f: Finding) -> str:
    text = (
        f"{SEVERITY_ICON[f.severity]} **{CATEGORY_LABEL[f.category]} — {f.title}** "
        f"(sévérité {SEVERITY_LABEL[f.severity]}, confiance {f.confidence:.2f})\n\n"
        f"{f.justification}"
    )
    if f.suggestion:
        text += f"\n\n**Suggestion :** {f.suggestion}"
    return text


def build_review_payload(
    report: ReviewReport, commentable: dict[str, set[int]]
) -> tuple[str, list[dict[str, object]]]:
    """Prépare le corps et les commentaires en ligne d'une review GitHub.

    Un constat devient un commentaire en ligne si sa dernière ligne figure dans le
    diff ; sinon il est listé dans le corps de la review.
    """
    comments: list[dict[str, object]] = []
    general: list[Finding] = []
    for f in report.findings:
        lines = commentable.get(f.file, set())
        if f.line_end is not None and f.line_end in lines:
            comment: dict[str, object] = {
                "path": f.file,
                "line": f.line_end,
                "side": "RIGHT",
                "body": format_comment(f),
            }
            if f.line_start is not None and f.line_start < f.line_end and f.line_start in lines:
                comment["start_line"] = f.line_start
                comment["start_side"] = "RIGHT"
            comments.append(comment)
        else:
            general.append(f)

    s = report.stats
    body = [
        f"### Revue automatisée : {s.findings_final} constat(s) retenu(s)",
        "",
        *([f"> {notice}", ""] if (notice := engine_notice(report)) else []),
        f"_{s.findings_raw} proposés par les reviewers, {s.findings_dropped} écartés par le juge "
        f"· modèle `{report.model or '?'}`._",
    ]
    if general:
        body += ["", "Constats hors des lignes du diff :", ""]
        body += [f"- `{location(f)}` — {format_comment(f)}" for f in general]
    if not report.findings:
        body += ["", "Aucun problème retenu. ✅"]
    return "\n".join(body), comments
