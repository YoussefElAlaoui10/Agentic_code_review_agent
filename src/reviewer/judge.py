"""Juge : fusionne les doublons, recalibre la confiance avec le diff, filtre et trie.

1. **Doublons (déterministe)** : même fichier, lignes qui se recouvrent (± tolérance)
   et justification proche (Jaccard sur les mots) → on garde le meilleur.
2. **Re-notation (LLM, optionnelle)** : un appel par fichier, en parallèle, avec le
   diff sous les yeux ; le juge garde/écarte, recalibre `confidence` et `severity`,
   et peut signaler d'autres doublons. En cas d'échec : on garde la note du reviewer.
3. **Filtre** : `confidence < min_confidence` → écarté.
4. **Tri** : sévérité, puis confiance décroissante.

Chaque constat écarté est conservé dans `dropped` avec son motif.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from reviewer.llm import LLMClient, LLMError, SleepFn, call_with_retries
from reviewer.models import (
    SEVERITY_RANK,
    Chunk,
    DroppedFinding,
    Finding,
    PullRequestInfo,
    Severity,
)
from reviewer.reviewer import OutputError, annotate_patch, extract_json, load_prompt

log = logging.getLogger(__name__)

MAX_DIFF_CHARS = 60_000
_WORD_RE = re.compile(r"[a-zA-Z0-9_àâäéèêëîïôöùûüç]{3,}")


# --------------------------------------------------------------------------- utilitaires


def lines_overlap(
    a: tuple[int | None, int | None], b: tuple[int | None, int | None], tolerance: int = 3
) -> bool:
    """Vrai si les plages [start, end] se recouvrent à `tolerance` lignes près.

    Deux constats sans ligne (portée fichier) sont considérés comme superposés.
    """
    a_start, a_end = a
    b_start, b_end = b
    if a_start is None and b_start is None:
        return True
    if a_start is None or b_start is None:
        return False
    a_end = a_end if a_end is not None else a_start
    b_end = b_end if b_end is not None else b_start
    return a_start <= b_end + tolerance and b_start <= a_end + tolerance


def _words(text: str) -> set[str]:
    return {w.lower() for w in _WORD_RE.findall(text)}


def text_similarity(a: Finding, b: Finding) -> float:
    """Jaccard sur les mots du titre et de la justification."""
    wa = _words(f"{a.title} {a.justification}")
    wb = _words(f"{b.title} {b.justification}")
    if not wa or not wb:
        return 0.0
    return len(wa & wb) / len(wa | wb)


def _quality(f: Finding) -> tuple[float, int, int]:
    """Plus grand = meilleur : confiance, sévérité, longueur de justification."""
    return (f.confidence, -SEVERITY_RANK[f.severity], len(f.justification))


def sort_findings(findings: Sequence[Finding]) -> list[Finding]:
    return sorted(
        findings,
        key=lambda f: (SEVERITY_RANK[f.severity], -f.confidence, f.file, f.line_start or 0),
    )


def deduplicate(
    findings: Sequence[Finding], *, tolerance: int = 3, similarity: float = 0.35
) -> tuple[list[Finding], list[DroppedFinding]]:
    """Fusionne les doublons ; garde le meilleur de chaque groupe."""
    ordered = sorted(findings, key=_quality, reverse=True)
    kept: list[Finding] = []
    dropped: list[DroppedFinding] = []
    for f in ordered:
        twin = next(
            (
                k
                for k in kept
                if k.file == f.file
                and lines_overlap((k.line_start, k.line_end), (f.line_start, f.line_end), tolerance)
                and (
                    text_similarity(k, f) >= similarity
                    # Même catégorie sur exactement les mêmes lignes : seuil plus bas.
                    or (
                        k.category == f.category
                        and (k.line_start, k.line_end) == (f.line_start, f.line_end)
                        and text_similarity(k, f) >= similarity / 2
                    )
                )
            ),
            None,
        )
        if twin is None:
            kept.append(f)
        else:
            dropped.append(DroppedFinding(finding=f, reason=f"doublon de « {twin.title} »"))
    # On décide dans l'ordre de qualité, mais on rend l'ordre d'origine (stable).
    kept_ids = {id(f) for f in kept}
    return [f for f in findings if id(f) in kept_ids], dropped


# --------------------------------------------------------------------------- verdicts


class Verdict(BaseModel):
    id: int
    keep: bool
    duplicate_of: int | None = None
    confidence: float = Field(ge=0.0, le=1.0)
    severity: Severity
    reason: str = ""


_NULLABLE_INT = {"anyOf": [{"type": "integer"}, {"type": "null"}]}

VERDICTS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "verdicts": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "integer"},
                    "keep": {"type": "boolean"},
                    "duplicate_of": _NULLABLE_INT,
                    "confidence": {"type": "number"},
                    "severity": {"type": "string", "enum": ["high", "medium", "low"]},
                    "reason": {"type": "string"},
                },
                "required": ["id", "keep", "duplicate_of", "confidence", "severity", "reason"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["verdicts"],
    "additionalProperties": False,
}


def parse_verdicts(text: str) -> list[Verdict]:
    data = extract_json(text)
    items = data.get("verdicts") if isinstance(data, dict) else data
    if not isinstance(items, list):
        raise OutputError('JSON inattendu : attendu {"verdicts": [...]}')
    try:
        return [Verdict.model_validate(v) for v in items]
    except ValidationError as exc:
        first = exc.errors()[0]
        raise OutputError(
            f"verdict invalide : {'.'.join(str(p) for p in first['loc'])} — {first['msg']}"
        ) from exc


def build_judge_prompt(
    file: str, findings: Sequence[Finding], chunks: Sequence[Chunk], pr: PullRequestInfo | None
) -> str:
    diff = "\n".join(annotate_patch(c.patch) for c in chunks if c.file == file)
    if len(diff) > MAX_DIFF_CHARS:
        diff = diff[:MAX_DIFF_CHARS] + "\n[… diff tronqué]"
    listing = [{"id": i, **f.model_dump(exclude={"file"})} for i, f in enumerate(findings)]
    parts = ["<pr_content>"]
    if pr is not None:
        parts.append(f"Titre de la PR : {pr.title}")
    parts += [
        f"Fichier : {file}",
        "Diff annoté :",
        "```diff",
        diff or "(diff indisponible)",
        "```",
        "",
        f"Constats proposés ({len(findings)}) :",
        "```json",
        json.dumps(listing, ensure_ascii=False, indent=1),
        "```",
        "</pr_content>",
        f"\nRends exactement {len(findings)} verdict(s), un par id, au format demandé.",
    ]
    return "\n".join(parts)


# --------------------------------------------------------------------------- juge


@dataclass
class JudgeConfig:
    min_confidence: float = 0.6
    use_llm: bool = True
    concurrency: int = 3
    line_tolerance: int = 3
    similarity: float = 0.35
    max_retries: int = 3
    timeout: float = 180.0


@dataclass
class JudgeResult:
    findings: list[Finding]
    dropped: list[DroppedFinding]
    warnings: list[str] = field(default_factory=list)
    input_tokens: int = 0
    output_tokens: int = 0
    duration_s: float = 0.0
    prompt_version: str | None = None


class Judge:
    def __init__(
        self,
        llm: LLMClient | None = None,
        config: JudgeConfig | None = None,
        *,
        sleep: SleepFn = asyncio.sleep,
    ) -> None:
        self.llm = llm
        self.config = config or JudgeConfig()
        self._sleep = sleep
        self.system, self.prompt_version = load_prompt("judge")

    async def _call(self, user: str, label: str) -> tuple[str, int, int]:
        assert self.llm is not None
        llm = self.llm
        response = await call_with_retries(
            lambda: llm.complete(self.system, user, json_schema=VERDICTS_SCHEMA),
            max_retries=self.config.max_retries,
            timeout=self.config.timeout,
            sleep=self._sleep,
            label=label,
        )
        return response.text, response.input_tokens, response.output_tokens

    async def _judge_file(
        self,
        file: str,
        findings: list[Finding],
        chunks: Sequence[Chunk],
        pr: PullRequestInfo | None,
        result: JudgeResult,
    ) -> tuple[list[Finding], list[DroppedFinding]]:
        """Re-notation LLM d'un fichier. En cas d'échec, renvoie les constats inchangés."""
        user = build_judge_prompt(file, findings, chunks, pr)
        label = f"juge {file}"
        try:
            text, tin, tout = await self._call(user, label)
            result.input_tokens += tin
            result.output_tokens += tout
            try:
                verdicts = parse_verdicts(text)
            except OutputError as exc:
                log.warning("%s : sortie invalide (%s), tentative de réparation", label, exc)
                repair = (
                    f"{user}\n\n---\nTa réponse précédente n'a pas pu être utilisée ({exc}).\n"
                    f"Réponse précédente :\n```\n{text[:8000]}\n```\n"
                    'Renvoie uniquement l\'objet JSON corrigé {"verdicts": [...]}.'
                )
                text, tin, tout = await self._call(repair, f"réparation {label}")
                result.input_tokens += tin
                result.output_tokens += tout
                verdicts = parse_verdicts(text)
        except (LLMError, OutputError, TimeoutError) as exc:
            message = f"{label} : échec ({exc}) — confiance des reviewers conservée"
            log.warning(message)
            result.warnings.append(message)
            return list(findings), []

        by_id = {v.id: v for v in verdicts if 0 <= v.id < len(findings)}
        kept: list[Finding] = []
        dropped: list[DroppedFinding] = []
        for i, f in enumerate(findings):
            v = by_id.get(i)
            if v is None:
                result.warnings.append(
                    f"{label} : pas de verdict pour « {f.title} », conservé tel quel"
                )
                kept.append(f)
                continue
            rescored = f.model_copy(update={"confidence": v.confidence, "severity": v.severity})
            if v.keep:
                kept.append(rescored)
            else:
                reason = v.reason or "écarté par le juge"
                if v.duplicate_of is not None and v.duplicate_of in by_id and v.duplicate_of != i:
                    reason = f"doublon de « {findings[v.duplicate_of].title} » — {reason}"
                dropped.append(DroppedFinding(finding=rescored, reason=f"juge : {reason}"))
        return kept, dropped

    async def judge(
        self,
        findings: Sequence[Finding],
        chunks: Sequence[Chunk] = (),
        pr: PullRequestInfo | None = None,
    ) -> JudgeResult:
        started = time.perf_counter()
        cfg = self.config
        kept, dropped = deduplicate(
            findings, tolerance=cfg.line_tolerance, similarity=cfg.similarity
        )
        result = JudgeResult(findings=[], dropped=dropped, prompt_version=self.prompt_version)

        if cfg.use_llm and self.llm is not None and kept:
            by_file: dict[str, list[Finding]] = defaultdict(list)
            for f in kept:
                by_file[f.file].append(f)
            sem = asyncio.Semaphore(cfg.concurrency)

            async def one(file: str) -> tuple[list[Finding], list[DroppedFinding]]:
                async with sem:
                    return await self._judge_file(file, by_file[file], chunks, pr, result)

            outcomes = await asyncio.gather(*(one(f) for f in by_file))
            kept = [f for k, _ in outcomes for f in k]
            result.dropped += [item for _, file_dropped in outcomes for item in file_dropped]

        final: list[Finding] = []
        for f in kept:
            if f.confidence < cfg.min_confidence:
                result.dropped.append(
                    DroppedFinding(
                        finding=f,
                        reason=f"confiance {f.confidence:.2f} < seuil {cfg.min_confidence:.2f}",
                    )
                )
            else:
                final.append(f)
        result.findings = sort_findings(final)
        result.duration_s = round(time.perf_counter() - started, 3)
        return result
