"""Reviewer : un appel LLM (ou une courte boucle d'agent avec outils) par morceau de diff.

Le reviewer ne renvoie que des ``Finding`` validés par Pydantic. Une réponse qui n'est pas
du JSON valide déclenche **une** demande de réparation ; si elle échoue encore, le morceau
est abandonné avec un avertissement (jamais de plantage de toute la revue).
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Sequence
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from .fetch import RepoSource
from .llm import (
    LLMClient,
    LLMContextError,
    LLMMessage,
    Sleep,
    call_with_retries,
    response_schema,
)
from .models import (
    REVIEWER_OUTPUT_SCHEMA,
    Finding,
    PRInfo,
    ReviewTask,
    ToolCall,
    reviewer_output_schema,
)
from .tools import Toolbox

log = logging.getLogger(__name__)

MAX_TOOL_OUTPUT_CHARS = 20_000
MAX_CONTEXT_CHARS = 40_000
OPEN, CLOSE = "<<<DONNEES_PR", "DONNEES_PR>>>"


def prompts_dir() -> Path:
    env = os.environ.get("REVIEWER_PROMPTS_DIR")
    return Path(env) if env else Path(__file__).resolve().parents[2] / "prompts"


@cache
def load_prompt(name: str) -> str:
    return (prompts_dir() / f"{name}.md").read_text(encoding="utf-8")


def clip(text: str, limit: int, label: str) -> str:
    """Tronque explicitement (jamais en silence)."""
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n[... {label} tronqué : {len(text) - limit} caractères omis ...]"


def fence(text: str) -> str:
    """Encadre une donnée non fiable ; neutralise un éventuel délimiteur de fermeture."""
    return f"{OPEN}\n{text.replace(CLOSE, 'DONNEES_PR>>(neutralisé)')}\n{CLOSE}"


def annotate_patch(patch: str) -> str:
    """Préfixe chaque ligne du diff par son numéro dans la nouvelle version du fichier."""
    from .diff import HUNK_RE

    out: list[str] = []
    n = 0
    for line in patch.splitlines():
        m = HUNK_RE.match(line)
        if m or line.startswith("@@"):
            if m:
                n = int(m.group(3))
            out.append(f"{'':>6}  {line}")
        elif line.startswith("-") or line.startswith("\\"):
            out.append(f"{'':>6}  {line}")
        else:
            out.append(f"{n:>6}  {line}")
            n += 1
    return "\n".join(out)


def build_user_message(task: ReviewTask, pr: PRInfo) -> str:
    c = task.chunk
    parts = [
        f"Pull request : {pr.url or pr.repo}",
        "Titre et description de la PR :",
        fence(clip(f"{pr.title}\n\n{pr.body}", 4000, "description")),
        f"Fichier : {c.file} (statut : {task.file_status}) — morceau {c.index + 1}/{c.total}, "
        f"lignes {', '.join(f'{a}-{b}' for a, b in c.line_ranges) or '?'}",
    ]
    if c.truncated:
        parts.append(
            "ATTENTION : fichier trop volumineux, analysé partiellement "
            "(ce morceau est une tranche d'un hunk plus grand)."
        )
    parts += [
        *task.notes,
        "Diff annoté (numéro de ligne de la nouvelle version, puis ligne) :",
        fence(annotate_patch(c.patch)),
    ]
    if task.full_file is not None:
        parts += [
            f"Contenu complet de {c.file} à la révision de la PR :",
            fence(clip(task.full_file, MAX_CONTEXT_CHARS, "fichier")),
        ]
    if task.test_file and task.test_file_content is not None:
        parts += [
            f"Fichier de test lié ({task.test_file}) :",
            fence(clip(task.test_file_content, MAX_CONTEXT_CHARS // 2, "test")),
        ]
    elif task.test_file is None:
        parts.append("Aucun fichier de test lié n'a été trouvé pour ce fichier.")
    parts.append("Réponds uniquement avec l'objet JSON demandé.")
    return "\n\n".join(parts)


def extract_json(text: str) -> Any:
    """Extrait le premier objet JSON d'une réponse (tolère un bloc ```json autour)."""
    start = text.find("{")
    if start < 0:
        raise ValueError("aucun objet JSON dans la réponse")
    obj, _ = json.JSONDecoder().raw_decode(text[start:])
    return obj


@dataclass
class ParsedOutput:
    tool_calls: list[ToolCall]
    findings: list[Finding]
    invalid: int = 0


def parse_reviewer_output(text: str) -> ParsedOutput:
    """Valide la réponse. Lève ``ValueError`` si elle est inexploitable (→ réparation)."""
    data = extract_json(text)
    if not isinstance(data, dict) or not ({"findings", "tool_calls"} & data.keys()):
        raise ValueError("objet JSON sans clé 'findings' ni 'tool_calls'")
    raw_findings = data.get("findings") or []
    raw_calls = data.get("tool_calls") or []
    if not isinstance(raw_findings, list) or not isinstance(raw_calls, list):
        raise ValueError("'findings' et 'tool_calls' doivent être des listes")
    findings: list[Finding] = []
    invalid = 0
    for item in raw_findings:
        try:
            findings.append(Finding.model_validate(item))
        except ValidationError:
            invalid += 1
    calls: list[ToolCall] = []
    for item in raw_calls:
        try:
            calls.append(ToolCall.model_validate(item))
        except ValidationError:
            invalid += 1
    if invalid and not findings and not calls:
        raise ValueError(f"{invalid} élément(s) ne respectent pas le schéma")
    return ParsedOutput(calls, findings, invalid)


