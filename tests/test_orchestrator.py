"""Hito 3 : planification, parallélisme borné, isolation des erreurs, mesures de temps."""

from __future__ import annotations

import json
import time
from collections.abc import Sequence
from pathlib import Path

import pytest

from reviewer.fetch import LocalSource
from reviewer.llm import LLMError, LLMMessage, LLMResult, MockLLM
from reviewer.models import Chunk, PRInfo, ReviewTask
from reviewer.orchestrator import find_test_file, is_test_path, plan_review, run_reviewers

PR = PRInfo(owner="o", repo="r", number=1)


def make_tasks(n: int) -> list[ReviewTask]:
    return [
        ReviewTask(
            chunk=Chunk(
                file=f"f{i}.py", index=0, total=1, patch="@@ -1 +1 @@\n-a\n+b", line_ranges=[(1, 1)]
            )
        )
        for i in range(n)
    ]


@pytest.fixture
def source(tmp_path: Path) -> LocalSource:
    (tmp_path / "x.diff").write_text("", encoding="utf-8")
    return LocalSource(tmp_path / "x.diff", tmp_path)


def test_test_file_detection() -> None:
    repo = [
        "dask/utils.py",
        "dask/tests/test_utils.py",
        "other/tests/test_utils.py",
        "src/engine.js",
        "test/engine.test.js",
    ]
    assert find_test_file("dask/utils.py", repo) == "dask/tests/test_utils.py"
    assert find_test_file("src/engine.js", repo) == "test/engine.test.js"
    assert find_test_file("dask/tests/test_utils.py", repo) is None
    assert is_test_path("dask/tests/test_utils.py") and not is_test_path("dask/utils.py")


async def test_plan_attaches_context_and_skips(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "pkg" / "tests").mkdir(parents=True)
    (repo / "pkg" / "mod.py").write_text("def f():\n    return 2\n", encoding="utf-8")
    (repo / "pkg" / "tests" / "test_mod.py").write_text("def test_f(): ...\n", encoding="utf-8")
    diff = (
        "diff --git a/pkg/mod.py b/pkg/mod.py\n--- a/pkg/mod.py\n+++ b/pkg/mod.py\n"
        "@@ -1,2 +1,2 @@\n def f():\n-    return 1\n+    return 2\n"
        "diff --git a/uv.lock b/uv.lock\n--- a/uv.lock\n+++ b/uv.lock\n@@ -1 +1 @@\n-a\n+b\n"
    )
    (tmp_path / "c.diff").write_text(diff, encoding="utf-8")
    plan = await plan_review(LocalSource(tmp_path / "c.diff", repo))
    assert [t.chunk.file for t in plan.tasks] == ["pkg/mod.py"]
    task = plan.tasks[0]
    assert task.full_file and "return 2" in task.full_file
    assert task.test_file == "pkg/tests/test_mod.py"
    assert any("PAS modifié" in n for n in task.notes)
    assert [s.filename for s in plan.skipped] == ["uv.lock"]


async def test_semaphore_bounds_concurrency_and_parallel_is_faster(source: LocalSource) -> None:
    llm = MockLLM(lambda _s, _m: '{"findings": []}', latency=0.05)
    tasks = make_tasks(12)
    seq = await run_reviewers(tasks, PR, llm, source, concurrency=1)
    par = await run_reviewers(tasks, PR, llm, source, concurrency=3)
    assert seq.peak_concurrency == 1 and par.peak_concurrency == 3
    assert par.wall_s < seq.wall_s / 2
    assert len(par.timings) == 12 and all(t.ok for t in par.timings)


class PartlyBroken:
    model = "broken"

    async def complete(
        self, system: str, messages: Sequence[LLMMessage], max_tokens: int = 16000
    ) -> LLMResult:
        if "f1.py" in messages[0]["content"]:
            raise LLMError("clé invalide")
        if "f2.py" in messages[0]["content"]:
            raise RuntimeError("bug inattendu")
        finding = {
            "file": "x",
            "line_start": 1,
            "severity": "low",
            "category": "style",
            "title": "t",
            "justification": "j",
            "confidence": 0.7,
        }
        return LLMResult(text=json.dumps({"findings": [finding]}), model=self.model)


async def test_one_failing_file_never_crashes_the_run(source: LocalSource) -> None:
    run = await run_reviewers(make_tasks(4), PR, PartlyBroken(), source, concurrency=3)
    assert run.failed == 2 and len(run.findings) == 2
    assert {f.file for f in run.findings} == {"f0.py", "f3.py"}
    assert sum(not t.ok for t in run.timings) == 2
    assert any("f1.py" in w for w in run.warnings)


async def test_timings_are_relative_and_ordered(source: LocalSource) -> None:
    llm = MockLLM(lambda _s, _m: '{"findings": []}', latency=0.02)
    t = time.perf_counter()
    run = await run_reviewers(make_tasks(3), PR, llm, source, concurrency=3)
    assert run.wall_s <= time.perf_counter() - t
    assert all(0 <= x.start_s <= x.end_s <= run.wall_s + 1e-3 for x in run.timings)


async def test_invalid_concurrency(source: LocalSource) -> None:
    with pytest.raises(ValueError):
        await run_reviewers([], PR, MockLLM(lambda _s, _m: ""), source, concurrency=0)
