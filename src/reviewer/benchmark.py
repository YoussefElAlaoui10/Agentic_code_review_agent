"""Benchmark : rejoue la revue sur des PR étiquetées et calcule précision / rappel / F1.

Règle de correspondance (contrat du projet) : un constat est un **vrai positif** s'il
porte sur le même fichier qu'une étiquette, avec des lignes qui se recouvrent à
± `tolerance` lignes (3 par défaut), et la même catégorie. Chaque étiquette et chaque
constat ne sont appariés qu'une fois. Un constat sans ligne (portée fichier, par
exemple « test manquant ») correspond à une étiquette du même fichier et de la même
catégorie, quelle que soit sa ligne.
"""

from __future__ import annotations

import json
import time
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from reviewer.cache import DiskCache
from reviewer.fetch import GitHubClient, local_pull_request
from reviewer.judge import lines_overlap
from reviewer.llm import LLMClient
from reviewer.models import Category, Finding, ReviewReport
from reviewer.orchestrator import ChunkReviewer, make_backend, review_prepared, run_review

CATEGORIES: tuple[Category, ...] = ("bug", "test", "perf", "style")


class Label(BaseModel):
    file: str
    line_start: int | None
    line_end: int | None
    category: Category
    note: str = ""


class Case(BaseModel):
    id: str
    kind: Literal["local", "github"]
    language: str
    title: str = ""
    diff: str | None = None
    pr_url: str | None = None
    source: str = ""
    labels: list[Label] = Field(default_factory=list)


def load_cases(labels_dir: Path) -> list[Case]:
    return [
        Case.model_validate_json(p.read_text(encoding="utf-8"))
        for p in sorted(labels_dir.glob("*.json"))
    ]


# --------------------------------------------------------------------------- appariement


class Match(BaseModel):
    label: Label
    finding: Finding


class CaseOutcome(BaseModel):
    case_id: str
    language: str
    matches: list[Match] = Field(default_factory=list)
    false_positives: list[Finding] = Field(default_factory=list)
    false_negatives: list[Label] = Field(default_factory=list)
    duration_s: float = 0.0
    errors: list[str] = Field(default_factory=list)


def _matches(label: Label, f: Finding, tolerance: int) -> bool:
    if f.file != label.file or f.category != label.category:
        return False
    if f.line_start is None:
        return True
    return lines_overlap((label.line_start, label.line_end), (f.line_start, f.line_end), tolerance)


def match_findings(
    findings: Sequence[Finding], labels: Sequence[Label], tolerance: int = 3
) -> tuple[list[Match], list[Finding], list[Label]]:
    """Apparie constats et étiquettes. Renvoie (vrais positifs, faux positifs, faux négatifs).

    Glouton : chaque étiquette prend le constat compatible le plus confiant encore libre.
    """
    free = sorted(range(len(findings)), key=lambda i: -findings[i].confidence)
    used: set[int] = set()
    matches: list[Match] = []
    misses: list[Label] = []
    for label in labels:
        pick = next(
            (i for i in free if i not in used and _matches(label, findings[i], tolerance)), None
        )
        if pick is None:
            misses.append(label)
        else:
            used.add(pick)
            matches.append(Match(label=label, finding=findings[pick]))
    false_pos = [f for i, f in enumerate(findings) if i not in used]
    return matches, false_pos, misses


# --------------------------------------------------------------------------- métriques


class Scores(BaseModel):
    tp: int = 0
    fp: int = 0
    fn: int = 0

    @property
    def precision(self) -> float | None:
        return self.tp / (self.tp + self.fp) if self.tp + self.fp else None

    @property
    def recall(self) -> float | None:
        return self.tp / (self.tp + self.fn) if self.tp + self.fn else None

    @property
    def f1(self) -> float | None:
        p, r = self.precision, self.recall
        if p is None or r is None or p + r == 0:
            return 0.0 if (p == 0 or r == 0) else None
        return 2 * p * r / (p + r)

    def add(self, other: Scores) -> None:
        self.tp += other.tp
        self.fp += other.fp
        self.fn += other.fn


