"""Hito 4 : juge (fusion, réévaluation, filtre, tri), carte de revue et chaîne complète."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from rich.console import Console

from reviewer.fetch import LocalSource
from reviewer.judge import build_judge_message, dedupe, excerpt_around, judge, on_changed_lines
from reviewer.llm import LLMError, LLMMessage, LLMResult, MockLLM
from reviewer.models import Finding, ReviewReport
from reviewer.pipeline import review
from reviewer.report import github_comments, render_terminal, to_markdown, write_outputs

PATCH = "@@ -10,2 +10,3 @@ def f():\n     a = 1\n+    b = a / 0\n     return a"


def F(**kw: Any) -> Finding:
    base: dict[str, Any] = {
        "file": "a.py",
        "line_start": 11,
        "line_end": 11,
        "severity": "high",
        "category": "bug",
        "title": "Division par zéro",
        "justification": "b = a / 0 lève ZeroDivisionError",
        "confidence": 0.8,
    }
    base.update(kw)
    return Finding(**base)


def test_dedupe_keeps_best_and_explains() -> None:
    a = F(confidence=0.7)
    b = F(confidence=0.9, line_start=10, line_end=12, title="Division par 0 garantie")
    c = F(file="b.py")
    d = F(
        category="style",
        title="Nom peu clair",
        justification="variable b",
        line_start=30,
        line_end=30,
    )
    kept, dropped = dedupe([a, b, c, d])
    assert len(kept) == 3 and b in kept and a not in kept
    assert dropped[0].finding == a and "doublon" in dropped[0].reason


def test_on_changed_lines() -> None:
    assert on_changed_lines(F(), PATCH)
    assert not on_changed_lines(F(line_start=200, line_end=200), PATCH)


async def test_judge_without_llm_filters_and_sorts() -> None:
    findings = [
        F(severity="low", category="style", title="s", line_start=1, line_end=1, confidence=0.9),
        F(confidence=0.65),
        F(file="b.py", confidence=0.4),
        F(file="c.py", severity="medium", confidence=0.95),
    ]
    res = await judge(findings, {"a.py": PATCH}, None, min_confidence=0.6)
    assert [(f.file, f.severity) for f in res.findings] == [
        ("a.py", "high"),
        ("c.py", "medium"),
        ("a.py", "low"),
    ]
    assert any("seuil" in d.reason for d in res.dropped)


def judge_llm(verdicts: list[dict[str, Any]]) -> MockLLM:
    return MockLLM(lambda _s, _m: json.dumps({"verdicts": verdicts}))


async def test_judge_llm_rescores_and_rejects() -> None:
    findings = [F(), F(file="b.py", title="Spéculatif")]
    llm = judge_llm(
        [
            {"id": 0, "keep": True, "confidence": 0.95, "severity": "high", "reason": "confirmé"},
            {"id": 1, "keep": False, "confidence": 0.1, "reason": "aucune preuve"},
        ]
    )
    res = await judge(findings, {"a.py": PATCH}, llm, min_confidence=0.6)
    assert [f.confidence for f in res.findings] == [0.95]
    assert res.dropped[0].reason == "rejeté par le juge : aucune preuve"


async def test_judge_llm_lowering_confidence_drops_below_threshold() -> None:
    llm = judge_llm([{"id": 0, "keep": True, "confidence": 0.3, "reason": "douteux"}])
    res = await judge([F()], {}, llm, min_confidence=0.6)
    assert res.findings == [] and "seuil" in res.dropped[0].reason


def test_excerpt_around_merges_and_numbers() -> None:
    content = "\n".join(f"l{i}" for i in range(1, 101))
    lines = excerpt_around(content, [(10, 10), (14, 15), (90, 90)], radius=2).splitlines()
    assert lines[0] == "    8 | l8" and lines[-1] == "   92 | l92"
    assert lines.count("   ...") == 1 and not any(" 50 |" in x for x in lines)


def test_judge_message_includes_excerpt_only_when_files_given() -> None:
    files = {"a.py": "\n".join(f"x{i}" for i in range(1, 21))}
    msg = build_judge_message([F()], {"a.py": PATCH}, files)
    assert "Extrait de a.py" in msg and "   11 | x11" in msg
    assert "Extrait" not in build_judge_message([F()], {"a.py": PATCH})


async def test_judge_mode_moyenne_averages_instead_of_rejecting() -> None:
    doubt = [{"id": 0, "keep": False, "confidence": 0.5, "reason": "douteux"}]
    res = await judge([F(confidence=0.9)], {}, judge_llm(doubt), mode="moyenne")
    assert [f.confidence for f in res.findings] == [0.7]
    res = await judge([F(confidence=0.9)], {}, judge_llm(doubt))
    assert res.findings == [] and "rejeté par le juge" in res.dropped[0].reason
    sure_wrong = [{"id": 0, "keep": False, "confidence": 0.9, "reason": "faux, j'en suis sûr"}]
    res = await judge([F(confidence=0.9)], {}, judge_llm(sure_wrong), mode="moyenne")
    assert res.findings == [] and res.dropped[0].finding.confidence == 0.5
    wrong = [{"id": 0, "keep": False, "confidence": 0.1, "reason": "faux"}]
    res = await judge([F(confidence=0.9)], {}, judge_llm(wrong), mode="moyenne")
    assert res.findings == [] and "moyenne relecteur/juge" in res.dropped[0].reason


async def test_judge_falls_back_on_llm_failure() -> None:
    class Down:
        model = "down"

        async def complete(
            self, system: str, messages: Sequence[LLMMessage], max_tokens: int = 16000
        ) -> LLMResult:
            raise LLMError("401")

    res = await judge([F()], {}, Down(), min_confidence=0.6)
    assert len(res.findings) == 1 and "indisponible" in res.warnings[0]
    garbage = MockLLM(lambda _s, _m: "pas de json")
    res2 = await judge([F()], {}, garbage, min_confidence=0.6)
    assert len(res2.findings) == 1 and garbage.calls == 2 and "invalide" in res2.warnings[0]


def sample_report() -> ReviewReport:
    return ReviewReport(
        pr_url="https://github.com/o/r/pull/1",
        title="Ajoute b",
        model="mock",
        findings=[
            F(suggestion="Tester a avant de diviser"),
            F(
                file="t.py",
                category="test",
                severity="medium",
                title="Pas de test",
                line_start=None,
            ),
        ],
    )


def test_markdown_grouped_by_category(tmp_path: Path) -> None:
    md = to_markdown(sample_report())
    assert md.index("## Bugs (1)") < md.index("## Tests (1)")
    assert "`a.py:11`" in md and "**Suggestion :**" in md
    j, m = write_outputs(sample_report(), tmp_path)
    assert ReviewReport.model_validate_json(j.read_text(encoding="utf-8")).findings
    assert m.read_text(encoding="utf-8").startswith("# Revue de code")


def test_terminal_card_and_github_comments() -> None:
    console = Console(record=True, width=120)
    render_terminal(sample_report(), console)
    out = console.export_text()
    assert "Carte de revue" in out and "Division par zéro" in out
    comments = github_comments(sample_report())
    assert len(comments) == 1 and comments[0]["line"] == 11 and comments[0]["side"] == "RIGHT"


async def test_end_to_end_pipeline_offline(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.py").write_text(
        "def f():\n    a = 1\n    b = a / 0\n    return a\n", encoding="utf-8"
    )
    diff = (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,3 +1,4 @@\n def f():\n"
        "     a = 1\n+    b = a / 0\n     return a\n"
    )
    (tmp_path / "c.diff").write_text(diff, encoding="utf-8")

    def responder(system: str, messages: Sequence[LLMMessage]) -> str:
        if "juge" in system:
            return json.dumps(
                {"verdicts": [{"id": 0, "keep": True, "confidence": 0.9, "reason": "ok"}]}
            )
        return json.dumps(
            {
                "findings": [
                    {
                        "file": "a.py",
                        "line_start": 3,
                        "line_end": 3,
                        "severity": "high",
                        "category": "bug",
                        "title": "Division par zéro",
                        "justification": "`b = a / 0`",
                        "confidence": 0.8,
                    },
                    {
                        "file": "a.py",
                        "line_start": 3,
                        "line_end": 3,
                        "severity": "low",
                        "category": "bug",
                        "title": "Division par zéro (bis)",
                        "justification": "`b = a / 0` plante",
                        "confidence": 0.5,
                    },
                ]
            }
        )

    llm = MockLLM(responder)
    report = await review(LocalSource(tmp_path / "c.diff", repo), llm, concurrency=3)
    assert report.stats.raw_findings == 2 and report.stats.final_findings == 1
    assert report.findings[0].confidence == 0.9
    assert report.stats.llm_calls == 2 and report.timings.total_s >= report.timings.review_s
    assert "doublon" in report.dropped[0].reason
