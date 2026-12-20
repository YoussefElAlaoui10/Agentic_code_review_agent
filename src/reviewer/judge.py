"""Juge : fusion des doublons, réévaluation par LLM au vu du diff, filtre de confiance, tri.

1. ``dedupe`` (déterministe) : même fichier, lignes qui se recouvrent, justification proche
   ou même catégorie → on garde le meilleur constat ;
2. ``rescore`` (LLM, prompt ``prompts/judge.md``) : confiance et sévérité recalculées,
   rejet motivé des constats faux ; en cas d'échec, les confiances d'origine sont gardées ;
3. filtre ``confidence < min_confidence`` puis tri (sévérité, puis confiance).

Deux options (désactivées par défaut) :
- ``files`` : le juge reçoit aussi un extrait numéroté de la nouvelle version de chaque
  fichier autour des constats (le relecteur avait le fichier ; le juge n'avait que le diff) ;
- ``mode="moyenne"`` : le verdict ne supprime plus directement ; la confiance finale est la
  moyenne relecteur/juge, puis le seuil s'applique (un rejet coûte moins cher).

Chaque rejet est expliqué dans ``dropped`` (constat + motif).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Literal

from pydantic import BaseModel, Field, ValidationError

from .diff import changed_lines
from .llm import LLMClient, LLMError, LLMMessage, call_with_retries, response_schema
from .models import (
    JUDGE_OUTPUT_SCHEMA,
    SEVERITY_RANK,
    DroppedFinding,
    Finding,
    sort_findings,
)
from .reviewer import REPAIR_MESSAGE, annotate_patch, clip, extract_json, fence, load_prompt

log = logging.getLogger(__name__)

SIMILARITY_THRESHOLD = 0.5
LINE_TOLERANCE = 3
CONTEXT_RADIUS = 40
MAX_CONTEXT_CHARS = 12_000

JudgeMode = Literal["filtre", "moyenne"]


def _span(f: Finding) -> tuple[int, int] | None:
    if f.line_start is None:
        return None
    return f.line_start, f.line_end if f.line_end is not None else f.line_start


def lines_overlap(a: Finding, b: Finding, tolerance: int = 1) -> bool:
    sa, sb = _span(a), _span(b)
    if sa is None or sb is None:
        return sa is None and sb is None
    return sa[0] <= sb[1] + tolerance and sb[0] <= sa[1] + tolerance


def similarity(a: Finding, b: Finding) -> float:
    ta = f"{a.title} {a.justification}".lower()
    tb = f"{b.title} {b.justification}".lower()
    return SequenceMatcher(None, ta, tb).ratio()


def is_duplicate(a: Finding, b: Finding) -> bool:
    if a.file != b.file or not lines_overlap(a, b):
        return False
    return a.category == b.category or similarity(a, b) >= SIMILARITY_THRESHOLD


def _quality(f: Finding) -> tuple[float, int, int]:
    return f.confidence, -SEVERITY_RANK[f.severity], len(f.justification)


def dedupe(findings: Sequence[Finding]) -> tuple[list[Finding], list[DroppedFinding]]:
    """Fusionne les doublons : le meilleur (confiance, sévérité, justification) est gardé."""
    kept: list[Finding] = []
    dropped: list[DroppedFinding] = []
    for f in sorted(findings, key=_quality, reverse=True):
        twin = next((k for k in kept if is_duplicate(k, f)), None)
        if twin is None:
            kept.append(f)
        else:
            dropped.append(DroppedFinding(finding=f, reason=f"doublon de « {twin.title} »"))
    return kept, dropped


class Verdict(BaseModel):
    id: int
    keep: bool
    confidence: float = Field(ge=0.0, le=1.0)
    severity: Literal["high", "medium", "low"] | None = None
    reason: str = ""


def on_changed_lines(f: Finding, patch: str | None, tolerance: int = LINE_TOLERANCE) -> bool:
    if not patch or f.line_start is None:
        return True
    lines = changed_lines(patch)
    start, end = _span(f) or (0, 0)
    return any(start - tolerance <= n <= end + tolerance for n in lines)


def excerpt_around(
    content: str, spans: Sequence[tuple[int, int]], radius: int = CONTEXT_RADIUS
) -> str:
    """Lignes numérotées autour de chaque intervalle (fusionnés s'ils se touchent)."""
    lines = content.splitlines()
    if not lines:
        return ""
    if not spans:
        spans = [(1, len(lines))]
    merged: list[tuple[int, int]] = []
    for a, b in sorted((max(1, s - radius), min(len(lines), e + radius)) for s, e in spans):
        if merged and a <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], b))
        elif a <= b:
            merged.append((a, b))
    out: list[str] = []
    for a, b in merged:
        if out:
            out.append("   ...")
        out += [f"{n:>5} | {lines[n - 1]}" for n in range(a, b + 1)]
    return "\n".join(out)


