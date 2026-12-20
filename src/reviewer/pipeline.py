"""Chaîne complète : fichiers modifiés → orchestrateur → reviewers parallèles → juge → rapport."""

from __future__ import annotations

import time

from . import PROMPT_VERSION
from .fetch import RepoSource
from .judge import JudgeMode, judge
from .llm import LLMClient
from .models import ReviewReport, Stats, Timings
from .orchestrator import plan_review, run_reviewers
from .tools import Toolbox


async def review(
    source: RepoSource,
    llm: LLMClient,
    *,
    concurrency: int = 3,
    min_confidence: float = 0.6,
    use_judge_llm: bool = True,
    judge_llm: LLMClient | None = None,
    max_chunk_tokens: int = 6000,
    timeout: float = 180.0,
    judge_context: bool = False,
    judge_mode: JudgeMode = "filtre",
    tools: Toolbox | None = None,
) -> ReviewReport:
    t0 = time.perf_counter()
    plan = await plan_review(source, max_chunk_tokens=max_chunk_tokens)
    t_fetch = time.perf_counter() - t0

    run = await run_reviewers(
        plan.tasks, plan.pr, llm, source, concurrency=concurrency, timeout=timeout, tools=tools
    )
    t_review = time.perf_counter() - t0 - t_fetch

    patches: dict[str, str] = {}
    for task in plan.tasks:
        patches[task.chunk.file] = "\n".join(
            filter(None, [patches.get(task.chunk.file), task.chunk.patch])
        )
    judge_client = (judge_llm or llm) if use_judge_llm else None
    files: dict[str, str] = {}
    if judge_client is not None and judge_context:
        for path in sorted({f.file for f in run.findings}):
            content = await source.read_file(path)
            if content is not None:
                files[path] = content
    j = await judge(
        run.findings,
        patches,
        judge_client,
        min_confidence=min_confidence,
        timeout=max(timeout, 240.0),
        files=files or None,
        mode=judge_mode,
    )
    total = time.perf_counter() - t0

    return ReviewReport(
        pr_url=plan.pr.url,
        title=plan.pr.title,
        model=llm.model,
        judge_model=judge_client.model if judge_client else "",
        prompt_version=PROMPT_VERSION,
        min_confidence=min_confidence,
        findings=j.findings,
        dropped=j.dropped,
        skipped_files=plan.skipped,
        warnings=[*plan.warnings, *run.warnings, *j.warnings],
        stats=Stats(
            files_changed=plan.files_changed,
            files_skipped=len(plan.skipped),
            tasks=len(plan.tasks),
            tasks_failed=run.failed,
            raw_findings=len(run.findings),
            final_findings=len(j.findings),
            dropped=len(j.dropped),
            llm_calls=run.llm_calls + j.llm_calls,
            input_tokens=run.input_tokens + j.input_tokens,
            output_tokens=run.output_tokens + j.output_tokens,
        ),
        timings=Timings(
            fetch_s=round(t_fetch, 3),
            review_s=round(t_review, 3),
            judge_s=round(total - t_fetch - t_review, 3),
            total_s=round(total, 3),
            concurrency=concurrency,
            sum_task_s=round(sum(t.end_s - t.start_s for t in run.timings), 3),
            tasks=run.timings,
        ),
    )
