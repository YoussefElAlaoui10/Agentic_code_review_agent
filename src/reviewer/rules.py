"""Relecteur à règles, **sans LLM** : gratuit, hors ligne, déterministe.

Il remplace le reviewer LLM (même interface `review()` → `ChunkReview`) et sert de
référence de base pour le benchmark. Il ne signale que des problèmes **réels**,
détectés sur les lignes ajoutées par la PR :

1. **ruff** (Python) : analyse statique du fichier à la tête de la PR (nom non défini,
   import inutilisé, argument par défaut mutable…). ruff lit le code sans jamais
   l'exécuter ; seuls les diagnostics qui tombent sur des lignes ajoutées sont gardés.
2. **Règles ciblées** (Python, JS/TS, C) : point d'arrêt oublié, `except` trop large ou
   exception avalée, `eval`/`exec`, `shell=True`, secret en clair, fonctions C dangereuses…
3. **Tests manquants** : la logique d'un fichier de code change et la PR ne modifie
   aucun test lié (information fournie par l'orchestrateur).

Limites assumées : aucune compréhension du sens du code ; les vrais bugs de logique
(mauvaise condition, oubli d'un cas) lui échappent. C'est le rôle du reviewer LLM.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import posixpath
import re
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass

from reviewer.fetch import HUNK_RE
from reviewer.models import (
    Category,
    Chunk,
    ChunkReview,
    Finding,
    PullRequestInfo,
    RelatedFile,
    Severity,
)

log = logging.getLogger(__name__)

RULES_MODEL = "règles (sans LLM)"
RULES_VERSION = "règles-2"

RUFF_SELECT = "F,E9,B,PLE"
RUFF_TIMEOUT = 30.0


def added_lines(patch: str) -> list[tuple[int, str]]:
    """(numéro dans la nouvelle version, code) de chaque ligne ajoutée du patch."""
    out: list[tuple[int, str]] = []
    new_line: int | None = None
    for line in patch.splitlines():
        match = HUNK_RE.match(line)
        if match:
            new_line = int(match[3])
        elif new_line is not None:
            marker = line[:1]
            if marker == "+":
                out.append((new_line, line[1:]))
            if marker in ("+", " "):
                new_line += 1
    return out


def _ext(path: str) -> str:
    return posixpath.splitext(path)[1].lower()


def _is_test(path: str) -> bool:
    name = posixpath.basename(path)
    parts = path.split("/")
    return (
        name.startswith("test_")
        or name.endswith(("_test.py", ".test.js", ".test.ts", ".spec.js", ".spec.ts"))
        or any(p in ("tests", "test", "__tests__") for p in parts[:-1])
    )


def _code_part(line: str, ext: str) -> str:
    """Retire un commentaire de fin de ligne (approximation suffisante pour les règles)."""
    marker = "#" if ext == ".py" else "//"
    stripped = line.lstrip()
    if stripped.startswith(marker) or (ext in (".c", ".h") and stripped.startswith("/*")):
        return ""
    return line


# --------------------------------------------------------------------------- règles ligne à ligne


@dataclass(frozen=True)
class LineRule:
    rule_id: str
    extensions: frozenset[str]
    pattern: re.Pattern[str]
    category: Category
    severity: Severity
    confidence: float
    title: str
    why: str
    suggestion: str
    skip_tests: bool = False


PY = frozenset({".py"})
JS = frozenset({".js", ".jsx", ".ts", ".tsx", ".mjs"})
C = frozenset({".c", ".h", ".cpp", ".cc"})
ANY = frozenset(
    {".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".c", ".h", ".cpp", ".cc", ".go", ".rs", ".java"}
)

LINE_RULES: tuple[LineRule, ...] = (
    LineRule(
        "debug-breakpoint",
        PY,
        re.compile(r"\b(breakpoint\(\)|pdb\.set_trace\(\)|ipdb\.set_trace\(\))"),
        "bug",
        "high",
        0.9,
        "Point d'arrêt de débogage oublié",
        "`{code}` interrompt l'exécution et ouvre un débogueur interactif.",
        "Supprimer l'appel avant la fusion.",
    ),
    LineRule(
        "debug-debugger",
        JS,
        re.compile(r"^\s*debugger\s*;?\s*$"),
        "bug",
        "high",
        0.9,
        "Instruction `debugger` oubliée",
        "`{code}` met le programme en pause quand les outils de développement sont ouverts.",
        "Supprimer l'instruction.",
    ),
    LineRule(
        "bare-except",
        PY,
        re.compile(r"^\s*except\s*:"),
        "bug",
        "medium",
        0.75,
        "`except:` nu attrape toutes les exceptions",
        "`{code}` attrape aussi `KeyboardInterrupt` et `SystemExit`, et masque les vraies erreurs.",
        "Attraper les exceptions précises attendues (`except ValueError:`…).",
    ),
    LineRule(
        "eval-exec",
        PY,
        re.compile(r"(?<![\w.])(eval|exec)\("),
        "bug",
        "high",
        0.7,
        "Exécution dynamique de code (`eval`/`exec`)",
        "`{code}` exécute du code construit à l'exécution : faille si l'entrée n'est pas maîtrisée.",
        "Utiliser `ast.literal_eval` ou une logique explicite.",
        skip_tests=True,
    ),
    LineRule(
        "shell-true",
        PY,
        re.compile(r"\bshell\s*=\s*True\b"),
        "bug",
        "medium",
        0.7,
        "`shell=True` : risque d'injection de commande",
        "`{code}` passe la commande à un shell ; une valeur non maîtrisée peut injecter des commandes.",
        "Passer une liste d'arguments sans `shell=True`.",
    ),
    LineRule(
        "tls-verify-off",
        PY,
        re.compile(r"\bverify\s*=\s*False\b"),
        "bug",
        "medium",
        0.75,
        "Vérification TLS désactivée",
        "`{code}` désactive la vérification du certificat : interception possible.",
        "Garder la vérification, ou fournir le certificat attendu.",
    ),
    LineRule(
        "hardcoded-secret",
        ANY,
        re.compile(
            r"(?i)\b(api[_-]?key|secret|password|passwd|token)\b\s*[:=]\s*['\"][^'\"\s]{12,}['\"]"
        ),
        "bug",
        "high",
        0.8,
        "Secret écrit en clair dans le code",
        "`{code}` semble contenir un identifiant ; il sera visible dans l'historique Git.",
        "Lire la valeur depuis une variable d'environnement et révoquer ce secret.",
        skip_tests=True,
    ),
    LineRule(
        "c-unsafe-copy",
        C,
        re.compile(r"\b(gets|strcpy|strcat|sprintf|vsprintf)\s*\("),
        "bug",
        "medium",
        0.7,
        "Fonction C sans contrôle de taille",
        "`{code}` n'impose aucune limite de taille : risque de dépassement de tampon.",
        "Utiliser `fgets`, `snprintf`, `strncpy`/`strlcpy` avec la taille du tampon.",
    ),
    LineRule(
        "none-comparison",
        PY,
        re.compile(r"[=!]=\s*None\b"),
        "style",
        "low",
        0.75,
        "Comparaison à `None` avec `==`/`!=`",
        "`{code}` : la convention Python (PEP 8) est `is None` / `is not None`.",
        "Écrire `is None` ou `is not None`.",
    ),
    LineRule(
        "debug-print",
        PY,
        re.compile(r"^\s*print\("),
        "style",
        "low",
        0.6,
        "`print` probablement laissé pour le débogage",
        "`{code}` écrit sur la sortie standard depuis du code de bibliothèque.",
        "Utiliser `logging` ou supprimer l'appel.",
        skip_tests=True,
    ),
    LineRule(
        "debug-console",
        JS,
        re.compile(r"\bconsole\.(log|debug)\("),
        "style",
        "low",
        0.6,
        "`console.log` probablement laissé pour le débogage",
        "`{code}` écrit dans la console depuis le code livré.",
        "Supprimer l'appel ou passer par un logger.",
        skip_tests=True,
    ),
    LineRule(
        "todo",
        ANY,
        re.compile(r"\b(TODO|FIXME|XXX)\b"),
        "style",
        "low",
        0.6,
        "Marqueur TODO/FIXME ajouté",
        "`{code}` : la PR introduit un travail laissé inachevé.",
        "Terminer, ou ouvrir un ticket et y faire référence.",
    ),
)


def _finding(file: str, line: int | None, rule: LineRule | None = None, **kw: object) -> Finding:
    data: dict[str, object] = {"file": file, "line_start": line, "line_end": line}
    if rule is not None:
        data.update(
            severity=rule.severity,
            category=rule.category,
            title=rule.title,
            confidence=rule.confidence,
            suggestion=rule.suggestion,
        )
    data.update(kw)
    return Finding.model_validate(data)


def apply_line_rules(file: str, lines: list[tuple[int, str]]) -> list[Finding]:
    ext = _ext(file)
    is_test = _is_test(file)
    findings: list[Finding] = []
    for index, (no, raw) in enumerate(lines):
        code = _code_part(raw, ext)
        rules_source = raw if "TODO" in raw or "FIXME" in raw or "XXX" in raw else code
        for rule in LINE_RULES:
            if ext not in rule.extensions or (rule.skip_tests and is_test):
                continue
            text = rules_source if rule.rule_id == "todo" else code
            if text and rule.pattern.search(text):
                snippet = raw.strip()[:80]
                findings.append(
                    _finding(file, no, rule, justification=rule.why.format(code=snippet))
                )
        # Exception avalée : `except …:` suivi d'un `pass` sur la ligne ajoutée suivante.
        if ext == ".py" and re.match(r"^\s*except\b[^:]*:\s*$", code):
            nxt = lines[index + 1] if index + 1 < len(lines) else None
            if nxt and nxt[0] == no + 1 and re.match(r"^\s*pass\s*$", nxt[1]):
                findings.append(
                    _finding(
                        file,
                        no,
                        None,
                        severity="medium",
                        category="bug",
                        confidence=0.7,
                        title="Exception avalée silencieusement",
                        justification=f"`{raw.strip()}` suivi de `pass` : l'erreur disparaît sans trace.",
                        suggestion="Journaliser l'exception ou la laisser remonter.",
                    )
                )
    return findings


# --------------------------------------------------------------------------- ruff

RUFF_MAPPING: tuple[tuple[Callable[[str], bool], Category, Severity, float], ...] = (
    (lambda c: c == "F821" or c.startswith(("E9", "F63", "F7", "PLE")), "bug", "high", 0.9),
    (lambda c: c in ("B028", "B905", "B007", "B009", "B010"), "style", "low", 0.65),
    (lambda c: c.startswith("B") or c in ("F811", "F823"), "bug", "medium", 0.75),
    (lambda c: c in ("F401", "F841", "F541"), "style", "low", 0.75),
)


def classify_ruff(code: str) -> tuple[Category, Severity, float]:
    for match, category, severity, confidence in RUFF_MAPPING:
        if match(code):
            return category, severity, confidence
    return "style", "low", 0.6


async def run_ruff(path: str, source: str) -> list[dict[str, object]]:
    """Diagnostics ruff (JSON) pour `source`, lu sur l'entrée standard. Jamais exécuté."""
    proc = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "ruff",
        "check",
        "--no-cache",
        "--isolated",
        "--exit-zero",
        "--select",
        RUFF_SELECT,
        "--output-format",
        "json",
        "--stdin-filename",
        path,
        "-",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(source.encode("utf-8")), RUFF_TIMEOUT)
    except TimeoutError:
        proc.kill()
        raise
    if proc.returncode != 0:
        raise RuntimeError(err.decode("utf-8", "replace")[:300])
    data = json.loads(out.decode("utf-8") or "[]")
    return data if isinstance(data, list) else []


