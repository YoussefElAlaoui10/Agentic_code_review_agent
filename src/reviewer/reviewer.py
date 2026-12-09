"""Reviewer : un appel LLM sur un morceau de diff, sortie JSON validée par Pydantic.

- Le prompt système vient de `prompts/reviewer.md` (versionné par hash).
- Le diff est annoté avec les numéros de ligne de la nouvelle version.
- Le contenu de la PR est encadré comme donnée non fiable.
- JSON invalide → une tentative de réparation, puis abandon avec un avertissement.
- Ne lève jamais d'exception métier : une erreur est consignée dans `ChunkReview.error`.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import time
from functools import lru_cache
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from reviewer.fetch import HUNK_RE
from reviewer.llm import LLMClient, LLMError, LLMResponse, SleepFn, call_with_retries
from reviewer.models import Chunk, ChunkReview, Finding, PullRequestInfo, RelatedFile

log = logging.getLogger(__name__)

PROMPTS_DIR = Path(
    os.environ.get("REVIEWER_PROMPTS_DIR", Path(__file__).resolve().parents[2] / "prompts")
)
MAX_CONTEXT_CHARS = 40_000
MAX_DESCRIPTION_CHARS = 4_000

_NULLABLE_INT = {"anyOf": [{"type": "integer"}, {"type": "null"}]}
_NULLABLE_STR = {"anyOf": [{"type": "string"}, {"type": "null"}]}

FINDINGS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "findings": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "file": {"type": "string"},
                    "line_start": _NULLABLE_INT,
                    "line_end": _NULLABLE_INT,
                    "severity": {"type": "string", "enum": ["high", "medium", "low"]},
                    "category": {"type": "string", "enum": ["bug", "style", "test", "perf"]},
                    "title": {"type": "string"},
                    "justification": {"type": "string"},
                    "suggestion": _NULLABLE_STR,
                    "confidence": {"type": "number"},
                },
                "required": [
                    "file",
                    "line_start",
                    "line_end",
                    "severity",
                    "category",
                    "title",
                    "justification",
                    "suggestion",
                    "confidence",
                ],
                "additionalProperties": False,
            },
        }
    },
    "required": ["findings"],
    "additionalProperties": False,
}


# --------------------------------------------------------------------------- prompts


@lru_cache(maxsize=8)
def load_prompt(name: str) -> tuple[str, str]:
    """Renvoie (texte, version) ; la version est un hash court du fichier."""
    text = (PROMPTS_DIR / f"{name}.md").read_text(encoding="utf-8")
    return text, hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]


def annotate_patch(patch: str) -> str:
    """Préfixe chaque ligne du diff par son numéro dans la nouvelle version."""
    out: list[str] = []
    new_line: int | None = None
    for line in patch.splitlines():
        match = HUNK_RE.match(line)
        if match:
            new_line = int(match[3])
            out.append(line)
            continue
        marker = line[:1]
        if new_line is None or marker in ("-", "\\"):
            out.append(f"{'':>6} {line}")
        else:
            out.append(f"{new_line:>6} {line}")
            new_line += 1
    return "\n".join(out)


def _truncate(text: str, limit: int, what: str) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n[… {what} tronqué : {len(text) - limit} caractères non affichés]"


def build_user_prompt(
    chunk: Chunk,
    pr: PullRequestInfo | None = None,
    related: list[RelatedFile] | None = None,
    file_status: str = "modified",
    notes: list[str] | None = None,
) -> str:
    parts: list[str] = ["<pr_content>"]
    if pr is not None:
        parts += [
            f"Titre de la PR : {pr.title}",
            "Description de la PR :",
            _truncate(pr.body.strip() or "(vide)", MAX_DESCRIPTION_CHARS, "description"),
            "",
        ]
    header = f"Fichier : {chunk.file} (statut : {file_status})"
    if chunk.total > 1:
        header += f" — morceau {chunk.index + 1}/{chunk.total} du diff de ce fichier"
    parts.append(header)
    if chunk.partial:
        parts.append(
            "Attention : ce hunk était trop volumineux et a été coupé ; "
            "tu ne vois qu'une partie de la modification."
        )
    if notes:
        parts += ["", "Informations de l'orchestrateur :", *(f"- {n}" for n in notes)]
    parts += ["", "Diff annoté (numéro de ligne dans la nouvelle version, marqueur, code) :"]
    parts += ["```diff", annotate_patch(chunk.patch), "```"]
    for rel in related or []:
        parts += [
            "",
            f"Contexte — {rel.role} : {rel.path}",
            "```",
            _truncate(rel.content, MAX_CONTEXT_CHARS, rel.path),
            "```",
        ]
    parts.append("</pr_content>")
    parts.append(
        "\nRelis uniquement les lignes modifiées de ce diff et réponds avec "
        '`{"findings": [...]}` (liste vide si rien à signaler).'
    )
    return "\n".join(parts)


# --------------------------------------------------------------------------- parsing


class OutputError(ValueError):
    """Sortie du LLM inutilisable (JSON invalide ou schéma non respecté)."""


_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


def extract_json(text: str) -> Any:
    """Extrait le JSON d'une réponse (tolère les blocs ``` et le texte autour)."""
    text = text.strip()
    candidates = [text]
    candidates += [m.group(1).strip() for m in _FENCE_RE.finditer(text)]
    for opener, closer in (("{", "}"), ("[", "]")):
        start, end = text.find(opener), text.rfind(closer)
        if 0 <= start < end:
            candidates.append(text[start : end + 1])
    for candidate in candidates:
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            continue
    raise OutputError("la réponse ne contient pas de JSON valide")


