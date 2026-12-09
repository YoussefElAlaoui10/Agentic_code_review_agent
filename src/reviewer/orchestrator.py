"""Orchestrateur : planifie les tâches de revue et lance les reviewers en parallèle.

1. **Plan** : à partir des fichiers modifiés et de la description de la PR, décide
   quels morceaux relire et quel contexte joindre à chacun (fichier complet à la
   tête de la PR, fichier de test associé, liste des tests modifiés par la PR).
2. **Exécution** : un reviewer par morceau, `asyncio.gather` borné par un
   `asyncio.Semaphore(concurrency)`. Une erreur sur un morceau est consignée et
   n'interrompt jamais la revue.
3. **Mesures** : durée de chaque morceau, durée murale de la phase parallèle et
   somme des durées (pour calculer l'accélération par rapport au séquentiel).
"""

from __future__ import annotations

import asyncio
import logging
import os
import posixpath
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from reviewer.cache import DiskCache
from reviewer.fetch import (
    DEFAULT_IGNORE_GLOBS,
    FetchedPullRequest,
    GitHubClient,
    GitHubError,
    fetch_pull_request,
)
from reviewer.judge import Judge, JudgeConfig
from reviewer.llm import LLMClient, make_llm
from reviewer.models import (
    ChangedFile,
    Chunk,
    ChunkReview,
    PullRequestInfo,
    RelatedFile,
    ReviewReport,
    ReviewStats,
    ReviewTask,
    Timings,
)
from reviewer.reviewer import Reviewer
from reviewer.rules import RuleReviewer
from reviewer.simulated import SimulatedLLM

DEFAULT_PROVIDER = "rules"

log = logging.getLogger(__name__)

# ≈ 3 000 tokens : tient dans les quotas des offres gratuites.
MAX_FULL_FILE_CHARS = 12_000
# Relecteur sans LLM : fichiers entiers (jusqu'à ~2 Mo) pour l'analyse statique locale.
FULL_FILE_LIMIT = 2_000_000
MAX_TEST_LOOKUPS = 3

