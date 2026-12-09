"""Faux LLM scriptable pour les tests (aucun appel réseau)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from reviewer.llm import LLMResponse

Script = str | BaseException | Callable[[str, str], str]


@dataclass
class Call:
    system: str
    user: str
    json_schema: dict[str, Any] | None


@dataclass
class FakeLLM:
    """Renvoie les réponses de `script` dans l'ordre (texte, exception ou fonction)."""

    script: list[Script] = field(default_factory=list)
    model: str = "fake-model"
    delay: float = 0.0
    calls: list[Call] = field(default_factory=list)

    async def complete(
        self, system: str, user: str, *, json_schema: dict[str, Any] | None = None
    ) -> LLMResponse:
        self.calls.append(Call(system, user, json_schema))
        if self.delay:
            await asyncio.sleep(self.delay)
        if not self.script:
            raise AssertionError("FakeLLM : plus de réponse scriptée")
        item = self.script.pop(0)
        if isinstance(item, BaseException):
            raise item
        text = item(system, user) if callable(item) else item
        return LLMResponse(text=text, model=self.model, input_tokens=100, output_tokens=20)


def finding(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "file": "pkg/core.py",
        "line_start": 3,
        "line_end": 3,
        "severity": "high",
        "category": "bug",
        "title": "Division par zéro possible",
        "justification": "`total / count` plante si `count == 0`.",
        "suggestion": "Retourner 0 si count vaut 0.",
        "confidence": 0.9,
    }
    data.update(overrides)
    return data


def findings_json(*items: dict[str, Any]) -> str:
    return json.dumps({"findings": list(items)})
