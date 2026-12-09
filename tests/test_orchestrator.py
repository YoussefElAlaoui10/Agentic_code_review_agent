"""Orchestrator tests: planning, fallback, bounded parallelism, containment."""

from __future__ import annotations

import asyncio
import json

from reviewer.llm import FakeLLMClient
from reviewer.models import ChangedFile, Hunk, PRRef, PullRequest, Timings
from reviewer.orchestrator import (
    ChunkPlan,
    Orchestrator,
    OrchestratorConfig,
    TaskWindow,
    _test_file_candidates,
    peak_overlap,
)
from reviewer.reviewer import Reviewer

EMPTY = '{"findings": []}'


def make_pr(n_files: int = 6, *, with_tests: bool = False,
            title: str = "Add things") -> PullRequest:
    files = []
    for i in range(n_files):
        hunk = Hunk(old_start=10, old_count=1, new_start=10, new_count=4,
                    lines=(" ctx", f"+added {i} one", f"+added {i} two"))
        files.append(ChangedFile(filename=f"app/mod{i}.py", status="modified",
                                 additions=2, hunks=(hunk,)))
    if with_tests:
        hunk = Hunk(old_start=1, old_count=1, new_start=1, new_count=2,
                    lines=(" ctx", "+def test_x(): pass"))
        files.append(ChangedFile(filename="tests/test_mod0.py", status="modified",
                                 additions=1, hunks=(hunk,)))
    return PullRequest(ref=PRRef(owner="o", repo="r", number=1), title=title,
                       body="description", head_sha="head1", files=tuple(files))


def finding_for(line: int = 11) -> str:
    return json.dumps({"findings": [{
        "line_start": line, "line_end": line, "severity": "medium",
        "category": "bug", "title": "something", "justification": "j",
        "confidence": 0.7}]})


class TestPeakOverlap:
    def test_back_to_back_tasks_are_sequential(self) -> None:
        """The metric that detects fake parallelism must not fake it itself."""
        windows = [TaskWindow("a", 0.0, 1.0, True), TaskWindow("b", 1.0, 2.0, True)]
        assert peak_overlap(windows) == 1

    def test_nested_windows_are_counted(self) -> None:
        windows = [TaskWindow("a", 0.0, 3.0, True), TaskWindow("b", 0.5, 1.0, True),
                   TaskWindow("c", 0.6, 2.0, True)]
        assert peak_overlap(windows) == 3

    def test_no_windows(self) -> None:
        assert peak_overlap([]) == 0


class TestDeterministicPlanner:
    async def test_plans_every_chunk(self) -> None:
        pr = make_pr(4)
        orch = Orchestrator(FakeLLMClient(default=EMPTY),
                            config=OrchestratorConfig(plan_with_llm=False))
        from reviewer.fetch import build_chunks
        plan, used_llm, error = await orch.plan(build_chunks(pr), pr)
        assert len(plan) == 4
        assert all(p.review for p in plan)
        assert used_llm is False and error is None

    async def test_attaches_full_file_when_hunk_starts_mid_file(self) -> None:
        pr = make_pr(1)
        orch = Orchestrator(FakeLLMClient(), config=OrchestratorConfig(plan_with_llm=False))
        from reviewer.fetch import build_chunks
        plan, _, _ = await orch.plan(build_chunks(pr), pr)
        assert "full_file" in plan[0].attach

    async def test_new_file_does_not_need_its_full_content(self) -> None:
        """On an added file the diff already is the whole file."""
        hunk = Hunk(old_start=0, old_count=0, new_start=1, new_count=2,
                    lines=("+a", "+b"))
        pr = PullRequest(ref=PRRef(owner="o", repo="r", number=1),
                         files=(ChangedFile(filename="new.py", status="added",
                                            additions=2, hunks=(hunk,)),))
        orch = Orchestrator(FakeLLMClient(), config=OrchestratorConfig(plan_with_llm=False))
        from reviewer.fetch import build_chunks
        plan, _, _ = await orch.plan(build_chunks(pr), pr)
        assert "full_file" not in plan[0].attach

    async def test_context_attachment_can_be_disabled(self) -> None:
        pr = make_pr(2)
        orch = Orchestrator(FakeLLMClient(), config=OrchestratorConfig(
            plan_with_llm=False, attach_context=False))
        from reviewer.fetch import build_chunks
        plan, _, _ = await orch.plan(build_chunks(pr), pr)
        assert all(p.attach == [] for p in plan)