_TEST_SUFFIXES = ("_test.py", "_test.go", ".test.ts", ".test.js", ".spec.ts", ".spec.js")
_CODE_EXTENSIONS = {".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".c", ".h", ".cpp"}


# --------------------------------------------------------------------------- heuristiques


def is_test_path(path: str) -> bool:
    name = posixpath.basename(path)
    parts = path.split("/")
    return (
        name.startswith("test_")
        or name.endswith(_TEST_SUFFIXES)
        or name.endswith(("Test.java", "Tests.java"))
        or any(p in ("tests", "test", "__tests__", "testing") for p in parts[:-1])
    )


def is_code_path(path: str) -> bool:
    return posixpath.splitext(path)[1] in _CODE_EXTENSIONS


def candidate_test_paths(path: str) -> list[str]:
    """Emplacements plausibles du fichier de test d'un module (Python d'abord)."""
    directory, name = posixpath.split(path)
    stem, ext = posixpath.splitext(name)
    if ext == ".py":
        parent = posixpath.dirname(directory)
        candidates = [
            posixpath.join(directory, "tests", f"test_{stem}.py"),
            posixpath.join(directory, f"test_{stem}.py"),
            posixpath.join("tests", f"test_{stem}.py"),
        ]
        if parent:
            candidates.append(posixpath.join(parent, "tests", f"test_{stem}.py"))
        return candidates
    if ext in (".ts", ".js", ".tsx", ".jsx"):
        return [
            posixpath.join(directory, f"{stem}.test{ext}"),
            posixpath.join(directory, f"{stem}.spec{ext}"),
            posixpath.join(directory, "__tests__", f"{stem}.test{ext}"),
        ]
    if ext == ".go":
        return [posixpath.join(directory, f"{stem}_test.go")]
    return []


def matching_tests(path: str, test_files: Sequence[str]) -> list[str]:
    """Tests de la PR qui semblent couvrir `path` (même nom de module)."""
    stem = posixpath.splitext(posixpath.basename(path))[0].lower()
    if len(stem) < 3 or stem in ("__init__", "index", "utils", "core", "main"):
        exact = set(candidate_test_paths(path))
        return [t for t in test_files if t in exact]
    return [t for t in test_files if stem in posixpath.basename(t).lower()]


def excerpt_around(
    text: str, line_start: int, line_end: int, max_chars: int
) -> tuple[str, int, int]:
    """Extrait numéroté du fichier, centré sur [line_start, line_end], sous `max_chars`.

    Renvoie (extrait, première ligne, dernière ligne), numéros à partir de 1.
    """
    lines = text.splitlines()
    if not lines:
        return "", 0, 0
    lo = min(max(line_start, 1), len(lines)) - 1
    hi = min(max(line_end, line_start, 1), len(lines)) - 1
    overhead = 10  # "{n:>6} | " + saut de ligne

    def cost(i: int) -> int:
        return len(lines[i]) + overhead

    size = sum(cost(i) for i in range(lo, hi + 1))
    grew = True
    while grew:
        grew = False
        if lo > 0 and size + cost(lo - 1) <= max_chars:
            lo -= 1
            size += cost(lo)
            grew = True
        if hi < len(lines) - 1 and size + cost(hi + 1) <= max_chars:
            hi += 1
            size += cost(hi)
            grew = True
    body = "\n".join(f"{i + 1:>6} | {lines[i]}" for i in range(lo, hi + 1))
    return body, lo + 1, hi + 1


def file_context(chunk: Chunk, full: str, config: OrchestratorConfig) -> RelatedFile:
    """Fichier entier s'il tient dans le budget, sinon un extrait autour du morceau."""
    if len(full) <= config.max_full_file_chars:
        return RelatedFile(path=chunk.file, content=full, role="fichier complet à la tête de la PR")
    total = full.count("\n") + 1
    start = chunk.line_start or 1
    end = chunk.line_end or start
    body, first, last = excerpt_around(full, start, end, config.max_full_file_chars)
    return RelatedFile(
        path=chunk.file,
        content=body,
        role=f"extrait du fichier à la tête de la PR, lignes {first}-{last} sur {total}",
    )


# --------------------------------------------------------------------------- orchestrateur


@dataclass
class OrchestratorConfig:
    concurrency: int = 3
    attach_full_file: bool = True
    attach_tests: bool = True
    max_full_file_chars: int = MAX_FULL_FILE_CHARS
    context_concurrency: int = 8


class ChunkReviewer(Protocol):
    """Ce que l'orchestrateur attend d'un relecteur : LLM (`Reviewer`) ou règles."""

    @property
    def model(self) -> str: ...

    prompt_version: str

    async def review(
        self,
        chunk: Chunk,
        *,
        pr: PullRequestInfo | None = None,
        related: list[RelatedFile] | None = None,
        file_status: str = "modified",
        notes: list[str] | None = None,
    ) -> ChunkReview: ...


class Orchestrator:
    def __init__(
        self,
        reviewer: ChunkReviewer,
        github: GitHubClient | None = None,
        config: OrchestratorConfig | None = None,
    ) -> None:
        self.reviewer = reviewer
        self.github = github
        self.config = config or OrchestratorConfig()
        if self.config.concurrency < 1:
            raise ValueError("concurrency doit être ≥ 1")

    # -- plan -------------------------------------------------------------

    async def _read(self, info: PullRequestInfo, path: str) -> str | None:
        if self.github is None:
            return None
        try:
            return await self.github.get_file(info.ref, path, info.head_sha)
        except GitHubError as exc:
            log.warning("Contexte indisponible pour %s : %s", path, exc)
            return None

    async def _context_for(
        self, file: ChangedFile, info: PullRequestInfo, pr_tests: list[str]
    ) -> tuple[str | None, list[RelatedFile], list[str]]:
        """Renvoie (contenu du fichier à la tête de la PR, tests associés, remarques)."""
        related: list[RelatedFile] = []
        notes: list[str] = []
        cfg = self.config

        # Fichier à la tête de la PR (inutile pour un fichier ajouté : le patch
        # contient déjà tout le fichier). Découpé par morceau dans `plan`.
        full: str | None = None
        if cfg.attach_full_file and file.status != "added" and is_code_path(file.filename):
            full = await self._read(info, file.filename)

        if is_test_path(file.filename) or not is_code_path(file.filename):
            return full, related, notes

        # Tests : d'abord ceux modifiés par la PR, sinon un test existant du dépôt.
        in_pr = matching_tests(file.filename, pr_tests)
        if in_pr:
            notes.append(f"La PR modifie des tests liés à ce fichier : {', '.join(in_pr)}.")
        elif pr_tests:
            notes.append(
                "La PR modifie des tests, mais aucun ne semble lié à ce fichier : "
                f"{', '.join(pr_tests[:10])}."
            )
        else:
            notes.append("La PR ne modifie aucun fichier de test.")

        if cfg.attach_tests:
            lookup = in_pr[:1] or candidate_test_paths(file.filename)[:MAX_TEST_LOOKUPS]
            for candidate in lookup:
                content = await self._read(info, candidate)
                if content is not None:
                    related.append(
                        RelatedFile(
                            path=candidate,
                            content=content[: cfg.max_full_file_chars],
                            role="test associé (version de la PR)",
                        )
                    )
                    break
        return full, related, notes

    async def plan(self, pr: FetchedPullRequest) -> list[ReviewTask]:
        """Décide quoi relire et avec quel contexte. Ordre : plus gros morceaux d'abord
        (réduit la durée murale quand le nombre de morceaux dépasse la concurrence)."""
        pr_tests = [f.filename for f in pr.files if is_test_path(f.filename)]
        by_name = {f.filename: f for f in pr.files}
        sem = asyncio.Semaphore(self.config.context_concurrency)

        async def context(
            file: ChangedFile,
        ) -> tuple[str | None, list[RelatedFile], list[str]]:
            async with sem:
                return await self._context_for(file, pr.info, pr_tests)

        files_with_chunks = list(dict.fromkeys(c.file for c in pr.chunks))
        contexts = await asyncio.gather(*(context(by_name[name]) for name in files_with_chunks))
        ctx_by_file = dict(zip(files_with_chunks, contexts, strict=True))

        tasks: list[ReviewTask] = []
        for chunk in pr.chunks:
            full, tests, notes = ctx_by_file[chunk.file]
            related = [] if full is None else [file_context(chunk, full, self.config)]
            tasks.append(
                ReviewTask(
                    chunk=chunk,
                    file_status=by_name[chunk.file].status,
                    related=related + tests,
                    notes=notes,
                )
            )
        tasks.sort(key=lambda t: len(t.chunk.patch), reverse=True)
        return tasks

    # -- exécution --------------------------------------------------------

    async def run(
        self, tasks: Sequence[ReviewTask], info: PullRequestInfo | None = None
    ) -> tuple[list[ChunkReview], float]:
        """Lance un reviewer par tâche, au plus `concurrency` à la fois.

        Renvoie les résultats (dans l'ordre des tâches) et la durée murale.
        """
        sem = asyncio.Semaphore(self.config.concurrency)
        t0 = time.perf_counter()

        async def one(task: ReviewTask) -> ChunkReview:
            async with sem:
                started = time.perf_counter() - t0
                log.info("▶ %s (début à %.2fs)", task.chunk.key, started)
                result = await self.reviewer.review(
                    task.chunk,
                    pr=info,
                    related=task.related,
                    file_status=task.file_status,
                    notes=task.notes,
                )
                result.started_s = round(started, 3)
                result.ended_s = round(time.perf_counter() - t0, 3)
                log.info(
                    "■ %s : %d constat(s) en %.2fs%s",
                    task.chunk.key,
                    len(result.findings),
                    result.duration_s,
                    f" — ERREUR {result.error}" if result.error else "",
                )
                return result

        outcomes = await asyncio.gather(*(one(t) for t in tasks), return_exceptions=True)
        wall = time.perf_counter() - t0

        results: list[ChunkReview] = []
        for task, outcome in zip(tasks, outcomes, strict=True):
            if isinstance(outcome, ChunkReview):
                results.append(outcome)
            elif isinstance(outcome, asyncio.CancelledError):
                raise outcome
            else:
                # Ne devrait pas arriver (le reviewer consigne ses erreurs), mais un
                # bogue inattendu sur un morceau ne doit pas faire échouer la revue.
                log.exception("Erreur inattendue sur %s", task.chunk.key, exc_info=outcome)
                results.append(
                    ChunkReview(
                        chunk_key=task.chunk.key,
                        file=task.chunk.file,
                        error=f"erreur inattendue : {type(outcome).__name__} : {outcome}",
                    )
                )
        return results, wall

    async def review(self, pr: FetchedPullRequest, *, fetch_s: float = 0.0) -> ReviewReport:
        """Plan + exécution parallèle. Le juge (étape 4) s'applique ensuite."""
        t_plan = time.perf_counter()
        tasks = await self.plan(pr)
        plan_s = time.perf_counter() - t_plan

        results, wall = await self.run(tasks, pr.info)
        findings = [f for r in results for f in r.findings]
        errors = [f"{r.chunk_key} : {r.error}" for r in results if r.error]
        errors += [f"{r.chunk_key} : {w}" for r in results for w in r.warnings]

        return ReviewReport(
            pr_url=pr.info.ref.url,
            findings=findings,
            skipped_files=pr.skipped,
            errors=errors,
            stats=ReviewStats(
                files_total=len(pr.files) + len(pr.skipped),
                files_skipped=len(pr.skipped),
                chunks_total=len(tasks),
                chunks_reviewed=sum(1 for r in results if r.error is None),
                chunks_failed=sum(1 for r in results if r.error is not None),
                findings_raw=len(findings),
                findings_final=len(findings),
                input_tokens=sum(r.input_tokens for r in results),
                output_tokens=sum(r.output_tokens for r in results),
            ),
            timings=Timings(
                fetch_s=round(fetch_s, 3),
                plan_s=round(plan_s, 3),
                review_s=round(wall, 3),
                review_sum_s=round(sum(r.duration_s for r in results), 3),
                concurrency=self.config.concurrency,
                per_chunk_s={r.chunk_key: r.duration_s for r in results},
            ),
            model=self.reviewer.model,
            prompt_version=self.reviewer.prompt_version,
            chunk_reviews=results,
        )


# --------------------------------------------------------------------------- chaîne complète


async def apply_judge(
    report: ReviewReport,
    judge: Judge,
    pr: FetchedPullRequest | None = None,
) -> ReviewReport:
    """Passe les constats bruts au juge et met à jour le rapport."""
    result = await judge.judge(report.findings, pr.chunks if pr else (), pr.info if pr else None)
    report.findings = result.findings
    report.dropped = result.dropped
    report.errors += result.warnings
    report.stats.findings_final = len(result.findings)
    report.stats.findings_dropped = len(result.dropped)
    report.stats.input_tokens += result.input_tokens
    report.stats.output_tokens += result.output_tokens
    report.timings.judge_s = result.duration_s
    if result.prompt_version and report.prompt_version:
        report.prompt_version = f"reviewer:{report.prompt_version} juge:{result.prompt_version}"
    return report


async def review_prepared(
    pr: FetchedPullRequest,
    llm: LLMClient | None,
    *,
    reviewer: ChunkReviewer | None = None,
    github: GitHubClient | None = None,
    concurrency: int = 3,
    min_confidence: float = 0.6,
    judge_llm: bool = True,
    max_context_chars: int = MAX_FULL_FILE_CHARS,
    fetch_s: float = 0.0,
) -> ReviewReport:
    """Orchestrateur → relecteurs → juge sur une PR déjà récupérée (GitHub ou diff local).

    Sans `github`, aucun contexte n'est joint (diff seul).
    """
    t0 = time.perf_counter()
    chunk_reviewer = reviewer or Reviewer(_require(llm))
    if getattr(chunk_reviewer, "wants_full_files", False):
        max_context_chars = max(max_context_chars, FULL_FILE_LIMIT)
    orchestrator = Orchestrator(
        chunk_reviewer,
        github=github,
        config=OrchestratorConfig(
            concurrency=concurrency,
            attach_full_file=max_context_chars > 0,
            attach_tests=max_context_chars > 0,
            max_full_file_chars=max(max_context_chars, 1),
        ),
    )
    report = await orchestrator.review(pr, fetch_s=fetch_s)
    judge = Judge(
        llm,
        JudgeConfig(
            min_confidence=min_confidence,
            use_llm=judge_llm and llm is not None,
            concurrency=concurrency,
        ),
    )
    report = await apply_judge(report, judge, pr)
    report.timings.total_s = round(fetch_s + time.perf_counter() - t0, 3)
    return report


async def run_review(
    pr_url: str,
    llm: LLMClient | None,
    *,
    reviewer: ChunkReviewer | None = None,
    github: GitHubClient | None = None,
    concurrency: int = 3,
    min_confidence: float = 0.6,
    judge_llm: bool = True,
    ignore_globs: Sequence[str] = DEFAULT_IGNORE_GLOBS,
    max_chunk_tokens: int = 3000,
    max_context_chars: int = MAX_FULL_FILE_CHARS,
) -> tuple[ReviewReport, FetchedPullRequest]:
    """Chaîne complète : récupération GitHub → orchestrateur → relecteurs → juge.

    Renvoie aussi la PR récupérée (patchs, SHA de tête) pour la publication.
    """
    t0 = time.perf_counter()
    owns_github = github is None
    gh = github or GitHubClient()
    try:
        pr = await fetch_pull_request(
            gh, pr_url, ignore_globs=ignore_globs, max_chunk_tokens=max_chunk_tokens
        )
        report = await review_prepared(
            pr,
            llm,
            reviewer=reviewer,
            github=gh,
            concurrency=concurrency,
            min_confidence=min_confidence,
            judge_llm=judge_llm,
            max_context_chars=max_context_chars,
            fetch_s=time.perf_counter() - t0,
        )
    finally:
        if owns_github:
            await gh.aclose()
    return report, pr


def _require(llm: LLMClient | None) -> LLMClient:
    if llm is None:
        raise ValueError("Il faut un LLM ou un relecteur (`reviewer=`).")
    return llm


def make_backend(
    provider: str | None = None,
    model: str | None = None,
    *,
    effort: str = "medium",
    cache: DiskCache | None = None,
    fake_latency: float = 0.5,
) -> tuple[LLMClient | None, ChunkReviewer]:
    """Choisit le moteur de revue.

    - `rules` (défaut) : relecteur à règles, sans LLM ; le juge reste déterministe.
    - `fake` : faux LLM simulé (démonstration, mesures de parallélisme).
    - autres : vrai LLM via `make_llm` (gemini, groq, ollama, anthropic…).
    """
    name = (provider or os.environ.get("LLM_PROVIDER") or DEFAULT_PROVIDER).lower()
    if name == "rules":
        return None, RuleReviewer()
    llm: LLMClient
    if name == "fake":
        llm = SimulatedLLM(latency=fake_latency)
    else:
        llm = make_llm(model, provider=name, effort=effort, cache=cache)
    return llm, Reviewer(llm)


async def review_pull_request(pr_url: str, llm: LLMClient | None, **kwargs: Any) -> ReviewReport:
    """Comme `run_review`, mais ne renvoie que le rapport."""
    report, _ = await run_review(pr_url, llm, **kwargs)
    return report
