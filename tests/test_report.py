"""Tests de la Review Card et de la chaîne complète (GitHub et LLM simulés)."""

import json
from pathlib import Path
from typing import Any

import httpx
import respx
from rich.console import Console

from reviewer.fetch import API_ROOT, GitHubClient
from reviewer.models import DroppedFinding, Finding, ReviewReport, SkippedFile
from reviewer.orchestrator import review_pull_request
from reviewer.report import print_card, render_markdown, write_outputs

from .fakes import FakeLLM, finding, findings_json


def F(**kw: Any) -> Finding:
    return Finding.model_validate(finding(**kw))


def sample_report() -> ReviewReport:
    return ReviewReport(
        pr_url="https://github.com/o/r/pull/1",
        findings=[
            F(severity="high", category="bug", title="Division par zéro"),
            F(severity="medium", category="test", title="Cas count=0 non testé", line_start=None),
            F(severity="low", category="style", title="Nom | trompeur", line_start=5, line_end=9),
        ],
        dropped=[DroppedFinding(finding=F(title="Faux positif"), reason="juge : pas prouvé")],
        skipped_files=[SkippedFile(filename="uv.lock", reason="ignoré par le motif '*.lock'")],
        errors=["pkg/x.py#1/1 : LLMTransientError : échec"],
        model="fake-model",
    )


def test_markdown_groupe_par_categorie() -> None:
    md = render_markdown(sample_report())
    assert md.index("## Bugs") < md.index("## Tests") < md.index("## Style")
    assert "## Performance" not in md
    assert "| Bugs | 1 | 0 | 0 |" in md and "| Style | 0 | 0 | 1 |" in md
    assert "`pkg/core.py:3`" in md and "`pkg/core.py:5-9`" in md
    assert "`pkg/core.py` · sévérité **moyenne**" in md  # constat sans ligne
    assert "**Suggestion :**" in md
    assert "Constats écartés (1)" in md and "juge : pas prouvé" in md
    assert "uv.lock" in md and "Avertissements" in md
    assert "### 🟡 Nom | trompeur" in md  # titre hors tableau : pas d'échappement


def test_markdown_sans_constat() -> None:
    md = render_markdown(ReviewReport(pr_url="u"))
    assert "Aucun problème retenu" in md


def test_ecriture_des_fichiers(tmp_path: Path) -> None:
    json_path, md_path = write_outputs(sample_report(), tmp_path)
    data = json.loads(json_path.read_text(encoding="utf-8"))
    assert data["pr_url"] == "https://github.com/o/r/pull/1" and len(data["findings"]) == 3
    assert ReviewReport.model_validate(data).findings[0].title == "Division par zéro"
    assert md_path.read_text(encoding="utf-8").startswith("# Revue de code automatisée")


def test_carte_terminal() -> None:
    console = Console(record=True, width=120)
    print_card(sample_report(), console)
    text = console.export_text()
    assert "Review Card" in text and "Division par zéro" in text
    assert text.index("Bugs (1)") < text.index("Tests (1)") < text.index("Style (1)")
    assert "1 avertissement(s)" in text


# --------------------------------------------------------------- chaîne complète


PATCH = "@@ -1,2 +1,3 @@\n def mean(total, count):\n+    return total / count\n x = 1"


@respx.mock
async def test_chaine_complete() -> None:
    respx.get(f"{API_ROOT}/repos/o/r/pulls/5").mock(
        return_value=httpx.Response(
            200, json={"title": "Simplifie", "body": "", "head": {"sha": "h"}, "base": {"sha": "b"}}
        )
    )
    respx.get(f"{API_ROOT}/repos/o/r/pulls/5/files").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "filename": "pkg/core.py",
                    "status": "modified",
                    "additions": 1,
                    "deletions": 0,
                    "patch": PATCH,
                },
                {
                    "filename": "uv.lock",
                    "status": "modified",
                    "additions": 9,
                    "deletions": 9,
                    "patch": "@@ -1 +1 @@\n-a\n+b",
                },
            ],
        )
    )
    respx.get(url__startswith=f"{API_ROOT}/repos/o/r/contents/").mock(
        return_value=httpx.Response(404)
    )

    def respond(system: str, user: str) -> str:
        if "juge final" in system:
            return json.dumps(
                {
                    "verdicts": [
                        {
                            "id": 0,
                            "keep": True,
                            "duplicate_of": None,
                            "confidence": 0.92,
                            "severity": "high",
                            "reason": "prouvé par le diff",
                        },
                        {
                            "id": 1,
                            "keep": False,
                            "duplicate_of": None,
                            "confidence": 0.5,
                            "severity": "low",
                            "reason": "spéculatif",
                        },
                    ]
                }
            )
        return findings_json(
            finding(line_start=2, line_end=2, confidence=0.8),
            finding(
                line_start=3,
                line_end=3,
                category="style",
                title="Nom x peu clair",
                justification="`x = 1` n'explique rien.",
                confidence=0.65,
            ),
        )

    llm = FakeLLM([respond, respond])
    async with httpx.AsyncClient(base_url=API_ROOT) as http:
        report = await review_pull_request(
            "https://github.com/o/r/pull/5", llm, github=GitHubClient(token="t", http=http)
        )
    assert [f.title for f in report.findings] == ["Division par zéro possible"]
    assert report.findings[0].confidence == 0.92
    assert report.stats.findings_raw == 2 and report.stats.findings_final == 1
    assert report.stats.findings_dropped == 1 and report.dropped[0].reason == "juge : spéculatif"
    assert [s.filename for s in report.skipped_files] == ["uv.lock"]
    assert report.stats.input_tokens == 200 and report.timings.total_s > 0
    assert report.prompt_version and "juge:" in report.prompt_version
