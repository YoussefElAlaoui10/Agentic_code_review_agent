"""Outils du benchmark : construction des cas (bugs injectés), appariement, métriques.

Un cas ``bench/labels/<id>.json`` décrit des mutations textuelles exactes appliquées à une
copie d'un projet de ``targets/``. Les étiquettes attendues sont rattachées à une mutation :
leurs lignes sont calculées à partir de la mutation réellement appliquée, jamais ajustées.

Règle d'appariement : même fichier, recouvrement des lignes à ±3, même catégorie
→ vrai positif (appariement glouton un-pour-un).
"""

from __future__ import annotations

import difflib
import json
import shutil
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field

from .models import Category, Finding

LINE_TOLERANCE = 3
CATEGORIES: tuple[str, ...] = ("bug", "test", "perf", "style")


class Mutation(BaseModel):
    file: str
    find: str
    replace: str


class Expected(BaseModel):
    mutation: int
    category: Category
    note: str = ""


class Case(BaseModel):
    id: str
    kind: Literal["injected", "github"] = "injected"
    # dev : cas vus pendant la mise au point des prompts ; test : cas mis de côté, jamais
    # utilisés pour ajuster quoi que ce soit (mesure honnête de la généralisation).
    split: Literal["dev", "test"] = "dev"
    target: str = ""
    title: str = ""
    pr_url: str | None = None
    annotator: str = ""
    mutations: list[Mutation] = Field(default_factory=list)
    expected: list[Expected] = Field(default_factory=list)


class Label(BaseModel):
    file: str
    line_start: int
    line_end: int
    category: Category
    note: str = ""


def load_cases(labels_dir: Path) -> list[Case]:
    return [
        Case.model_validate_json(p.read_text(encoding="utf-8"))
        for p in sorted(labels_dir.glob("*.json"))
    ]


@dataclass
class BuiltCase:
    case: Case
    diff_path: Path
    repo_dir: Path
    labels: list[Label]


def _apply(text: str, m: Mutation) -> tuple[str, tuple[int, int]]:
    eol = "\r\n" if "\r\n" in text else "\n"
    find, repl = m.find.replace("\n", eol), m.replace.replace("\n", eol)
    count = text.count(find)
    if count != 1:
        raise ValueError(f"motif présent {count} fois dans {m.file} : {m.find[:60]!r}")
    pos = text.index(find)
    start = text.count(eol, 0, pos) + 1
    added = repl.count(eol) + (0 if repl.endswith(eol) else 1) if repl else 0
    end = start + max(added, 1) - 1
    return text.replace(find, repl), (start, end)


def unified_diff(path: str, before: str, after: str) -> str:
    lines = difflib.unified_diff(
        before.splitlines(),
        after.splitlines(),
        fromfile=f"a/{path}",
        tofile=f"b/{path}",
        lineterm="",
        n=3,
    )
    return f"diff --git a/{path} b/{path}\n" + "\n".join(lines) + "\n"


def build_case(case: Case, targets_dir: Path, work_dir: Path) -> BuiltCase:
    """Copie la cible, applique les mutations, écrit le diff ; renvoie les étiquettes."""
    repo = work_dir / case.id / "repo"
    if repo.exists():
        shutil.rmtree(repo)
    shutil.copytree(targets_dir / case.target, repo)
    originals: dict[str, str] = {}
    spans: list[tuple[int, int]] = []
    for m in case.mutations:
        path = repo / m.file
        with open(path, encoding="utf-8", newline="") as fh:
            text = fh.read()
        originals.setdefault(m.file, text)
        new_text, span = _apply(text, m)
        spans.append(span)
        with open(path, "w", encoding="utf-8", newline="") as fh:
            fh.write(new_text)
    diff = ""
    for rel, before in originals.items():
        with open(repo / rel, encoding="utf-8", newline="") as fh:
            diff += unified_diff(rel, before, fh.read())
    diff_path = work_dir / case.id / "pr.diff"
    diff_path.write_text(diff, encoding="utf-8")
    labels = [
        Label(
            file=case.mutations[e.mutation].file,
            line_start=spans[e.mutation][0],
            line_end=spans[e.mutation][1],
            category=e.category,
            note=e.note,
        )
        for e in case.expected
    ]
    return BuiltCase(case=case, diff_path=diff_path, repo_dir=repo, labels=labels)


def matches(f: Finding, label: Label, tolerance: int = LINE_TOLERANCE) -> bool:
    if f.file != label.file or f.category != label.category or f.line_start is None:
        return False
    end = f.line_end if f.line_end is not None else f.line_start
    return f.line_start <= label.line_end + tolerance and label.line_start <= end + tolerance


@dataclass
class Score:
    tp: int = 0
    fp: int = 0
    fn: int = 0
    by_category: dict[str, list[int]] = field(
        default_factory=lambda: {c: [0, 0, 0] for c in CATEGORIES}
    )

    @staticmethod
    def prf(tp: int, fp: int, fn: int) -> tuple[float, float, float]:
        p = tp / (tp + fp) if tp + fp else 0.0
        r = tp / (tp + fn) if tp + fn else 0.0
        f1 = 2 * p * r / (p + r) if p + r else 0.0
        return p, r, f1

    @property
    def precision(self) -> float:
        return self.prf(self.tp, self.fp, self.fn)[0]

    @property
    def recall(self) -> float:
        return self.prf(self.tp, self.fp, self.fn)[1]

    @property
    def f1(self) -> float:
        return self.prf(self.tp, self.fp, self.fn)[2]

    def add(self, other: Score) -> None:
        self.tp += other.tp
        self.fp += other.fp
        self.fn += other.fn
        for c in CATEGORIES:
            for i in range(3):
                self.by_category[c][i] += other.by_category[c][i]

    def to_dict(self) -> dict[str, object]:
        return {
            "tp": self.tp,
            "fp": self.fp,
            "fn": self.fn,
            "precision": round(self.precision, 3),
            "recall": round(self.recall, 3),
            "f1": round(self.f1, 3),
            "by_category": {
                c: dict(
                    zip(
                        ("tp", "fp", "fn", "precision", "recall", "f1"),
                        (*v, *(round(x, 3) for x in self.prf(*v))),
                        strict=True,
                    )
                )
                for c, v in self.by_category.items()
            },
        }


def score(
    findings: Iterable[Finding], labels: Sequence[Label], tolerance: int = LINE_TOLERANCE
) -> Score:
    """Appariement glouton : chaque étiquette est prise au plus une fois."""
    s = Score()
    remaining = list(labels)
    for f in sorted(findings, key=lambda x: -x.confidence):
        hit = next((lab for lab in remaining if matches(f, lab, tolerance)), None)
        if hit is not None:
            remaining.remove(hit)
            s.tp += 1
            s.by_category[hit.category][0] += 1
        else:
            s.fp += 1
            s.by_category[f.category][1] += 1
    for lab in remaining:
        s.fn += 1
        s.by_category[lab.category][2] += 1
    return s


def dump_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
