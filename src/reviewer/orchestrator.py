"""The orchestrator: plan the review, then run the reviewers in parallel.

Two responsibilities, deliberately separated:

* **Planning** (the agentic part). An LLM sees the PR title, description and the
  chunk list, and decides which chunks deserve a reviewer and what context each
  one needs. If that call fails, returns unusable JSON, or omits chunks, a
  deterministic planner takes over -- so a flaky model degrades the plan's
  quality, never the run's completeness.

* **Dispatch** (the parallel part). One reviewer task per chunk, run under
  `asyncio.gather` bounded by an `asyncio.Semaphore`.

Why the semaphore and not a bare `gather`: a 200-chunk pull request would open
200 concurrent requests, the provider answers 429, and the retry storm makes the
run slower than sequential. The semaphore *is* the backpressure.

Why `return_exceptions=True`: one reviewer raising must not cancel the others.
Every failure is recorded against its chunk and surfaced in the stats.

Nothing CPU-bound runs on the event loop -- diff parsing happened in `fetch`,
and the only in-loop work is awaiting HTTP. `peak_overlap` in the timings is the
evidence: a sequential run reports 1 whatever its wall clock says.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from .fetch import DEFAULT_TOKEN_BUDGET, GitHubFetcher, TokenCounter, build_chunks
from .llm import LLMClient, LLMError
from .models import Chunk, Finding, PullRequest, Timings
from .reviewer import Reviewer, extract_json, load_prompt

logger = logging.getLogger(__name__)

AttachKind = Literal["full_file", "test_file"]
MAX_CONTEXT_CHARS = 20_000


class ChunkPlan(BaseModel):
    """The planner's decision for one chunk."""

    model_config = ConfigDict(extra="ignore")

    chunk_id: str
    review: bool = True
    attach: list[str] = []
    reason: str = ""

    def attachments(self) -> list[AttachKind]:
        """Keep only the attachment kinds we actually implement."""
        allowed = {"full_file", "test_file"}
        return [a for a in self.attach if a in allowed]  # type: ignore[misc]


@dataclass(slots=True)
class OrchestratorConfig:
    concurrency: int = 3
    token_budget: int = DEFAULT_TOKEN_BUDGET
    per_task_timeout: float = 180.0
    plan_with_llm: bool = True
    attach_context: bool = True
    sequential: bool = False  # the baseline the speedup table is measured against
    max_chunks: int = 120


@dataclass(slots=True)
class TaskWindow:
    """When one reviewer task ran. Used to prove overlap, not just total time."""

    chunk_id: str
    start: float
    end: float
    ok: bool

    @property
    def duration(self) -> float:
        return self.end - self.start


def peak_overlap(windows: Sequence[TaskWindow]) -> int:
    """Greatest number of tasks in flight at any instant (sweep line).

    Ends are applied before starts at an equal timestamp: two back-to-back tasks
    are sequential, not concurrent. Sorting the other way would report 2 for a
    strictly sequential run -- i.e. the metric meant to detect fake parallelism
    would itself be faked.
    """
    events: list[tuple[float, int]] = []
    for window in windows:
        events.append((window.start, 1))
        events.append((window.end, -1))
    events.sort(key=lambda event: (event[0], event[1]))
    current = peak = 0
    for _, delta in events:
        current += delta
        peak = max(peak, current)
    return peak


@dataclass(slots=True)
class OrchestrationResult:
    """Everything the review phase produced, before the judge sees it."""

    findings: list[Finding] = field(default_factory=list)
    tasks: list = field(default_factory=list)       # list[ReviewTask]
    plan: list[ChunkPlan] = field(default_factory=list)
    chunks: list[Chunk] = field(default_factory=list)
    reviewed_chunks: int = 0
    skipped_by_plan: int = 0
    windows: list[TaskWindow] = field(default_factory=list)
    planner_used_llm: bool = False
    planner_error: str | None = None
    timings: Timings = field(default_factory=Timings)

    @property
    def failures(self) -> list:
        return [t for t in self.tasks if not t.ok]