async def run_tools(
    calls: Sequence[ToolCall], source: RepoSource, tools: Toolbox | None = None
) -> str:
    out: list[str] = []
    for call in calls[:3]:
        if tools is not None:
            args = ", ".join(
                f"{k}={v}"
                for k in ("path", "query", "symbol", "start_line", "end_line")
                if (v := getattr(call, k)) is not None
            )
            body = clip(await tools.call(call), MAX_TOOL_OUTPUT_CHARS, "résultat")
            out.append(f"{call.name}({args}) :\n{fence(body)}")
        elif call.name == "read_file" and call.path:
            text = await source.read_file(call.path)
            body = (
                clip(text, MAX_TOOL_OUTPUT_CHARS, "fichier")
                if text is not None
                else ("(fichier introuvable ou non textuel)")
            )
            out.append(f"read_file({call.path}) :\n{fence(body)}")
        elif call.name == "search_repo" and call.query:
            hits = await source.search(call.query)
            out.append(f"search_repo({call.query}) :\n{fence(chr(10).join(hits) or '(aucun)')}")
        else:
            out.append(f"{call.name} : paramètres manquants")
    if len(calls) > 3:
        out.append("(seuls les 3 premiers appels d'outils ont été exécutés)")
    return "\n\n".join(out)


@dataclass
class ReviewOutcome:
    findings: list[Finding] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0


REPAIR_MESSAGE = (
    "Ta réponse précédente n'est pas exploitable ({error}). Renvoie uniquement l'objet JSON "
    "demandé, avec les clés 'tool_calls' et 'findings', sans texte autour."
)


async def review_task(
    task: ReviewTask,
    pr: PRInfo,
    llm: LLMClient,
    source: RepoSource,
    *,
    max_iterations: int = 3,
    timeout: float = 180.0,
    max_retries: int = 3,
    sleep: Sleep | None = None,
    tools: Toolbox | None = None,
) -> ReviewOutcome:
    """Revoit un morceau : boucle bornée (outils → réponse finale), JSON validé."""
    system = load_prompt("reviewer")
    schema = REVIEWER_OUTPUT_SCHEMA
    note = ""
    if tools is not None:
        schema = reviewer_output_schema(tools.names)
        note = "\n\n" + tools.prompt_note()
    messages: list[LLMMessage] = [{"role": "user", "content": build_user_message(task, pr) + note}]
    outcome = ReviewOutcome()
    label = f"{task.chunk.file}#{task.chunk.index + 1}"
    repaired = False
    tool_rounds = 0
    kwargs: dict[str, Any] = {"timeout": timeout, "max_retries": max_retries}
    if sleep is not None:
        kwargs["sleep"] = sleep
    reduced = False
    while True:
        try:
            with response_schema(schema):
                result = await call_with_retries(llm, system, messages, **kwargs)
        except LLMContextError:
            # Fenêtre trop petite (modèle local) : un seul repli, avec le diff seul.
            if reduced or len(messages) > 1:
                raise
            reduced = True
            outcome.warnings.append(
                f"{label} : contexte réduit (fichier complet et test omis, prompt trop long)"
            )
            lite = task.model_copy(
                update={
                    "full_file": None,
                    "test_file_content": None,
                    "notes": [
                        *task.notes,
                        "Contexte réduit : le fichier complet et le test ont été omis "
                        "(prompt trop long pour le modèle) ; utilise read_file au besoin.",
                    ],
                }
            )
            messages = [{"role": "user", "content": build_user_message(lite, pr) + note}]
            continue
        outcome.llm_calls += 1
        outcome.input_tokens += result.input_tokens
        outcome.output_tokens += result.output_tokens
        try:
            parsed = parse_reviewer_output(result.text)
        except (ValueError, json.JSONDecodeError) as exc:
            if repaired:
                outcome.warnings.append(
                    f"{label} : JSON invalide après réparation, morceau abandonné ({exc})"
                )
                log.warning("%s : JSON invalide après réparation", label)
                return outcome
            repaired = True
            messages += [
                {"role": "assistant", "content": result.text or "(vide)"},
                {"role": "user", "content": REPAIR_MESSAGE.format(error=exc)},
            ]
            continue
        if parsed.invalid:
            outcome.warnings.append(f"{label} : {parsed.invalid} élément(s) invalide(s) ignoré(s)")
        if parsed.tool_calls and tool_rounds < max_iterations:
            tool_rounds += 1
            results = await run_tools(parsed.tool_calls, source, tools)
            note = (
                ""
                if tool_rounds < max_iterations
                else "\n\nC'était ton dernier appel d'outils : donne maintenant ta réponse finale."
            )
            messages += [
                {"role": "assistant", "content": result.text},
                {"role": "user", "content": f"Résultats des outils :\n\n{results}{note}"},
            ]
            continue
        for f in parsed.findings:
            if f.file != task.chunk.file:
                f.file = task.chunk.file  # un reviewer ne revoit qu'un fichier
        outcome.findings = parsed.findings
        return outcome
