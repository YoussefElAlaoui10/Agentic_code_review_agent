"""Orchestrateur : planifie les tâches de revue puis lance les reviewers en parallèle.

Planification (déterministe, donc reproductible et gratuite) :

- filtre les fichiers à ignorer (verrous, générés, binaires, supprimés) ;
- découpe chaque patch en morceaux sous le budget de tokens ;
- joint le fichier complet à la révision de la PR s'il est de taille raisonnable
  (inutile pour un fichier ajouté : le patch le contient déjà) ;
- cherche le fichier de test lié et signale s'il est modifié par la PR.

Exécution : ``asyncio.gather`` borné par un ``asyncio.Semaphore`` ; l'échec d'une tâche est
consigné et n'interrompt jamais la revue.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import PurePosixPath

from .diff import split_into_chunks
from .fetch import DEFAULT_SKIP_GLOBS, RepoSource, filter_files
from .llm import LLMClient, Sleep
from .models import ChangedFile, Finding, PRInfo, ReviewTask, SkippedFile, TaskTiming
from .reviewer import review_task
from .tools import Toolbox

log = logging.getLogger(__name__)

MAX_FULL_FILE_CHARS = 60_000

TEST_DIR_NAMES = {"test", "tests", "testing", "__tests__", "spec", "specs"}


def is_test_path(path: str) -> bool:
    p = PurePosixPath(path)
    name = p.name.lower()
    return (
        bool(TEST_DIR_NAMES & {part.lower() for part in p.parts[:-1]})
        or name.startswith("test_")
        or p.stem.lower().endswith(("_test", ".test", ".spec", "_spec"))
    )


def test_candidates(path: str) -> list[str]:
    """Noms de fichiers de test plausibles pour ``path`` (Python, JS/TS, Rust, C...)."""
    p = PurePosixPath(path)
    stem, suffix = p.stem, p.suffix
    return [
        f"test_{stem}{suffix}",
        f"{stem}_test{suffix}",
        f"{stem}.test{suffix}",
        f"{stem}.spec{suffix}",
        f"test_{stem}.py",
        f"{stem}_spec{suffix}",
        f"test{suffix}",
    ]


def find_test_file(path: str, repo_paths: Sequence[str]) -> str | None:
    """Fichier de test le plus proche (même nom de base), en préférant le même paquet."""
    if is_test_path(path):
        return None
    names = test_candidates(path)[:-1]
    matches = [r for r in repo_paths if PurePosixPath(r).name in names]
    if not matches:
        return None
    parent = PurePosixPath(path).parent.parts

    def closeness(candidate: str) -> int:
        parts = PurePosixPath(candidate).parent.parts
        common = 0
        for a, b in zip(parts, parent, strict=False):
            if a != b:
                break
            common += 1
        return -common

    return sorted(matches, key=lambda m: (closeness(m), len(m)))[0]


@dataclass
class Plan:
    pr: PRInfo
    tasks: list[ReviewTask]
    files_changed: int
    skipped: list[SkippedFile] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


async def plan_review(
    source: RepoSource,
    *,
    max_chunk_tokens: int = 6000,
    skip_globs: Sequence[str] = DEFAULT_SKIP_GLOBS,
    max_files: int = 60,
) -> Plan:
    pr = await source.get_pr()
    files = await source.list_files()
    kept, skipped = filter_files(files, skip_globs)
    warnings: list[str] = []
    # Code de production avant les tests, puis les plus gros changements d'abord.
    kept.sort(key=lambda f: (is_test_path(f.filename), -(f.additions + f.deletions)))
    if len(kept) > max_files:
        for f in kept[max_files:]:
            skipped.append(
                SkippedFile(
                    filename=f.filename, reason=f"au-delà de la limite de {max_files} fichiers"
                )
            )
        warnings.append(f"PR volumineuse : seuls {max_files} fichiers sur {len(kept)} sont revus")
        kept = kept[:max_files]
    changed = {f.filename for f in files}
    repo_paths = await source.list_paths()
    tasks: list[ReviewTask] = []
    for f in kept:
        tasks.extend(await _tasks_for_file(f, source, changed, repo_paths, max_chunk_tokens))
    return Plan(pr=pr, tasks=tasks, files_changed=len(files), skipped=skipped, warnings=warnings)


async def _tasks_for_file(
    f: ChangedFile,
    source: RepoSource,
    changed: set[str],
    repo_paths: Sequence[str],
    max_chunk_tokens: int,
) -> list[ReviewTask]:
    notes: list[str] = []
    full: str | None = None
    if f.status != "added":
        content = await source.read_file(f.filename)
        if content is None:
            notes.append("Contenu complet du fichier indisponible.")
        elif len(content) > MAX_FULL_FILE_CHARS:
            notes.append(
                f"Fichier complet trop volumineux ({len(content)} caractères), non joint "
                "en entier : utilise read_file si nécessaire."
            )
        else:
            full = content
    test_file = find_test_file(f.filename, [*repo_paths, *changed])
    test_content: str | None = None
    if test_file:
        test_content = await source.read_file(test_file)
        if test_file in changed:
            notes.append(f"Le fichier de test lié {test_file} est modifié dans cette PR.")
        else:
            notes.append(f"Le fichier de test lié {test_file} n'est PAS modifié dans cette PR.")
    elif is_test_path(f.filename):
        notes.append("Ce fichier est lui-même un fichier de test.")
    chunks = split_into_chunks(f.filename, f.patch or "", max_chunk_tokens)
    return [
        ReviewTask(
            chunk=c,
            file_status=f.status,
            full_file=full,
            test_file=test_file,
            test_file_content=test_content,
            notes=notes,
        )
        for c in chunks
    ]


@dataclass
class ReviewRun:
    findings: list[Finding] = field(default_factory=list)
    timings: list[TaskTiming] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    failed: int = 0
    llm_calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    wall_s: float = 0.0
    peak_concurrency: int = 0


async def run_reviewers(
    tasks: Sequence[ReviewTask],
    pr: PRInfo,
    llm: LLMClient,
    source: RepoSource,
    *,
    concurrency: int = 3,
    timeout: float = 180.0,
    max_retries: int = 3,
    sleep: Sleep | None = None,
    tools: Toolbox | None = None,
) -> ReviewRun:
    """Lance un reviewer par tâche, au plus ``concurrency`` à la fois."""
    if concurrency < 1:
        raise ValueError("concurrency doit être >= 1")
    sem = asyncio.Semaphore(concurrency)
    run = ReviewRun()
    active = 0
    t0 = time.perf_counter()

    async def one(task: ReviewTask) -> None:
        nonlocal active
        label = f"{task.chunk.file}#{task.chunk.index + 1}"
        async with sem:
            active += 1
            run.peak_concurrency = max(run.peak_concurrency, active)
            start = time.perf_counter() - t0
            try:
                outcome = await review_task(
                    task,
                    pr,
                    llm,
                    source,
                    timeout=timeout,
                    max_retries=max_retries,
                    sleep=sleep,
                    tools=tools,
                )
            except Exception as exc:  # une tâche en échec ne doit pas tout arrêter
                end = time.perf_counter() - t0
                run.failed += 1
                run.warnings.append(f"{label} : revue en échec ({type(exc).__name__}: {exc})")
                run.timings.append(
                    TaskTiming(task=label, start_s=start, end_s=end, ok=False, error=str(exc)[:200])
                )
                log.warning("%s : échec après %.2fs : %s", label, end - start, exc)
                return
            finally:
                active -= 1
            end = time.perf_counter() - t0
            run.findings.extend(outcome.findings)
            run.warnings.extend(outcome.warnings)
            run.llm_calls += outcome.llm_calls
            run.input_tokens += outcome.input_tokens
            run.output_tokens += outcome.output_tokens
            run.timings.append(TaskTiming(task=label, start_s=start, end_s=end, ok=True))
            log.info("%s : %d constat(s) en %.2fs", label, len(outcome.findings), end - start)

    results = await asyncio.gather(*(one(t) for t in tasks), return_exceptions=True)
    for r in results:  # filet de sécurité : one() intercepte déjà tout
        if isinstance(r, BaseException):
            run.failed += 1
            run.warnings.append(f"tâche interrompue : {r!r}")
    run.wall_s = time.perf_counter() - t0
    run.timings.sort(key=lambda t: t.start_s)
    return run