def full_source(chunk: Chunk, related: list[RelatedFile], file_status: str) -> str | None:
    """Contenu complet du fichier à la tête de la PR, s'il est disponible."""
    for rel in related:
        if rel.path == chunk.file and rel.role.startswith("fichier complet"):
            return rel.content
    if file_status == "added" and chunk.total == 1:
        return "\n".join(code for _, code in added_lines(chunk.patch)) + "\n"
    return None


# --------------------------------------------------------------------------- relecteur


_LOGIC = re.compile(
    r"^\s*(def |class |if |elif |else|for |while |return\b|raise\b|except|try:|switch|case )"
)
_DEFINITION = re.compile(r"^\s*(async\s+)?(def|class)\s+\w+|^\s*(export\s+)?function\s+\w+")
_NO_TEST_AT_ALL = "ne modifie aucun fichier de test"
_NO_RELATED_TEST = "aucun ne semble lié"


def removed_lines(patch: str) -> list[str]:
    return [
        line[1:]
        for line in patch.splitlines()
        if line.startswith("-") and not line.startswith("---")
    ]


def _normalize(line: str, ext: str) -> str:
    """Code sans commentaire de fin ni espaces, pour comparer ajouts et suppressions."""
    marker = "#" if ext == ".py" else "//"
    code = line.split(f" {marker}", 1)[0]
    return " ".join(code.split())


