"""Tests de l'orchestrateur : plan, parallélisme borné, isolation des erreurs, temps."""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
import respx

from reviewer.fetch import API_ROOT, FetchedPullRequest, GitHubClient, split_patch
from reviewer.llm import LLMError, LLMResponse
from reviewer.models import ChangedFile, Chunk, ChunkReview, PullRequestInfo, PullRequestRef
from reviewer.orchestrator import (
    Orchestrator,
    OrchestratorConfig,
    candidate_test_paths,
    is_test_path,
    matching_tests,
)
from reviewer.reviewer import Reviewer

from .fakes import finding, findings_json

INFO = PullRequestInfo(
    ref=PullRequestRef(owner="o", repo="r", number=9),
    title="Titre",
    body="",
    head_sha="head",
    base_sha="base",
)


@dataclass
class TrackingLLM:
    """LLM factice qui mesure le nombre d'appels simultanés."""

    delay: float = 0.05
    model: str = "fake"
    fail_on: str | None = None
    active: int = 0
    peak: int = 0
    users: list[str] = field(default_factory=list)

    async def complete(
        self, system: str, user: str, *, json_schema: dict[str, Any] | None = None
    ) -> LLMResponse:
        self.active += 1
        self.peak = max(self.peak, self.active)
        self.users.append(user)
        try:
            await asyncio.sleep(self.delay)
            if self.fail_on and self.fail_on in user:
                raise LLMError("HTTP 400 simulé")
            return LLMResponse(text=findings_json(finding()), model=self.model)
        finally:
            self.active -= 1


async def no_sleep(_: float) -> None:
    return None


def chunks(n: int) -> list[Chunk]:
    return [
        Chunk(file=f"pkg/m{i}.py", index=0, total=1, patch=f"@@ -1 +1 @@\n+x = {i}" + "#" * i)
        for i in range(n)
    ]


def fetched(files: list[ChangedFile]) -> FetchedPullRequest:
    all_chunks = [c for f in files for c in split_patch(f.filename, f.patch or "")]
    return FetchedPullRequest(info=INFO, files=files, skipped=[], chunks=all_chunks)


def cf(name: str, status: str = "modified", patch: str = "@@ -1 +1 @@\n+x = 1") -> ChangedFile:
    return ChangedFile(filename=name, status=status, additions=1, deletions=0, patch=patch)  # type: ignore[arg-type]


# --------------------------------------------------------------- heuristiques


def test_heuristiques_de_tests() -> None:
    assert is_test_path("dask/array/tests/test_core.py")
    assert is_test_path("src/app.spec.ts") and is_test_path("pkg/foo_test.go")
    assert not is_test_path("dask/array/core.py")
    assert "dask/array/tests/test_core.py" in candidate_test_paths("dask/array/core.py")
    assert candidate_test_paths("src/a.ts")[0] == "src/a.test.ts"
    assert matching_tests("dask/array/slicing.py", ["dask/array/tests/test_slicing.py"]) == [
        "dask/array/tests/test_slicing.py"
    ]
    # Nom trop générique : seule une correspondance exacte compte.
    assert matching_tests("dask/array/core.py", ["dask/dataframe/tests/test_core.py"]) == []
    assert matching_tests("dask/array/core.py", ["dask/array/tests/test_core.py"]) == [
        "dask/array/tests/test_core.py"
    ]


# --------------------------------------------------------------- parallélisme


@pytest.mark.parametrize("concurrency", [1, 3, 6])
async def test_concurrence_bornee(concurrency: int) -> None:
    llm = TrackingLLM(delay=0.03)
    orch = Orchestrator(Reviewer(llm, sleep=no_sleep), config=OrchestratorConfig(concurrency))
    from reviewer.models import ReviewTask

    results, _ = await orch.run([ReviewTask(chunk=c) for c in chunks(8)])
    assert llm.peak == concurrency
    assert len(results) == 8 and all(r.error is None for r in results)


async def test_acceleration_mesuree() -> None:
    from reviewer.models import ReviewTask

    tasks = [ReviewTask(chunk=c) for c in chunks(6)]
    seq = Orchestrator(
        Reviewer(TrackingLLM(delay=0.1), sleep=no_sleep), config=OrchestratorConfig(1)
    )
    par = Orchestrator(
        Reviewer(TrackingLLM(delay=0.1), sleep=no_sleep), config=OrchestratorConfig(3)
    )
    _, wall_seq = await seq.run(tasks)
    results, wall_par = await par.run(tasks)
    assert wall_seq >= 0.6 and wall_par < 0.45
    assert wall_seq / wall_par > 1.8
    # Frise temporelle : au plus 3 morceaux démarrent avant la fin du premier.
    first_end = min(r.ended_s for r in results)
    assert sum(1 for r in results if r.started_s < first_end) == 3


async def test_un_echec_n_arrete_pas_la_revue() -> None:
    from reviewer.models import ReviewTask

    llm = TrackingLLM(fail_on="pkg/m2.py")
    orch = Orchestrator(Reviewer(llm, sleep=no_sleep), config=OrchestratorConfig(3))
    results, _ = await orch.run([ReviewTask(chunk=c) for c in chunks(5)])
    failed = [r for r in results if r.error]
    assert [r.file for r in failed] == ["pkg/m2.py"]
    assert sum(len(r.findings) for r in results) == 4
    assert [r.file for r in results] == [f"pkg/m{i}.py" for i in range(5)]  # ordre conservé


