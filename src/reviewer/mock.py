"""Faux LLM heuristique pour la démonstration hors ligne (``--provider mock``).

Ce n'est **pas** un modèle : quelques règles à base de motifs sur les lignes ajoutées du
diff annoté. Il sert à montrer la chaîne complète sans clé d'API et à mesurer le
parallélisme ; ses résultats ne disent rien de la qualité d'une revue par LLM.
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence

from .llm import LLMMessage, MockLLM

ADDED = re.compile(r"^\s*(\d+)\s{2}\+(.*)$")
FILE = re.compile(r"^Fichier : (\S+)", re.M)

RULES: tuple[tuple[re.Pattern[str], str, str, str, str, float], ...] = (
    (
        re.compile(r"/\s*0(?![\d.])"),
        "bug",
        "high",
        "Division par zéro",
        "Division par la constante 0 : lève une exception à l'exécution.",
        0.9,
    ),
    (
        re.compile(r"except\s*:"),
        "bug",
        "medium",
        "except nu",
        "`except:` intercepte tout, y compris KeyboardInterrupt et SystemExit.",
        0.75,
    ),
    (
        re.compile(r"\beval\("),
        "bug",
        "high",
        "Appel à eval",
        "`eval` sur une donnée exécute du code arbitraire.",
        0.8,
    ),
    (
        re.compile(r"[=!]=\s*None\b"),
        "style",
        "low",
        "Comparaison à None avec ==",
        "Utiliser `is None` / `is not None`.",
        0.65,
    ),
    (
        re.compile(r"\bTODO\b|\bFIXME\b"),
        "style",
        "low",
        "TODO laissé dans le code",
        "Un TODO ajouté signale un travail inachevé.",
        0.5,
    ),
    (
        re.compile(r"time\.sleep\("),
        "perf",
        "medium",
        "time.sleep bloquant",
        "Appel bloquant : à éviter dans du code asynchrone.",
        0.55,
    ),
)


def heuristic_responder(system: str, messages: Sequence[LLMMessage]) -> str:
    text = messages[0]["content"]
    if "verdicts" in system:  # rôle de juge : garde tout, confiance inchangée
        ids = [int(m) for m in re.findall(r'"id": (\d+)', text)]
        confs = [float(c) for c in re.findall(r'"confidence": ([\d.]+)', text)]
        return json.dumps(
            {
                "verdicts": [
                    {"id": i, "keep": True, "confidence": c, "reason": "heuristique"}
                    for i, c in zip(ids, confs, strict=False)
                ]
            }
        )
    m = FILE.search(text)
    path = m.group(1) if m else "?"
    findings = []
    for line in text.splitlines():
        added = ADDED.match(line)
        if not added:
            continue
        n, code = int(added.group(1)), added.group(2)
        for rx, cat, sev, title, why, conf in RULES:
            if rx.search(code):
                findings.append(
                    {
                        "file": path,
                        "line_start": n,
                        "line_end": n,
                        "severity": sev,
                        "category": cat,
                        "title": title,
                        "justification": f"{why} Ligne : `{code.strip()}`",
                        "suggestion": None,
                        "confidence": conf,
                    }
                )
    return json.dumps({"tool_calls": [], "findings": findings}, ensure_ascii=False)


def heuristic_llm(latency: float = 0.0) -> MockLLM:
    return MockLLM(heuristic_responder, latency=latency, model="mock-heuristique")