def logic_grows(path: str, added: list[tuple[int, str]], removed: list[str]) -> bool:
    """Vrai si le diff ajoute de la logique, et pas seulement la réécrit.

    - une nouvelle définition (fonction, classe) absente des suppressions, ou
    - des lignes de logique nouvelles, plus nombreuses que les lignes de logique supprimées.
    Un changement de commentaire ou une fusion de conditions ne compte pas.
    """
    ext = _ext(path)
    removed_norm = {_normalize(r, ext) for r in removed}
    new_logic = [
        code
        for _, code in added
        if _LOGIC.match(code) and _normalize(code, ext) not in removed_norm
    ]
    if any(_DEFINITION.match(code) for code in new_logic):
        return True
    removed_logic = sum(1 for r in removed if _LOGIC.match(r))
    added_logic = sum(1 for _, code in added if _LOGIC.match(code))
    return bool(new_logic) and added_logic > removed_logic


class RuleReviewer:
    """Même interface que `Reviewer`, sans LLM."""

    # Aucun token à économiser : l'orchestrateur joint les fichiers complets (pour ruff).
    wants_full_files = True

    def __init__(self, *, use_ruff: bool = True) -> None:
        self.use_ruff = use_ruff
        self.model = RULES_MODEL
        self.prompt_version = hashlib.sha256(RULES_VERSION.encode()).hexdigest()[:8]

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
        result = ChunkReview(chunk_key=chunk.key, file=chunk.file, model=self.model)
        lines = added_lines(chunk.patch)
        added = {no for no, _ in lines}
        findings = apply_line_rules(chunk.file, lines)

        if self.use_ruff and _ext(chunk.file) == ".py" and lines:
            source = full_source(chunk, related or [], file_status)
            if source is None:
                result.warnings.append(
                    "ruff non lancé : fichier complet indisponible (extrait seulement)"
                )
            else:
                try:
                    for diag in await run_ruff(chunk.file, source):
                        location = diag.get("location")
                        row = location.get("row") if isinstance(location, dict) else None
                        code = str(diag.get("code") or "")
                        if not isinstance(row, int) or row not in added or not code:
                            continue
                        category, severity, confidence = classify_ruff(code)
                        findings.append(
                            _finding(
                                chunk.file,
                                row,
                                None,
                                category=category,
                                severity=severity,
                                confidence=confidence,
                                title=f"ruff {code} : {diag.get('message')}",
                                justification=(
                                    f"ruff signale {code} sur la ligne ajoutée "
                                    f"`{dict(lines).get(row, '').strip()[:80]}` : {diag.get('message')}."
                                ),
                                suggestion=None,
                            )
                        )
                except (OSError, RuntimeError, TimeoutError, json.JSONDecodeError) as exc:
                    message = f"ruff indisponible ({type(exc).__name__}) : analyse statique ignorée"
                    log.warning("%s : %s", chunk.key, message)
                    result.warnings.append(message)

        all_notes = " ".join(notes or [])
        no_test_at_all = _NO_TEST_AT_ALL in all_notes
        if (
            not _is_test(chunk.file)
            and _ext(chunk.file) in ANY
            and (no_test_at_all or _NO_RELATED_TEST in all_notes)
            and logic_grows(chunk.file, lines, removed_lines(chunk.patch))
        ):
            findings.append(
                _finding(
                    chunk.file,
                    None,
                    None,
                    category="test",
                    severity="medium",
                    confidence=0.65 if no_test_at_all else 0.6,
                    title="Nouvelle logique sans test associé dans la PR",
                    justification=(
                        "Le diff ajoute de la logique (nouvelle définition ou nouvelles branches, "
                        "pas une simple réécriture) et la PR ne modifie aucun test lié à ce fichier."
                    ),
                    suggestion="Ajouter un test qui couvre le nouveau comportement.",
                )
            )

        result.findings = findings
        result.duration_s = round(time.perf_counter() - started, 3)
        return result