class Orchestrator:
    """Plans a review and dispatches bounded-parallel reviewers."""

    def __init__(
        self,
        client: LLMClient,
        *,
        config: OrchestratorConfig | None = None,
        fetcher: GitHubFetcher | None = None,
        prompts_dir: Path | None = None,
        reviewer: Reviewer | None = None,
    ) -> None:
        self.client = client
        self.config = config or OrchestratorConfig()
        self.fetcher = fetcher
        self.prompts_dir = prompts_dir
        self.reviewer = reviewer or Reviewer(client, prompts_dir=prompts_dir)
        self._counter = TokenCounter()

    # ------------------------------------------------------------------ #
    # Planning
    # ------------------------------------------------------------------ #

    def _deterministic_plan(self, chunks: Sequence[Chunk],
                            pr: PullRequest) -> list[ChunkPlan]:
        """The fallback planner, and the floor on plan quality.

        Reviews everything reviewable and attaches context by cheap heuristics:
        the full file when a hunk starts mid-file (so the diff cannot show the
        enclosing scope), and the test file when logic changed in a source file.
        """
        plans: list[ChunkPlan] = []
        for chunk in chunks:
            file = chunk.file
            attach: list[str] = []
            reasons: list[str] = []

            if self.config.attach_context:
                starts_mid_file = any(h.new_start > 1 for h in chunk.hunks)
                if file.status != "added" and starts_mid_file:
                    attach.append("full_file")
                    reasons.append("hunk starts mid-file")
                if (not file.is_test_file and file.language == "python"
                        and file.additions > 0):
                    attach.append("test_file")
                    reasons.append("logic change in a source file")

            plans.append(ChunkPlan(
                chunk_id=chunk.chunk_id, review=True, attach=attach,
                reason="; ".join(reasons) or "default: review everything",
            ))
        return plans

    def _planner_user_message(self, chunks: Sequence[Chunk], pr: PullRequest) -> str:
        lines = [
            f"Pull request: {pr.title or '(no title)'}",
            f"Changes test files: {'yes' if pr.touches_tests else 'no'}",
            "",
            "Description:",
            (pr.body[:2000] or "(none)"),
            "",
            f"Chunks to plan ({len(chunks)}):",
        ]
        for chunk in chunks:
            file = chunk.file
            lines.append(
                f"- {chunk.chunk_id} | {file.status} | {file.language} | "
                f"+{file.additions}/-{file.deletions} | ~{chunk.est_tokens} tokens"
                f"{' | test file' if file.is_test_file else ''}"
            )
        lines.append("")
        lines.append("Return the plan as JSON only.")
        return "\n".join(lines)

    async def plan(self, chunks: Sequence[Chunk],
                   pr: PullRequest) -> tuple[list[ChunkPlan], bool, str | None]:
        """Ask the model for a plan; fall back deterministically on any problem.

        Returns (plan, used_llm, error). The fallback is not a failure mode to be
        hidden: the CLI reports which planner ran.
        """
        fallback = self._deterministic_plan(chunks, pr)
        if not self.config.plan_with_llm or not chunks:
            return fallback, False, None

        try:
            system = load_prompt("orchestrator", directory=self.prompts_dir)
            response = await self.client.complete(
                [{"role": "user", "content": self._planner_user_message(chunks, pr)}],
                system=system, temperature=0.0, max_tokens=1500,
            )
        except LLMError as exc:
            logger.warning("planner call failed (%s); using the deterministic plan", exc)
            return fallback, False, str(exc)

        payload = extract_json(response.text)
        raw_plan = payload.get("plan") if isinstance(payload, dict) else payload
        if not isinstance(raw_plan, list):
            logger.warning("planner returned no usable plan; using the deterministic one")
            return fallback, False, "planner did not return a plan list"

        by_id = {p.chunk_id: p for p in fallback}
        parsed: dict[str, ChunkPlan] = {}
        for item in raw_plan:
            if not isinstance(item, dict):
                continue
            try:
                plan_item = ChunkPlan.model_validate(item)
            except ValidationError:
                continue
            if plan_item.chunk_id in by_id:
                parsed[plan_item.chunk_id] = plan_item
            else:
                logger.debug("planner invented chunk_id %r; ignored", plan_item.chunk_id)

        if not parsed:
            return fallback, False, "planner produced no entry matching a real chunk"

        # A chunk the planner forgot falls back to its deterministic entry rather
        # than being silently dropped: an omission must never skip a review.
        merged = [parsed.get(p.chunk_id, by_id[p.chunk_id]) for p in fallback]
        missing = len(fallback) - len(parsed)
        if missing:
            logger.info("planner omitted %d chunk(s); defaulted them to review", missing)
        return merged, True, None

    # ------------------------------------------------------------------ #
    # Context attachment
    # ------------------------------------------------------------------ #

    async def _build_context(self, chunk: Chunk, plan: ChunkPlan,
                             pr: PullRequest) -> str:
        """Fetch whatever the plan asked for. Missing context is never fatal."""
        if self.fetcher is None or not plan.attachments():
            return ""
        parts: list[str] = []

        for kind in plan.attachments():
            if kind == "full_file":
                content = await self.fetcher.read_file(
                    pr.ref, chunk.file.filename, pr.head_sha or "HEAD")
                if content:
                    parts.append(
                        f"--- Full content of {chunk.file.filename} at the PR head ---\n"
                        f"{content[:MAX_CONTEXT_CHARS]}"
                    )
            elif kind == "test_file":
                for candidate in _test_file_candidates(chunk.file.filename):
                    content = await self.fetcher.read_file(
                        pr.ref, candidate, pr.head_sha or "HEAD")
                    if content:
                        parts.append(
                            f"--- Existing tests in {candidate} ---\n"
                            f"{content[:MAX_CONTEXT_CHARS]}"
                        )
                        break
        return "\n\n".join(parts)

    # ------------------------------------------------------------------ #
    # Dispatch
    # ------------------------------------------------------------------ #

    async def run(self, pr: PullRequest) -> OrchestrationResult:
        """Plan, then review every selected chunk, then return raw findings."""
        config = self.config
        result = OrchestrationResult()
        total_started = time.perf_counter()

        chunks = build_chunks(pr, token_budget=config.token_budget,
                              counter=self._counter)[: config.max_chunks]
        result.chunks = list(chunks)
        if not chunks:
            result.timings = Timings(total_s=time.perf_counter() - total_started,
                                     concurrency=config.concurrency)
            return result

        plan_started = time.perf_counter()
        plan, used_llm, planner_error = await self.plan(chunks, pr)
        orchestrate_s = time.perf_counter() - plan_started
        result.plan = plan
        result.planner_used_llm = used_llm
        result.planner_error = planner_error

        by_id = {c.chunk_id: c for c in chunks}
        selected: list[tuple[Chunk, ChunkPlan]] = []
        for item in plan:
            chunk = by_id.get(item.chunk_id)
            if chunk is None:
                continue
            if item.review:
                selected.append((chunk, item))
            else:
                result.skipped_by_plan += 1
                logger.info("plan skips %s (%s)", item.chunk_id, item.reason)

        logger.info(
            "reviewing %d/%d chunks with concurrency %d (%s planner)",
            len(selected), len(chunks),
            1 if config.sequential else config.concurrency,
            "llm" if used_llm else "deterministic",
        )

        review_started = time.perf_counter()
        if config.sequential:
            tasks = await self._run_sequential(selected, pr, result)
        else:
            tasks = await self._run_parallel(selected, pr, result)
        review_s = time.perf_counter() - review_started

        result.tasks = tasks
        result.reviewed_chunks = len(tasks)
        for task in tasks:
            result.findings.extend(task.findings)

        result.timings = Timings(
            orchestrate_s=orchestrate_s,
            review_s=review_s,
            total_s=time.perf_counter() - total_started,
            concurrency=1 if config.sequential else config.concurrency,
            peak_overlap=peak_overlap(result.windows),
            sum_reviewer_s=sum(w.duration for w in result.windows),
        )
        logger.info(
            "review phase: wall %.2fs, summed reviewer time %.2fs, peak overlap %d",
            result.timings.review_s, result.timings.sum_reviewer_s,
            result.timings.peak_overlap,
        )
        return result

    async def _run_parallel(self, selected: Sequence[tuple[Chunk, ChunkPlan]],
                            pr: PullRequest, result: OrchestrationResult) -> list:
        semaphore = asyncio.Semaphore(max(1, self.config.concurrency))

        async def guarded(chunk: Chunk, plan: ChunkPlan):
            async with semaphore:  # the backpressure point
                return await self._review_one(chunk, plan, pr, result)

        gathered = await asyncio.gather(
            *(guarded(chunk, plan) for chunk, plan in selected),
            return_exceptions=True,
        )
        return self._normalise(gathered, selected)

    async def _run_sequential(self, selected: Sequence[tuple[Chunk, ChunkPlan]],
                              pr: PullRequest, result: OrchestrationResult) -> list:
        out = []
        for chunk, plan in selected:
            try:
                out.append(await self._review_one(chunk, plan, pr, result))
            except Exception as exc:  # mirror the parallel path's containment
                out.append(_failed_task(chunk, f"{type(exc).__name__}: {exc}"))
        return out

    async def _review_one(self, chunk: Chunk, plan: ChunkPlan, pr: PullRequest,
                          result: OrchestrationResult):
        """One reviewer task, hard-timed, with its time window recorded."""
        start = time.perf_counter()
        try:
            context = await self._build_context(chunk, plan, pr)
            task = await asyncio.wait_for(
                self.reviewer.review(chunk, pr_touches_tests=pr.touches_tests,
                                     extra_context=context),
                timeout=self.config.per_task_timeout,
            )
        except TimeoutError:
            task = _failed_task(
                chunk, f"timed out after {self.config.per_task_timeout:.0f}s")
        end = time.perf_counter()
        task.latency_s = end - start
        result.windows.append(TaskWindow(chunk.chunk_id, start, end, task.ok))
        return task

    @staticmethod
    def _normalise(gathered: Sequence[object],
                   selected: Sequence[tuple[Chunk, ChunkPlan]]) -> list:
        """Turn gather's mixed results and exceptions into ReviewTasks."""
        out = []
        for item, (chunk, _plan) in zip(gathered, selected, strict=True):
            if isinstance(item, BaseException):
                out.append(_failed_task(chunk, f"{type(item).__name__}: {item}"))
            else:
                out.append(item)
        return out


def _failed_task(chunk: Chunk, error: str):
    from .reviewer import ReviewTask
    return ReviewTask(chunk_id=chunk.chunk_id, file=chunk.file.filename, error=error)


def _test_file_candidates(filename: str) -> list[str]:
    """Conventional locations of the test file for a source path.

    Guessing is acceptable here because a miss costs one cache-able 404 and the
    reviewer simply gets no test context.
    """
    path = Path(filename)
    stem, suffix = path.stem, path.suffix
    parent = path.parent
    names = [f"test_{stem}{suffix}", f"{stem}_test{suffix}"]
    candidates: list[str] = []
    for name in names:
        candidates.append(str(parent / name))
        candidates.append(str(Path("tests") / name))
        candidates.append(str(parent / "tests" / name))
        # src/pkg/mod.py -> tests/pkg/test_mod.py
        parts = parent.parts
        if parts and parts[0] in {"src", "lib"}:
            candidates.append(str(Path("tests", *parts[1:], name)))
    seen: set[str] = set()
    return [c for c in candidates if not (c in seen or seen.add(c))]
