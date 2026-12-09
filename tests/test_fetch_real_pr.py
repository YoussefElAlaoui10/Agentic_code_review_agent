"""Milestone 1 acceptance: the fetcher works against a real dask/dask PR.

Excluded from the default run (`-m 'not network'`). Run it explicitly:

    pytest -m network

It asserts only structural invariants, never specific line counts: a real PR's
contents are not ours to pin, and the assertions must stay true as GitHub
evolves. The disk cache makes repeated runs free and offline after the first.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from reviewer.cache import DiskCache
from reviewer.fetch import GitHubFetcher, build_chunks, parse_pr_target

pytestmark = pytest.mark.network

# A merged, modest-sized dask/dask PR touching Python source files. Merged PRs
# are used on purpose: their diff no longer changes, so the test is stable.
REAL_PR = "https://github.com/dask/dask/pull/12224"


@pytest.fixture
def real_cache(tmp_path: Path) -> DiskCache:
    """Cache under REVIEWER_CACHE_DIR when set, so CI reruns stay offline."""
    shared = os.environ.get("REVIEWER_CACHE_DIR")
    return DiskCache(Path(shared) if shared else tmp_path / "cache")


async def test_fetches_and_chunks_a_real_pr(real_cache: DiskCache) -> None:
    ref = parse_pr_target(REAL_PR)
    assert ref.slug == "dask/dask#12224"

    async with GitHubFetcher(cache=real_cache) as fetcher:
        result = await fetcher.fetch(ref)

    pr = result.pr
    assert pr.title, "a real PR always has a title"
    assert pr.head_sha, "head sha is needed by the read_file tool"
    assert pr.files, "the PR must expose at least one reviewable file"

    # Every reviewable file carries a parsed patch with usable line numbers.
    for file in pr.files:
        assert file.patch, f"{file.filename} kept without a patch"
        assert file.hunks, f"{file.filename} patch did not parse into hunks"
        assert file.added_line_numbers or file.status == "removed", (
            f"{file.filename} has no added lines to review"
        )

    chunks = build_chunks(pr, token_budget=6000)
    assert chunks, "chunking produced no work"

    # Chunking must not lose or duplicate a changed line.
    for file in pr.files:
        file_chunks = [c for c in chunks if c.file.filename == file.filename]
        assert file_chunks, f"{file.filename} produced no chunk"
        recovered: set[int] = set()
        for chunk in file_chunks:
            assert chunk.total == len(file_chunks)
            recovered |= chunk.added_line_numbers
        assert recovered == set(file.added_line_numbers)

    print(f"\n{pr.ref.slug}: {pr.title}")
    print(f"  {len(pr.files)} reviewable files, {len(pr.skipped)} skipped, "
          f"{len(chunks)} chunks, +{pr.total_additions} lines")
    print(f"  fetched in {result.elapsed_s:.2f}s "
          f"({result.requests_made} requests, {result.cache_hits} cache hits)")