class TestLLMPlanner:
    @staticmethod
    def _plan_reply(chunk_ids: list[str], *, skip: set[str] | None = None) -> str:
        skip = skip or set()
        return json.dumps({"plan": [
            {"chunk_id": cid, "review": cid not in skip,
             "attach": [], "reason": "because"} for cid in chunk_ids]})

    async def test_llm_plan_is_used_when_valid(self) -> None:
        pr = make_pr(3)
        from reviewer.fetch import build_chunks
        chunks = build_chunks(pr)
        ids = [c.chunk_id for c in chunks]
        client = FakeLLMClient(responses={"Chunks to plan": self._plan_reply(ids)})
        orch = Orchestrator(client)
        plan, used_llm, error = await orch.plan(chunks, pr)
        assert used_llm is True and error is None
        assert all(p.reason == "because" for p in plan)

    async def test_llm_can_skip_a_chunk(self) -> None:
        pr = make_pr(3)
        from reviewer.fetch import build_chunks
        chunks = build_chunks(pr)
        ids = [c.chunk_id for c in chunks]
        client = FakeLLMClient(
            responses={"Chunks to plan": self._plan_reply(ids, skip={ids[0]})})
        orch = Orchestrator(client)
        plan, _, _ = await orch.plan(chunks, pr)
        assert sum(1 for p in plan if not p.review) == 1

    async def test_unparseable_plan_falls_back(self) -> None:
        pr = make_pr(2)
        from reviewer.fetch import build_chunks
        chunks = build_chunks(pr)
        client = FakeLLMClient(responses={"Chunks to plan": "I will review everything!"})
        orch = Orchestrator(client)
        plan, used_llm, error = await orch.plan(chunks, pr)
        assert used_llm is False
        assert error is not None
        assert len(plan) == len(chunks) and all(p.review for p in plan)

    async def test_planner_transport_failure_falls_back(self) -> None:
        pr = make_pr(2)
        from reviewer.fetch import build_chunks
        chunks = build_chunks(pr)
        client = FakeLLMClient(fail_times=99, max_retries=0)
        plan, used_llm, error = await Orchestrator(client).plan(chunks, pr)
        assert used_llm is False
        assert "simulated" in (error or "")
        assert len(plan) == len(chunks)

    async def test_omitted_chunk_defaults_to_being_reviewed(self) -> None:
        """A planner omission must never silently skip a review."""
        pr = make_pr(3)
        from reviewer.fetch import build_chunks
        chunks = build_chunks(pr)
        ids = [c.chunk_id for c in chunks]
        client = FakeLLMClient(responses={"Chunks to plan": self._plan_reply(ids[:1])})
        orch = Orchestrator(client)
        plan, used_llm, _ = await orch.plan(chunks, pr)
        assert used_llm is True
        assert len(plan) == 3
        assert all(p.review for p in plan)

    async def test_invented_chunk_id_is_ignored(self) -> None:
        pr = make_pr(2)
        from reviewer.fetch import build_chunks
        chunks = build_chunks(pr)
        client = FakeLLMClient(responses={"Chunks to plan": json.dumps({"plan": [
            {"chunk_id": "imaginary/file.py#1/1", "review": False, "attach": []}]})})
        plan, used_llm, error = await Orchestrator(client).plan(chunks, pr)
        assert used_llm is False
        assert error is not None
        assert all(p.review for p in plan)


class TestParallelDispatch:
    async def test_findings_are_collected_from_every_chunk(self) -> None:
        pr = make_pr(5)
        client = FakeLLMClient(default=finding_for(11))
        orch = Orchestrator(client, config=OrchestratorConfig(
            concurrency=3, plan_with_llm=False))
        result = await orch.run(pr)
        assert result.reviewed_chunks == 5
        assert len(result.findings) == 5

    async def test_semaphore_caps_tasks_in_flight(self) -> None:
        pr = make_pr(8)
        client = FakeLLMClient(default=EMPTY, latency=0.02)
        orch = Orchestrator(client, config=OrchestratorConfig(
            concurrency=3, plan_with_llm=False))
        result = await orch.run(pr)
        assert result.timings.peak_overlap <= 3
        assert result.timings.peak_overlap > 1

    async def test_parallel_beats_sequential_with_identical_findings(self) -> None:
        """The core claim: same work, same result, real overlap, less wall clock."""
        pr = make_pr(8)

        async def measure(sequential: bool, concurrency: int) -> tuple[Timings, int]:
            client = FakeLLMClient(default=finding_for(11), latency=0.03)
            orch = Orchestrator(client, config=OrchestratorConfig(
                concurrency=concurrency, sequential=sequential, plan_with_llm=False))
            result = await orch.run(pr)
            return result.timings, len(result.findings)

        seq_timings, seq_findings = await measure(True, 1)
        par_timings, par_findings = await measure(False, 8)

        assert seq_timings.peak_overlap == 1
        assert par_timings.peak_overlap >= 4
        assert par_timings.review_s < seq_timings.review_s
        assert seq_findings == par_findings

    async def test_summed_reviewer_time_exceeds_wall_clock_when_parallel(self) -> None:
        pr = make_pr(6)
        client = FakeLLMClient(default=EMPTY, latency=0.03)
        orch = Orchestrator(client, config=OrchestratorConfig(
            concurrency=6, plan_with_llm=False))
        result = await orch.run(pr)
        assert result.timings.sum_reviewer_s > result.timings.review_s * 1.5
        assert result.timings.parallel_gain > 1.5

    async def test_concurrency_one_is_not_overlapped(self) -> None:
        pr = make_pr(4)
        client = FakeLLMClient(default=EMPTY, latency=0.01)
        orch = Orchestrator(client, config=OrchestratorConfig(
            concurrency=1, plan_with_llm=False))
        result = await orch.run(pr)
        assert result.timings.peak_overlap == 1

    async def test_skipped_chunks_are_not_reviewed(self) -> None:
        pr = make_pr(3)
        from reviewer.fetch import build_chunks
        ids = [c.chunk_id for c in build_chunks(pr)]
        client = FakeLLMClient(
            default=EMPTY,
            responses={"Chunks to plan": json.dumps({"plan": [
                {"chunk_id": cid, "review": i != 0, "attach": []}
                for i, cid in enumerate(ids)]})})
        orch = Orchestrator(client, config=OrchestratorConfig(concurrency=3))
        result = await orch.run(pr)
        assert result.skipped_by_plan == 1
        assert result.reviewed_chunks == 2


