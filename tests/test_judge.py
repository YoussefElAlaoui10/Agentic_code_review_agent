"""Tests du juge : doublons, re-notation LLM, filtre, tri, robustesse."""

import json
from typing import Any

from reviewer.judge import (
    VERDICTS_SCHEMA,
    Judge,
    JudgeConfig,
    build_judge_prompt,
    deduplicate,
    lines_overlap,
    sort_findings,
)
from reviewer.llm import LLMError
from reviewer.models import Chunk, Finding

from .fakes import FakeLLM, finding


def F(**kw: Any) -> Finding:
    return Finding.model_validate(finding(**kw))


def verdicts(*items: dict[str, Any]) -> str:
    return json.dumps({"verdicts": list(items)})


def V(i: int, keep: bool = True, conf: float = 0.8, sev: str = "high", **kw: Any) -> dict[str, Any]:
    return {
        "id": i,
        "keep": keep,
        "duplicate_of": None,
        "confidence": conf,
        "severity": sev,
        "reason": kw.pop("reason", "ok"),
        **kw,
    }


async def no_sleep(_: float) -> None:
    return None


CHUNK = Chunk(
    file="pkg/core.py", index=0, total=1, patch="@@ -1,2 +1,3 @@\n a = 1\n+b = a / n\n c = 2"
)


# --------------------------------------------------------------- utilitaires


def test_recouvrement_des_lignes() -> None:
    assert lines_overlap((10, 12), (15, 20))  # écart de 3 lignes toléré
    assert not lines_overlap((10, 12), (16, 20))
    assert lines_overlap((10, None), (10, 10), tolerance=0)
    assert lines_overlap((None, None), (None, None))
    assert not lines_overlap((None, None), (3, 3))


def test_doublons_fusionnes_garde_le_meilleur() -> None:
    a = F(line_start=3, line_end=3, confidence=0.7, title="Division par zéro si count vaut 0")
    b = F(
        line_start=4, line_end=4, confidence=0.9, title="Division par zéro possible quand count = 0"
    )
    other_file = F(file="pkg/other.py", confidence=0.8)
    far = F(line_start=40, line_end=40)
    kept, dropped = deduplicate([a, b, other_file, far])
    assert b in kept and a not in kept and other_file in kept and far in kept
    assert len(dropped) == 1 and "doublon" in dropped[0].reason


def test_bugs_differents_sur_la_meme_ligne_conserves() -> None:
    a = F(title="Division par zéro", justification="`total / count` plante si `count` vaut 0.")
    b = F(
        title="Nom de variable trompeur",
        justification="`tmp` désigne en fait le résultat final.",
        category="bug",
    )
    kept, _ = deduplicate([a, b])
    assert len(kept) == 2


def test_tri_severite_puis_confiance() -> None:
    items = [
        F(severity="low", confidence=0.99),
        F(severity="high", confidence=0.7),
        F(severity="high", confidence=0.95),
        F(severity="medium", confidence=0.8),
    ]
    ordered = sort_findings(items)
    assert [(f.severity, f.confidence) for f in ordered] == [
        ("high", 0.95),
        ("high", 0.7),
        ("medium", 0.8),
        ("low", 0.99),
    ]


# --------------------------------------------------------------- juge sans LLM


async def test_filtre_de_confiance_sans_llm() -> None:
    judge = Judge(None, JudgeConfig(min_confidence=0.6))
    res = await judge.judge([F(confidence=0.9), F(file="b.py", confidence=0.4)])
    assert [f.file for f in res.findings] == ["pkg/core.py"]
    assert "0.40 < seuil 0.60" in res.dropped[0].reason


# --------------------------------------------------------------- juge avec LLM


async def test_juge_recalibre_ecarte_et_signale_les_doublons() -> None:
    findings = [
        F(line_start=2, title="Division par zéro", confidence=0.7, severity="medium"),
        F(
            line_start=30,
            title="Variable inutilisée",
            category="style",
            confidence=0.9,
            justification="`c` n'est jamais lu.",
        ),
        F(
            line_start=60,
            title="Fuite de fichier",
            justification="`open()` sans `with`.",
            confidence=0.8,
        ),
    ]
    llm = FakeLLM(
        [
            verdicts(
                V(0, keep=True, conf=0.95, sev="high"),
                V(1, keep=False, reason="remarque de goût"),
                V(2, keep=False, duplicate_of=0, reason="même problème"),
            )
        ]
    )
    res = await Judge(llm, sleep=no_sleep).judge(findings, [CHUNK])
    assert len(res.findings) == 1
    kept = res.findings[0]
    assert (kept.title, kept.confidence, kept.severity) == ("Division par zéro", 0.95, "high")
    reasons = sorted(d.reason for d in res.dropped)
    assert any("remarque de goût" in r for r in reasons)
    assert any("doublon de « Division par zéro »" in r for r in reasons)
    call = llm.calls[0]
    assert call.json_schema == VERDICTS_SCHEMA and "<pr_content>" in call.user
    assert '"id": 2' in call.user


async def test_juge_peut_faire_tomber_sous_le_seuil() -> None:
    llm = FakeLLM([verdicts(V(0, keep=True, conf=0.3))])
    res = await Judge(llm, sleep=no_sleep).judge([F(confidence=0.9)], [CHUNK])
    assert res.findings == [] and "seuil" in res.dropped[0].reason


async def test_verdict_manquant_conserve_le_constat() -> None:
    llm = FakeLLM([verdicts(V(0))])
    res = await Judge(llm, sleep=no_sleep).judge(
        [F(line_start=2), F(line_start=50, title="Autre", justification="`x` est faux.")], [CHUNK]
    )
    assert len(res.findings) == 2
    assert any("pas de verdict" in w for w in res.warnings)


async def test_reparation_puis_echec_garde_les_notes_des_reviewers() -> None:
    llm = FakeLLM(["pas de json", "toujours pas"])
    res = await Judge(llm, sleep=no_sleep).judge([F(confidence=0.8)], [CHUNK])
    assert len(res.findings) == 1 and res.findings[0].confidence == 0.8
    assert len(llm.calls) == 2 and any(
        "confiance des reviewers conservée" in w for w in res.warnings
    )


async def test_erreur_llm_ne_bloque_pas() -> None:
    llm = FakeLLM([LLMError("HTTP 400")])
    res = await Judge(llm, sleep=no_sleep).judge([F()], [CHUNK])
    assert len(res.findings) == 1 and res.warnings


async def test_un_appel_par_fichier() -> None:
    llm = FakeLLM([verdicts(V(0)), verdicts(V(0))])
    res = await Judge(llm, sleep=no_sleep).judge([F(), F(file="pkg/b.py")], [CHUNK])
    assert len(llm.calls) == 2 and len(res.findings) == 2
    assert {c.user.split("Fichier : ")[1].split("\n")[0] for c in llm.calls} == {
        "pkg/core.py",
        "pkg/b.py",
    }


def test_prompt_du_juge_contient_le_diff_annote() -> None:
    prompt = build_judge_prompt("pkg/core.py", [F()], [CHUNK], None)
    assert "     2 +b = a / n" in prompt
    assert '"file"' not in prompt  # le fichier est donné une fois, pas par constat