def build_judge_message(
    findings: Sequence[Finding],
    patches: Mapping[str, str],
    files: Mapping[str, str] | None = None,
) -> str:
    items = [
        {
            "id": i,
            **f.model_dump(),
            "sur_lignes_modifiees": on_changed_lines(f, patches.get(f.file)),
        }
        for i, f in enumerate(findings)
    ]
    parts = ["Constats à juger :", fence(json.dumps(items, ensure_ascii=False, indent=1))]
    for path in sorted({f.file for f in findings}):
        if path in patches:
            parts += [
                f"Diff annoté de {path} :",
                fence(clip(annotate_patch(patches[path]), 30_000, "diff")),
            ]
        if files and path in files:
            spans = [s for f in findings if f.file == path and (s := _span(f)) is not None]
            parts += [
                f"Extrait de {path} (nouvelle version, numéros de ligne) :",
                fence(clip(excerpt_around(files[path], spans), MAX_CONTEXT_CHARS, "extrait")),
            ]
    parts.append("Réponds uniquement avec l'objet JSON demandé (un verdict par id).")
    return "\n\n".join(parts)


def parse_verdicts(text: str, n: int) -> dict[int, Verdict]:
    data = extract_json(text)
    if not isinstance(data, dict) or not isinstance(data.get("verdicts"), list):
        raise ValueError("clé 'verdicts' absente")
    out: dict[int, Verdict] = {}
    for item in data["verdicts"]:
        try:
            v = Verdict.model_validate(item)
        except ValidationError:
            continue
        if 0 <= v.id < n:
            out[v.id] = v
    if not out and n:
        raise ValueError("aucun verdict valide")
    return out


@dataclass
class JudgeResult:
    findings: list[Finding] = field(default_factory=list)
    dropped: list[DroppedFinding] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0


async def rescore(
    findings: list[Finding],
    patches: Mapping[str, str],
    llm: LLMClient,
    result: JudgeResult,
    *,
    timeout: float = 240.0,
    files: Mapping[str, str] | None = None,
    mode: JudgeMode = "filtre",
    min_confidence: float = 0.6,
) -> list[Finding]:
    """Applique les verdicts du juge LLM ; renvoie les constats gardés (confiance mise à jour)."""
    system = load_prompt("judge")
    messages: list[LLMMessage] = [
        {"role": "user", "content": build_judge_message(findings, patches, files)}
    ]
    verdicts: dict[int, Verdict] | None = None
    for attempt in range(2):
        try:
            with response_schema(JUDGE_OUTPUT_SCHEMA):
                res = await call_with_retries(llm, system, messages, timeout=timeout)
        except LLMError as exc:
            result.warnings.append(f"juge LLM indisponible ({exc}) : confiances d'origine gardées")
            return findings
        result.llm_calls += 1
        result.input_tokens += res.input_tokens
        result.output_tokens += res.output_tokens
        try:
            verdicts = parse_verdicts(res.text, len(findings))
            break
        except (ValueError, json.JSONDecodeError) as exc:
            if attempt == 1:
                result.warnings.append(
                    f"réponse du juge invalide ({exc}) : confiances d'origine gardées"
                )
                return findings
            messages += [
                {"role": "assistant", "content": res.text or "(vide)"},
                {
                    "role": "user",
                    "content": REPAIR_MESSAGE.format(error=exc).replace(
                        "'tool_calls' et 'findings'", "'verdicts'"
                    ),
                },
            ]
    assert verdicts is not None
    kept: list[Finding] = []
    for i, f in enumerate(findings):
        v = verdicts.get(i)
        if v is None:
            result.warnings.append(f"pas de verdict pour « {f.title} » : confiance d'origine")
            kept.append(f)
            continue
        confidence = v.confidence
        if not v.keep and confidence >= 0.5:
            # Verdict incohérent : le juge a noté sa certitude sur le rejet, pas la
            # probabilité que le constat soit réel. On la convertit.
            confidence = round(1.0 - confidence, 3)
        if mode == "moyenne":
            confidence = round((f.confidence + confidence) / 2, 3)
        updated = f.model_copy(
            update={"confidence": confidence, "severity": v.severity or f.severity}
        )
        if mode == "moyenne":
            if confidence < min_confidence:
                result.dropped.append(
                    DroppedFinding(
                        finding=updated,
                        reason=f"moyenne relecteur/juge {confidence:.2f} < seuil "
                        f"{min_confidence:.2f} (juge : {v.reason})",
                    )
                )
            else:
                kept.append(updated)
        elif not v.keep:
            result.dropped.append(
                DroppedFinding(finding=updated, reason=f"rejeté par le juge : {v.reason}")
            )
        else:
            kept.append(updated)
    return kept


async def judge(
    findings: Sequence[Finding],
    patches: Mapping[str, str],
    llm: LLMClient | None,
    *,
    min_confidence: float = 0.6,
    timeout: float = 240.0,
    files: Mapping[str, str] | None = None,
    mode: JudgeMode = "filtre",
) -> JudgeResult:
    """Chaîne complète du juge. Sans ``llm``, seuls la fusion et le filtre s'appliquent."""
    result = JudgeResult()
    unique, dups = dedupe(findings)
    result.dropped.extend(dups)
    if llm is not None and unique:
        unique = await rescore(
            unique,
            patches,
            llm,
            result,
            timeout=timeout,
            files=files,
            mode=mode,
            min_confidence=min_confidence,
        )
    for f in unique:
        if f.confidence < min_confidence:
            result.dropped.append(
                DroppedFinding(
                    finding=f, reason=f"confiance {f.confidence:.2f} < seuil {min_confidence:.2f}"
                )
            )
        else:
            result.findings.append(f)
    result.findings = sort_findings(result.findings)
    return result