class ExplodingReviewer(Reviewer):
    async def review(self, chunk: Chunk, **kw: Any) -> ChunkReview:
        if chunk.file == "pkg/m1.py":
            raise RuntimeError("bogue inattendu")
        return await super().review(chunk, **kw)


async def test_exception_inattendue_isolee() -> None:
    from reviewer.models import ReviewTask

    orch = Orchestrator(ExplodingReviewer(TrackingLLM(), sleep=no_sleep))
    results, _ = await orch.run([ReviewTask(chunk=c) for c in chunks(3)])
    assert results[1].error and "bogue inattendu" in results[1].error
    assert results[0].error is None and results[2].error is None


def test_concurrence_invalide() -> None:
    with pytest.raises(ValueError):
        Orchestrator(Reviewer(TrackingLLM()), config=OrchestratorConfig(0))


# --------------------------------------------------------------- plan et contexte


@pytest.fixture
async def github() -> AsyncIterator[GitHubClient]:
    async with httpx.AsyncClient(base_url=API_ROOT) as http:
        yield GitHubClient(token="t", http=http)


@respx.mock
async def test_plan_joint_le_contexte(github: GitHubClient) -> None:
    contents = f"{API_ROOT}/repos/o/r/contents"
    respx.get(f"{contents}/pkg/core.py").mock(return_value=httpx.Response(200, text="def f(): ..."))
    respx.get(f"{contents}/pkg/tests/test_slicing.py").mock(
        return_value=httpx.Response(200, text="def test_s(): ...")
    )
    respx.get(f"{contents}/pkg/slicing.py").mock(return_value=httpx.Response(200, text="code"))
    respx.get(url__startswith=f"{contents}/").mock(return_value=httpx.Response(404))

    pr = fetched(
        [
            cf("pkg/core.py", patch="@@ -1 +1 @@\n+" + "y" * 200),
            cf("pkg/new.py", status="added"),
            cf("pkg/slicing.py"),
            cf("pkg/tests/test_slicing.py"),
            cf("README.md"),
        ]
    )
    tasks = await Orchestrator(Reviewer(TrackingLLM()), github=github).plan(pr)
    by_file = {t.chunk.file: t for t in tasks}

    assert tasks[0].chunk.file == "pkg/core.py"  # plus gros morceau en premier
    core = by_file["pkg/core.py"]
    assert [r.path for r in core.related] == ["pkg/core.py"]
    assert any("aucun ne semble lié" in n for n in core.notes)

    assert by_file["pkg/new.py"].related == []  # fichier ajouté : pas de fichier complet
    assert by_file["pkg/new.py"].file_status == "added"

    slicing = by_file["pkg/slicing.py"]
    assert [r.path for r in slicing.related] == ["pkg/slicing.py", "pkg/tests/test_slicing.py"]
    assert any("modifie des tests liés" in n for n in slicing.notes)

    assert by_file["README.md"].related == [] and by_file["README.md"].notes == []


async def test_review_rapport_et_temps() -> None:
    llm = TrackingLLM(delay=0.02, fail_on="pkg/b.py")
    orch = Orchestrator(Reviewer(llm, sleep=no_sleep), config=OrchestratorConfig(2))
    report = await orch.review(
        fetched([cf("pkg/a.py"), cf("pkg/b.py"), cf("pkg/c.py")]), fetch_s=0.5
    )
    assert report.pr_url == "https://github.com/o/r/pull/9"
    assert (report.stats.chunks_total, report.stats.chunks_failed) == (3, 1)
    assert report.stats.findings_raw == 2 and len(report.findings) == 2
    assert report.timings.concurrency == 2 and report.timings.fetch_s == 0.5
    assert report.timings.review_sum_s >= report.timings.review_s > 0
    assert set(report.timings.per_chunk_s) == {"pkg/a.py#1/1", "pkg/b.py#1/1", "pkg/c.py#1/1"}
    assert any("pkg/b.py" in e for e in report.errors)
    assert "La PR ne modifie aucun fichier de test." in llm.users[0]


def test_extrait_centre_sur_le_morceau_pour_gros_fichier() -> None:
    from reviewer.orchestrator import file_context

    full = "\n".join(f"ligne_{i:05d} = {i}" for i in range(1, 10_001))  # ~190 000 caractères
    chunk = Chunk(file="big.py", index=0, total=1, patch="@@", line_start=5174, line_end=5180)
    ctx = file_context(chunk, full, OrchestratorConfig(max_full_file_chars=4_000))
    assert len(ctx.content) <= 4_000
    assert "  5174 | ligne_05174 = 5174" in ctx.content
    assert "  5180 | ligne_05180 = 5180" in ctx.content
    assert "ligne_00001" not in ctx.content
    assert "lignes" in ctx.role and "sur 10000" in ctx.role
    small = file_context(chunk, "x = 1\n", OrchestratorConfig())
    assert small.content == "x = 1\n" and small.role.startswith("fichier complet")
