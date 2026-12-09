"""Tests du benchmark : diff local, appariement, métriques, exécution hors ligne."""

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

from reviewer.benchmark import (
    Case,
    CaseOutcome,
    Label,
    Scores,
    evaluate,
    load_cases,
    match_findings,
    scores_of,
)
from reviewer.fetch import local_pull_request, parse_unified_diff
from reviewer.models import Finding

from .fakes import finding

ROOT = Path(__file__).resolve().parent.parent


def F(**kw: Any) -> Finding:
    return Finding.model_validate(finding(**kw))


def L(**kw: Any) -> Label:
    data: dict[str, Any] = {
        "file": "pkg/core.py",
        "line_start": 3,
        "line_end": 3,
        "category": "bug",
    }
    data.update(kw)
    return Label.model_validate(data)


DIFF = """diff --git a/app/new.py b/app/new.py
new file mode 100644
index 0000000..1111111
--- /dev/null
+++ b/app/new.py
@@ -0,0 +1,2 @@
+def f():
+    breakpoint()
diff --git a/app/old.py b/app/old.py
index 2222222..3333333 100644
--- a/app/old.py
+++ b/app/old.py
@@ -1,3 +1,3 @@
 a = 1
-b = 2
+b = 3
 c = 4
diff --git a/gone.py b/gone.py
deleted file mode 100644
--- a/gone.py
+++ /dev/null
@@ -1 +0,0 @@
-x = 1
"""


# --------------------------------------------------------------- diff local


def test_lecture_d_un_diff_git() -> None:
    files = {f.filename: f for f in parse_unified_diff(DIFF)}
    assert files["app/new.py"].status == "added" and files["app/new.py"].additions == 2
    assert files["app/old.py"].status == "modified"
    assert (files["app/old.py"].additions, files["app/old.py"].deletions) == (1, 1)
    assert files["gone.py"].status == "removed"
    assert (files["app/old.py"].patch or "").startswith("@@ -1,3 +1,3 @@")


def test_pr_locale() -> None:
    pr = local_pull_request(DIFF, name="cas", title="T")
    assert [f.filename for f in pr.files] == ["app/new.py", "app/old.py"]
    assert [s.filename for s in pr.skipped] == ["gone.py"]
    assert pr.info.ref.url == "https://github.com/local/cas/pull/0"
    assert len(pr.chunks) == 2


# --------------------------------------------------------------- appariement


def test_regle_d_appariement() -> None:
    labels = [L(line_start=10, line_end=10)]
    assert len(match_findings([F(line_start=13, line_end=13)], labels)[0]) == 1  # ±3 lignes
    assert len(match_findings([F(line_start=14, line_end=14)], labels)[0]) == 0
    assert len(match_findings([F(line_start=10, category="style")], labels)[0]) == 0
    assert len(match_findings([F(line_start=10, file="autre.py")], labels)[0]) == 0
    # Constat de portée fichier : correspond quelle que soit la ligne.
    assert len(match_findings([F(line_start=None, line_end=None)], labels)[0]) == 1


def test_chaque_etiquette_et_constat_une_seule_fois() -> None:
    labels = [L(line_start=10), L(line_start=11)]
    findings = [
        F(line_start=10, confidence=0.7),
        F(line_start=11, confidence=0.9),
        F(line_start=12, confidence=0.8),
    ]
    matches, fps, fns = match_findings(findings, labels)
    assert len(matches) == 2 and len(fps) == 1 and fns == []
    assert matches[0].finding.confidence == 0.9  # le plus confiant d'abord


def test_metriques() -> None:
    s = Scores(tp=3, fp=1, fn=2)
    assert s.precision == 0.75 and s.recall == 0.6
    assert s.f1 == pytest.approx(2 * 0.75 * 0.6 / 1.35)
    assert Scores(tp=0, fp=0, fn=4).precision is None and Scores(tp=0, fp=0, fn=4).f1 == 0.0
    assert Scores().f1 is None


def test_scores_par_categorie_et_langage() -> None:
    outcomes = [
        CaseOutcome(case_id="a", language="c", false_negatives=[L(category="bug")]),
        CaseOutcome(
            case_id="b",
            language="python",
            false_positives=[F(category="style")],
            matches=[{"label": L(category="test"), "finding": F(category="test")}],
        ),  # type: ignore[list-item]
    ]
    scores = scores_of(outcomes)
    assert scores["global"]["tout"].model_dump() == {"tp": 1, "fp": 1, "fn": 1}
    assert scores["catégorie"]["bug"].fn == 1 and scores["catégorie"]["style"].fp == 1
    assert scores["langage"]["c"].fn == 1 and scores["langage"]["python"].tp == 1


# --------------------------------------------------------------- exécution hors ligne


async def test_evaluation_hors_ligne(tmp_path: Path) -> None:
    (tmp_path / "cases").mkdir()
    (tmp_path / "cases" / "c1.diff").write_text(DIFF, encoding="utf-8")
    case = Case(
        id="c1",
        kind="local",
        language="python",
        diff="cases/c1.diff",
        labels=[
            L(file="app/new.py", line_start=2, line_end=2),
            L(file="app/old.py", line_start=2, line_end=2, note="non détectable"),
        ],
    )
    [outcome] = await evaluate([case], tmp_path, "rules")
    assert [m.label.file for m in outcome.matches] == ["app/new.py"]  # breakpoint() trouvé
    assert [lab.file for lab in outcome.false_negatives] == ["app/old.py"]


def test_jeu_de_donnees_versionne() -> None:
    cases = load_cases(ROOT / "bench" / "labels")
    assert len(cases) >= 10
    for case in cases:
        if case.kind == "local":
            assert case.diff and (ROOT / "bench" / case.diff).is_file()
        else:
            assert case.pr_url and case.labels == []
    assert sum(len(c.labels) for c in cases) >= 20


def test_mutation_numerotee_dans_la_nouvelle_version() -> None:
    spec = importlib.util.spec_from_file_location("build_cases", ROOT / "bench" / "build_cases.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    text = "a\nb\nc = x < 1\nd\n"
    after, first, last = module.apply_mutation(
        text, {"id": "m", "find": "x < 1", "replace": "x <= 1"}
    )
    assert after == "a\nb\nc = x <= 1\nd\n" and (first, last) == (3, 3)
    # Suppression d'une ligne entière : étiquette sur la ligne qui prend sa place.
    after, first, last = module.apply_mutation(text, {"id": "m", "find": "b\n", "replace": ""})
    assert after == "a\nc = x < 1\nd\n" and (first, last) == (2, 2)
    with pytest.raises(ValueError):
        module.apply_mutation(text, {"id": "m", "find": "absent", "replace": ""})
    diff = module.unified("f.txt", text, after)
    assert json.dumps(diff).count("-b") == 1