class TestFailureContainment:
    async def test_one_failing_reviewer_does_not_sink_the_run(self) -> None:
        pr = make_pr(6)
        # Two transport failures, then success: some chunks fail, others do not.
        client = FakeLLMClient(default=finding_for(11), fail_times=2, max_retries=0)
        orch = Orchestrator(client, config=OrchestratorConfig(
            concurrency=6, plan_with_llm=False))
        result = await orch.run(pr)
        assert result.reviewed_chunks == 6
        assert result.failures, "expected some chunk to fail"
        assert len(result.failures) < 6, "expected some chunk to succeed"
        assert result.findings, "surviving chunks must still produce findings"

    async def test_reviewer_exception_is_converted_to_a_failed_task(self) -> None:
        pr = make_pr(3)

        class Exploding(Reviewer):
            async def review(self, chunk, **kwargs):  # type: ignore[override]
                raise RuntimeError("reviewer blew up")

        orch = Orchestrator(
            FakeLLMClient(default=EMPTY),
            config=OrchestratorConfig(concurrency=3, plan_with_llm=False),
            reviewer=Exploding(FakeLLMClient(default=EMPTY)),
        )
        result = await orch.run(pr)
        assert result.reviewed_chunks == 3
        assert len(result.failures) == 3
        assert "reviewer blew up" in (result.failures[0].error or "")

    async def test_per_task_timeout_is_enforced(self) -> None:
        pr = make_pr(2)

        class Slow(Reviewer):
            async def review(self, chunk, **kwargs):  # type: ignore[override]
                await asyncio.sleep(5)
                raise AssertionError("should have timed out")

        orch = Orchestrator(
            FakeLLMClient(default=EMPTY),
            config=OrchestratorConfig(concurrency=2, plan_with_llm=False,
                                      per_task_timeout=0.05),
            reviewer=Slow(FakeLLMClient(default=EMPTY)),
        )
        result = await orch.run(pr)
        assert len(result.failures) == 2
        assert "timed out" in (result.failures[0].error or "")

    async def test_empty_pr_is_handled(self) -> None:
        pr = PullRequest(ref=PRRef(owner="o", repo="r", number=1))
        result = await Orchestrator(FakeLLMClient()).run(pr)
        assert result.reviewed_chunks == 0
        assert result.findings == []
        assert result.timings.peak_overlap == 0


class TestTestFileCandidates:
    def test_sibling_and_tests_directory(self) -> None:
        candidates = _test_file_candidates("app/cache.py")
        assert "app/test_cache.py" in candidates
        assert "tests/test_cache.py" in candidates

    def test_src_layout_is_mapped_into_tests(self) -> None:
        candidates = _test_file_candidates("src/reviewer/judge.py")
        assert "tests/reviewer/test_judge.py" in candidates

    def test_candidates_are_unique(self) -> None:
        candidates = _test_file_candidates("a/b.py")
        assert len(candidates) == len(set(candidates))


class TestChunkPlanModel:
    def test_unknown_attachment_kinds_are_filtered(self) -> None:
        plan = ChunkPlan(chunk_id="a#1/1", attach=["full_file", "git_blame", "coffee"])
        assert plan.attachments() == ["full_file"]

    def test_defaults_to_reviewing(self) -> None:
        assert ChunkPlan(chunk_id="a#1/1").review is True
