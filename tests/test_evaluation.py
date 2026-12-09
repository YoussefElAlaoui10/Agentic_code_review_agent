"""Hito 7 : construction des cas, appariement et métriques du benchmark."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from reviewer.diff import changed_lines
from reviewer.evaluation import Case, Label, build_case, load_cases, score
from reviewer.fetch import LocalSource
from reviewer.models import Finding

ROOT = Path(__file__).resolve().parent.parent


def F(**kw: Any) -> Finding:
    base: dict[str, Any] = {
        "file": "a.c",
        "line_start": 10,
        "severity": "high",
        "category": "bug",
        "title": "t",
        "justification": "j",
        "confidence": 0.8,
    }
    base.update(kw)
    return Finding(**base)


def test_matching_rule_and_metrics() -> None:
    labels = [
        Label(file="a.c", line_start=10, line_end=10, category="bug"),
        Label(file="a.c", line_start=50, line_end=52, category="test"),
    ]
    findings = [
        F(line_start=13),  # ±3 : vrai positif
        F(line_start=14, confidence=0.5),  # même zone mais étiquette déjà prise
        F(line_start=50, category="bug"),  # mauvaise catégorie
        F(file="b.c"),
    ]  # mauvais fichier
    s = score(findings, labels)
    assert (s.tp, s.fp, s.fn) == (1, 3, 1)
    assert s.precision == 0.25 and s.recall == 0.5
    assert s.by_category["test"] == [0, 0, 1]
    assert score([], []).f1 == 0.0


def test_all_label_files_are_valid() -> None:
    cases = load_cases(ROOT / "bench" / "labels")
    assert len(cases) >= 10
    assert {c.target for c in cases} == {"cjson", "littlejs", "tiny2d"}
    assert sum(1 for c in cases if not c.expected) >= 3  # leurres


@pytest.mark.parametrize("case", load_cases(ROOT / "bench" / "labels"), ids=lambda c: c.id)
async def test_every_case_builds_and_labels_hit_changed_lines(case: Case, tmp_path: Path) -> None:
    built = build_case(case, ROOT / "targets", tmp_path)
    files = await LocalSource(built.diff_path, built.repo_dir).list_files()
    assert files and all(f.patch for f in files)
    patches = {f.filename: f.patch or "" for f in files}
    for lab in built.labels:
        lines = changed_lines(patches[lab.file])
        near = range(lab.line_start - 1, lab.line_end + 2)
        assert lines & set(near) or not lines, f"{case.id}: étiquette hors des lignes modifiées"
    # La copie de travail est bien modifiée, la cible d'origine reste intacte.
    m = case.mutations[0]
    assert m.find.split("\n")[0] in (ROOT / "targets" / case.target / m.file).read_text(
        encoding="utf-8"
    )


def test_deletion_label_points_at_removed_spot(tmp_path: Path) -> None:
    case = next(c for c in load_cases(ROOT / "bench" / "labels") if c.id == "tiny2d-02")
    built = build_case(case, ROOT / "targets", tmp_path)
    (lab,) = built.labels
    text = (built.repo_dir / "src" / "input.rs").read_text(encoding="utf-8").splitlines()
    assert "released.clear" not in "\n".join(text)
    assert lab.line_start == lab.line_end and "pressed.clear" in text[lab.line_start - 2]