def parse_findings(text: str, file: str) -> tuple[list[Finding], list[str]]:
    """Valide la sortie. Lève OutputError si rien n'est exploitable.

    Renvoie (constats valides, erreurs sur des éléments individuels).
    """
    data = extract_json(text)
    if isinstance(data, dict) and isinstance(data.get("findings"), list):
        items: list[Any] = data["findings"]
    elif isinstance(data, list):
        items = data
    else:
        raise OutputError('JSON inattendu : attendu {"findings": [...]} ou une liste')
    findings: list[Finding] = []
    errors: list[str] = []
    for i, item in enumerate(items):
        if not isinstance(item, dict):
            errors.append(f"élément {i} : objet attendu")
            continue
        # Le reviewer ne voit qu'un fichier : on impose le bon chemin.
        item = {**item, "file": file}
        try:
            findings.append(Finding.model_validate(item))
        except ValidationError as exc:
            first = exc.errors()[0]
            loc = ".".join(str(p) for p in first["loc"])
            errors.append(f"élément {i} : {loc} — {first['msg']}")
    return findings, errors


def _repair_prompt(user: str, bad_output: str, problem: str) -> str:
    return (
        f"{user}\n\n---\nTa réponse précédente n'a pas pu être utilisée ({problem}).\n"
        f"Réponse précédente :\n```\n{_truncate(bad_output, 8000, 'réponse')}\n```\n"
        'Renvoie uniquement l\'objet JSON corrigé {"findings": [...]}, conforme au format demandé.'
    )


# --------------------------------------------------------------------------- reviewer


class Reviewer:
    """Relit un morceau de diff avec un LLM."""

    def __init__(
        self,
        llm: LLMClient,
        *,
        max_retries: int = 3,
        timeout: float = 180.0,
        use_schema: bool = True,
        sleep: SleepFn = asyncio.sleep,
    ) -> None:
        self.llm = llm
        self._sleep = sleep
        self.max_retries = max_retries
        self.timeout = timeout
        self.use_schema = use_schema
        self.system, self.prompt_version = load_prompt("reviewer")

    @property
    def model(self) -> str:
        return self.llm.model

    async def _call(self, user: str, label: str) -> LLMResponse:
        schema = FINDINGS_SCHEMA if self.use_schema else None
        return await call_with_retries(
            lambda: self.llm.complete(self.system, user, json_schema=schema),
            max_retries=self.max_retries,
            timeout=self.timeout,
            sleep=self._sleep,
            label=label,
        )

    async def review(
        self,
        chunk: Chunk,
        *,
        pr: PullRequestInfo | None = None,
        related: list[RelatedFile] | None = None,
        file_status: str = "modified",
        notes: list[str] | None = None,
    ) -> ChunkReview:
        started = time.perf_counter()
        result = ChunkReview(chunk_key=chunk.key, file=chunk.file, model=self.llm.model)
        user = build_user_prompt(chunk, pr, related, file_status, notes)

        def account(response: LLMResponse) -> None:
            result.model = response.model
            result.input_tokens += response.input_tokens
            result.output_tokens += response.output_tokens

        try:
            response = await self._call(user, f"reviewer {chunk.key}")
            account(response)
            try:
                findings, item_errors = parse_findings(response.text, chunk.file)
                problem = "; ".join(item_errors) if item_errors else None
            except OutputError as exc:
                findings, item_errors, problem = [], [], str(exc)

            if problem is not None:
                log.warning(
                    "%s : sortie invalide (%s), tentative de réparation", chunk.key, problem
                )
                result.repaired = True
                first_pass = findings
                try:
                    repaired = await self._call(
                        _repair_prompt(user, response.text, problem), f"réparation {chunk.key}"
                    )
                    account(repaired)
                    findings, item_errors = parse_findings(repaired.text, chunk.file)
                except (OutputError, LLMError, TimeoutError) as exc:
                    # On garde les constats valides du premier passage, s'il y en a.
                    findings, item_errors = first_pass, []
                    if first_pass:
                        message = f"réparation impossible ({exc}) : constats valides conservés"
                        result.warnings.append(message)
                    else:
                        message = f"sortie invalide après réparation ({exc}) : morceau abandonné"
                        result.error = message
                    log.warning("%s : %s", chunk.key, message)
                for err in item_errors:
                    message = f"constat écarté (schéma invalide) : {err}"
                    log.warning("%s : %s", chunk.key, message)
                    result.warnings.append(message)
            result.findings = findings
        except (LLMError, TimeoutError) as exc:
            result.error = f"{type(exc).__name__} : {exc}"
            log.warning("%s : échec du reviewer (%s)", chunk.key, result.error)
        result.duration_s = round(time.perf_counter() - started, 3)
        return result
