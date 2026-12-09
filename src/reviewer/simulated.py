"""Faux LLM « simulé » : aucun appel réseau, aucun coût.

Il lit le prompt (diff annoté pour un reviewer, liste numérotée pour le juge) et
renvoie un JSON valide, de façon **déterministe** (même entrée → même sortie) après
une latence simulée. Ses constats portent sur de vraies lignes ajoutées du diff mais
ne reposent sur **aucune analyse** : ils sont préfixés « [SIMULÉ] » et le rapport est
signalé comme simulé. À utiliser pour les démonstrations, les tests de bout en bout et
les mesures de parallélisme, jamais pour juger de la qualité d'une revue.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
from typing import Any

from reviewer.llm import LLMResponse

SIMULATED_MODEL = "simulé (aucun LLM)"
SIMULATED_PREFIX = "[SIMULÉ]"

_ADDED_LINE = re.compile(r"^\s*(\d+) \+(.*)$", re.MULTILINE)
_FILE_LINE = re.compile(r"^Fichier : (\S+)", re.MULTILINE)
_ID = re.compile(r'"id": (\d+)')

_TEMPLATES: tuple[tuple[str, str, str], ...] = (
    ("bug", "medium", "Cas limite possiblement non géré"),
    ("test", "medium", "Changement de logique sans test dédié"),
    ("style", "low", "Lisibilité de la ligne modifiée"),
    ("perf", "low", "Travail répété possiblement évitable"),
)


def _digest(*parts: str) -> int:
    return int(hashlib.sha256("\x00".join(parts).encode("utf-8")).hexdigest()[:12], 16)


def is_simulated(model: str | None) -> bool:
    return bool(model) and str(model).startswith("simulé")


class SimulatedLLM:
    """Implémente `LLMClient` sans LLM. `latency` en secondes (± 50 %, déterministe)."""

    provider = "simulé"

    def __init__(self, latency: float = 0.5, finding_rate: float = 0.5) -> None:
        self.model = SIMULATED_MODEL
        self.latency = latency
        self.finding_rate = finding_rate

    async def complete(
        self, system: str, user: str, *, json_schema: dict[str, Any] | None = None
    ) -> LLMResponse:
        seed = _digest(system, user)
        if self.latency > 0:
            await asyncio.sleep(self.latency * (0.5 + (seed % 1000) / 1000))
        text = self._judge(user, seed) if "juge final" in system else self._review(user, seed)
        return LLMResponse(
            text=text,
            model=self.model,
            input_tokens=len(system + user) // 4,
            output_tokens=len(text) // 4,
        )

    def _review(self, user: str, seed: int) -> str:
        added = _ADDED_LINE.findall(user)
        file_match = _FILE_LINE.search(user)
        if not added or not file_match or (seed % 1000) / 1000 >= self.finding_rate:
            return json.dumps({"findings": []})
        line_no, code = added[seed % len(added)]
        category, severity, title = _TEMPLATES[(seed // 7) % len(_TEMPLATES)]
        snippet = code.strip()[:60] or "(ligne vide)"
        finding = {
            "file": file_match.group(1),
            "line_start": int(line_no),
            "line_end": int(line_no),
            "severity": severity,
            "category": category,
            "title": f"{SIMULATED_PREFIX} {title}",
            "justification": (
                f"Constat généré sans LLM pour la démonstration, sur `{snippet}`. "
                "Il ne repose sur aucune analyse du code."
            ),
            "suggestion": None,
            "confidence": round(0.55 + (seed % 40) / 100, 2),
        }
        return json.dumps({"findings": [finding]}, ensure_ascii=False)

    def _judge(self, user: str, seed: int) -> str:
        ids = sorted({int(i) for i in _ID.findall(user)})
        verdicts = []
        for i in ids:
            s = _digest(str(seed), str(i))
            verdicts.append(
                {
                    "id": i,
                    "keep": s % 5 != 0,  # ≈ 80 % gardés
                    "duplicate_of": None,
                    "confidence": round(0.5 + (s % 45) / 100, 2),
                    "severity": ("high", "medium", "low")[s % 3],
                    "reason": "verdict simulé (aucun LLM)",
                }
            )
        return json.dumps({"verdicts": verdicts}, ensure_ascii=False)