def scores_of(outcomes: Iterable[CaseOutcome]) -> dict[str, dict[str, Scores]]:
    """Scores globaux, par catégorie et par langage."""
    overall = Scores()
    by_cat: dict[str, Scores] = {c: Scores() for c in CATEGORIES}
    by_lang: dict[str, Scores] = {}
    for o in outcomes:
        lang = by_lang.setdefault(o.language, Scores())
        case = Scores(tp=len(o.matches), fp=len(o.false_positives), fn=len(o.false_negatives))
        overall.add(case)
        lang.add(case)
        for m in o.matches:
            by_cat[m.label.category].tp += 1
        for f in o.false_positives:
            by_cat[f.category].fp += 1
        for lab in o.false_negatives:
            by_cat[lab.category].fn += 1
    return {"global": {"tout": overall}, "catégorie": by_cat, "langage": by_lang}


# --------------------------------------------------------------------------- exécution


async def review_case(
    case: Case,
    root: Path,
    llm: LLMClient | None,
    reviewer: ChunkReviewer,
    *,
    concurrency: int = 3,
    github: GitHubClient | None = None,
) -> ReviewReport:
    if case.kind == "local":
        assert case.diff is not None
        diff = (root / case.diff).read_text(encoding="utf-8")
        pr = local_pull_request(diff, name=case.id, title=case.title)
        return await review_prepared(pr, llm, reviewer=reviewer, concurrency=concurrency)
    assert case.pr_url is not None
    report, _ = await run_review(
        case.pr_url, llm, reviewer=reviewer, github=github, concurrency=concurrency
    )
    return report


async def evaluate(
    cases: Sequence[Case],
    root: Path,
    engine: str,
    *,
    concurrency: int = 3,
    tolerance: int = 3,
    fake_latency: float = 0.0,
    github: GitHubClient | None = None,
    cache: DiskCache | None = None,
) -> list[CaseOutcome]:
    llm, reviewer = make_backend(engine, cache=cache, fake_latency=fake_latency)
    outcomes: list[CaseOutcome] = []
    for case in cases:
        started = time.perf_counter()
        report = await review_case(
            case, root, llm, reviewer, concurrency=concurrency, github=github
        )
        matches, fps, fns = match_findings(report.findings, case.labels, tolerance)
        outcomes.append(
            CaseOutcome(
                case_id=case.id,
                language=case.language,
                matches=matches,
                false_positives=fps,
                false_negatives=fns,
                duration_s=round(time.perf_counter() - started, 3),
                errors=report.errors,
            )
        )
    return outcomes


class TimingPoint(BaseModel):
    case_id: str
    concurrency: int
    chunks: int
    wall_s: float
    sum_s: float

    @property
    def speedup(self) -> float:
        return self.sum_s / self.wall_s if self.wall_s else 0.0


async def timing_study(
    cases: Sequence[Case],
    root: Path,
    *,
    levels: Sequence[int] = (1, 3, 6),
    latency: float = 0.4,
    github: GitHubClient | None = None,
) -> list[TimingPoint]:
    """Séquentiel vs parallèle avec le faux LLM (latence simulée, sans cache)."""
    points: list[TimingPoint] = []
    for case in cases:
        for level in levels:
            llm, reviewer = make_backend("fake", fake_latency=latency)
            report = await review_case(case, root, llm, reviewer, concurrency=level, github=github)
            points.append(
                TimingPoint(
                    case_id=case.id,
                    concurrency=level,
                    chunks=report.stats.chunks_total,
                    wall_s=report.timings.review_s,
                    sum_s=report.timings.review_sum_s,
                )
            )
    return points


# --------------------------------------------------------------------------- rendu


def _pct(value: float | None) -> str:
    return "—" if value is None else f"{value:.2f}"


def scores_table(scores: dict[str, Scores], title: str) -> list[str]:
    rows = [
        f"| {title} | VP | FP | FN | Précision | Rappel | F1 |",
        "|---|---|---|---|---|---|---|",
    ]
    for name, s in scores.items():
        rows.append(
            f"| {name} | {s.tp} | {s.fp} | {s.fn} | {_pct(s.precision)} | "
            f"{_pct(s.recall)} | {_pct(s.f1)} |"
        )
    return rows


def outcomes_to_json(engine: str, outcomes: Sequence[CaseOutcome]) -> str:
    all_scores = scores_of(outcomes)
    payload = {
        "engine": engine,
        "scores": {
            group: {
                name: {
                    **s.model_dump(),
                    "precision": s.precision,
                    "recall": s.recall,
                    "f1": s.f1,
                }
                for name, s in table.items()
            }
            for group, table in all_scores.items()
        },
        "cases": [o.model_dump() for o in outcomes],
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)
