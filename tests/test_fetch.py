"""Fetcher tests. GitHub is mocked with respx; nothing here touches the network."""

from __future__ import annotations

import httpx
import pytest

from reviewer.cache import DiskCache
from reviewer.fetch import (
    DEFAULT_SKIP_GLOBS,
    FetchError,
    GitHubFetcher,
    TokenCounter,
    build_chunks,
    load_local_diff,
    parse_hunks,
    parse_pr_target,
    should_skip,
    split_into_chunks,
)
from reviewer.models import ChangedFile, Hunk, PRRef

from .conftest import SAMPLE_PATCH, pr_files_payload, pr_meta_payload

API = "https://api.github.com"


class TestTargetParsing:
    @pytest.mark.parametrize(
        "target",
        ["https://github.com/dask/dask/pull/11000",
         "http://github.com/dask/dask/pull/11000",
         "https://github.com/dask/dask/pull/11000/files",
         "dask/dask#11000",
         "dask/dask/pull/11000",
         "  https://github.com/dask/dask/pull/11000  "],
    )
    def test_accepted_forms(self, target: str) -> None:
        assert parse_pr_target(target).slug == "dask/dask#11000"

    def test_dotted_repository_name(self) -> None:
        ref = parse_pr_target("https://github.com/numpy/numpy.org/pull/7")
        assert (ref.owner, ref.repo, ref.number) == ("numpy", "numpy.org", 7)

    @pytest.mark.parametrize(
        "target",
        ["not a pull request", "https://github.com/dask/dask", "dask/dask#abc", ""],
    )
    def test_rejected_forms(self, target: str) -> None:
        with pytest.raises(FetchError, match="cannot parse"):
            parse_pr_target(target)


class TestSkipList:
    @pytest.mark.parametrize(
        "name",
        ["uv.lock", "poetry.lock", "package-lock.json", "app/package-lock.json",
         "vendor/x/y.py", "node_modules/a/b.js", "static/app.min.js",
         "docs/logo.png", "proto/thing_pb2.py", "app/migrations/0001_init.py"],
    )
    def test_skipped(self, name: str) -> None:
        assert should_skip(name) is not None

    @pytest.mark.parametrize(
        "name",
        ["app/cache.py", "src/reviewer/fetch.py", "tests/test_a.py",
         "README.md", "Makefile", "app/vendors.py"],
    )
    def test_not_skipped(self, name: str) -> None:
        assert should_skip(name) is None

    def test_root_level_lockfile_is_caught(self) -> None:
        """A '**/' glob alone does not match a file at the repository root."""
        assert should_skip("uv.lock", ("**/uv.lock",)) is not None

    def test_custom_glob_list_replaces_the_default(self) -> None:
        assert should_skip("uv.lock", ("**/*.md",)) is None
        assert should_skip("README.md", ("**/*.md",)) is not None

    def test_default_list_is_a_tuple_of_patterns(self) -> None:
        assert all(isinstance(p, str) for p in DEFAULT_SKIP_GLOBS)


class TestHunkParsing:
    def test_parses_header_and_body(self) -> None:
        hunks = parse_hunks(SAMPLE_PATCH)
        assert len(hunks) == 1
        assert (hunks[0].old_start, hunks[0].new_start) == (10, 10)
        assert len(hunks[0].added_lines()) == 8

    def test_multiple_hunks(self) -> None:
        patch = ("@@ -1,2 +1,3 @@\n a\n+b\n"
                 "@@ -20,2 +21,3 @@\n c\n+d\n")
        hunks = parse_hunks(patch)
        assert [h.new_start for h in hunks] == [1, 21]

    def test_single_line_hunk_without_count(self) -> None:
        """`@@ -1 +1 @@` omits the counts; they default to 1."""
        hunks = parse_hunks("@@ -1 +1 @@\n-old\n+new")
        assert (hunks[0].old_count, hunks[0].new_count) == (1, 1)

    def test_no_newline_marker_is_dropped(self) -> None:
        hunks = parse_hunks("@@ -1,1 +1,1 @@\n+x\n\\ No newline at end of file")
        assert hunks[0].lines == ("+x",)

    def test_preamble_is_ignored(self) -> None:
        patch = "--- a/x.py\n+++ b/x.py\n@@ -1,1 +1,2 @@\n a\n+b"
        assert parse_hunks(patch)[0].lines == (" a", "+b")

    @pytest.mark.parametrize("empty", [None, ""])
    def test_empty_patch(self, empty: str | None) -> None:
        assert parse_hunks(empty) == ()


class TestChunking:
    @staticmethod
    def _file_with_hunks(count: int, lines_each: int = 20) -> ChangedFile:
        hunks = tuple(
            Hunk(old_start=1 + i * 100, old_count=lines_each,
                 new_start=1 + i * 100, new_count=lines_each,
                 lines=tuple(f"+line {j} of hunk {i}" for j in range(lines_each)))
            for i in range(count)
        )
        return ChangedFile(filename="big.py", additions=count * lines_each, hunks=hunks)

    def test_small_file_is_one_chunk(self) -> None:
        chunks = split_into_chunks(self._file_with_hunks(2), token_budget=10_000)
        assert len(chunks) == 1
        assert chunks[0].total == 1 and not chunks[0].is_split

    def test_large_file_is_split_under_budget(self) -> None:
        file = self._file_with_hunks(10, lines_each=40)
        chunks = split_into_chunks(file, token_budget=200)
        assert len(chunks) > 1
        assert all(c.total == len(chunks) for c in chunks)
        assert [c.index for c in chunks] == list(range(len(chunks)))

    def test_every_hunk_survives_the_split(self) -> None:
        """No changed line may be lost by chunking."""
        file = self._file_with_hunks(7, lines_each=30)
        chunks = split_into_chunks(file, token_budget=150)
        assert sum(len(c.hunks) for c in chunks) == len(file.hunks)
        assert set().union(*(c.added_line_numbers for c in chunks)) == file.added_line_numbers

    def test_oversized_single_hunk_is_emitted_alone(self) -> None:
        """Truncating would hide real changed lines, so the chunk goes over budget."""
        file = self._file_with_hunks(1, lines_each=500)
        chunks = split_into_chunks(file, token_budget=50)
        assert len(chunks) == 1
        assert chunks[0].est_tokens > 50

    def test_file_without_hunks_yields_nothing(self) -> None:
        assert split_into_chunks(ChangedFile(filename="a.png")) == []

    def test_build_chunks_orders_largest_file_first(self) -> None:
        from reviewer.models import PullRequest
        small = ChangedFile(filename="small.py", additions=1,
                            hunks=(Hunk(old_start=1, old_count=1, new_start=1,
                                        new_count=1, lines=("+a",)),))
        large = ChangedFile(filename="large.py", additions=100,
                            hunks=(Hunk(old_start=1, old_count=1, new_start=1,
                                        new_count=1, lines=("+b",)),))
        pr = PullRequest(ref=PRRef(owner="o", repo="r", number=1),
                         files=(small, large))
        assert [c.file.filename for c in build_chunks(pr)] == ["large.py", "small.py"]


class TestTokenCounter:
    def test_proportional_to_length(self) -> None:
        counter = TokenCounter(chars_per_token=4.0)
        assert counter.count("x" * 400) == 100

    def test_never_zero(self) -> None:
        assert TokenCounter().count("") == 1


class TestFetchAgainstMockedGitHub:
    @staticmethod
    def _routes(respx_mock, files_payload: list[dict] | None = None) -> None:
        respx_mock.get(f"{API}/repos/dask/dask/pulls/11000").mock(
            return_value=httpx.Response(200, json=pr_meta_payload()))
        respx_mock.get(url__startswith=f"{API}/repos/dask/dask/pulls/11000/files").mock(
            return_value=httpx.Response(
                200, json=files_payload if files_payload is not None else pr_files_payload()))

    async def test_reviewable_files_and_skips(self, respx_mock) -> None:
        self._routes(respx_mock)
        async with GitHubFetcher(token="") as fetcher:
            result = await fetcher.fetch(PRRef(owner="dask", repo="dask", number=11000))

        names = [f.filename for f in result.pr.files]
        assert names == ["app/cache.py", "app/fetcher.py", "tests/test_cache.py"]
        skipped = dict(result.pr.skipped)
        assert "uv.lock" in skipped
        assert "vendor/lib/thing.py" in skipped
        # The PNG is caught by the extension glob before the patch is examined,
        # which is cheaper than inspecting it.
        assert "skip pattern" in skipped["docs/logo.png"]

    async def test_source_file_without_a_patch_is_skipped_with_a_reason(
            self, respx_mock) -> None:
        """A diff too large for the API has no patch, and no glob catches it."""
        self._routes(respx_mock)
        async with GitHubFetcher(token="") as fetcher:
            result = await fetcher.fetch(PRRef(owner="dask", repo="dask", number=11000))
        skipped = dict(result.pr.skipped)
        assert "no patch" in skipped["app/huge.py"]
        assert "app/huge.py" not in [f.filename for f in result.pr.files]

    async def test_metadata_is_captured(self, respx_mock) -> None:
        self._routes(respx_mock)
        async with GitHubFetcher(token="") as fetcher:
            pr = (await fetcher.fetch(PRRef(owner="dask", repo="dask", number=11000))).pr
        assert pr.title == "Add cache put/get"
        assert pr.head_sha == "head123"
        assert pr.author == "someone"
        assert pr.touches_tests is True

    async def test_hunks_are_parsed_during_fetch(self, respx_mock) -> None:
        self._routes(respx_mock)
        async with GitHubFetcher(token="") as fetcher:
            pr = (await fetcher.fetch(PRRef(owner="dask", repo="dask", number=11000))).pr
        cache_py = next(f for f in pr.files if f.filename == "app/cache.py")
        assert cache_py.hunks
        assert 13 in cache_py.added_line_numbers

    async def test_pagination_stops_on_a_short_page(self, respx_mock) -> None:
        self._routes(respx_mock)
        async with GitHubFetcher(token="") as fetcher:
            result = await fetcher.fetch(PRRef(owner="dask", repo="dask", number=11000))
        # 6 entries < per_page=100, so exactly one files request plus metadata.
        assert result.requests_made == 2

    async def test_max_files_is_honoured(self, respx_mock) -> None:
        self._routes(respx_mock)
        async with GitHubFetcher(token="", max_files=1) as fetcher:
            result = await fetcher.fetch(PRRef(owner="dask", repo="dask", number=11000))
        assert len(result.pr.files) == 1

    async def test_cache_avoids_a_second_request(self, respx_mock, tmp_path) -> None:
        self._routes(respx_mock)
        cache = DiskCache(tmp_path / "c")
        ref = PRRef(owner="dask", repo="dask", number=11000)
        async with GitHubFetcher(token="", cache=cache) as fetcher:
            first = await fetcher.fetch(ref)
        async with GitHubFetcher(token="", cache=cache) as fetcher:
            second = await fetcher.fetch(ref)
        assert first.requests_made == 2
        assert second.requests_made == 0
        assert second.cache_hits == 2
        assert [f.filename for f in second.pr.files] == [f.filename for f in first.pr.files]

    async def test_token_is_sent_but_never_in_the_cache_key(self, respx_mock, tmp_path) -> None:
        self._routes(respx_mock)
        cache = DiskCache(tmp_path / "c")
        ref = PRRef(owner="dask", repo="dask", number=11000)
        async with GitHubFetcher(token="secret-token-value", cache=cache) as fetcher:
            await fetcher.fetch(ref)
        sent = respx_mock.calls.last.request.headers.get("authorization")
        assert sent == "Bearer secret-token-value"
        on_disk = "\n".join(
            p.read_text(encoding="utf-8") for p in (tmp_path / "c").rglob("*.json")
        )
        assert "secret-token-value" not in on_disk
        assert "secret-token-value" not in "".join(
            str(p) for p in (tmp_path / "c").rglob("*")
        )


class TestFetchErrors:
    async def test_404_is_explained(self, respx_mock) -> None:
        respx_mock.get(f"{API}/repos/x/y/pulls/1").mock(return_value=httpx.Response(404, json={}))
        async with GitHubFetcher(token="") as fetcher:
            with pytest.raises(FetchError, match="404"):
                await fetcher.fetch(PRRef(owner="x", repo="y", number=1))

    async def test_rate_limit_suggests_a_token(self, respx_mock) -> None:
        respx_mock.get(f"{API}/repos/x/y/pulls/1").mock(
            return_value=httpx.Response(403, text="API rate limit exceeded"))
        async with GitHubFetcher(token="") as fetcher:
            with pytest.raises(FetchError, match="GITHUB_TOKEN"):
                await fetcher.fetch(PRRef(owner="x", repo="y", number=1))

    async def test_401_does_not_echo_the_token(self, respx_mock) -> None:
        respx_mock.get(f"{API}/repos/x/y/pulls/1").mock(
            return_value=httpx.Response(401, json={"message": "Bad credentials"}))
        async with GitHubFetcher(token="super-secret") as fetcher:
            with pytest.raises(FetchError) as exc:
                await fetcher.fetch(PRRef(owner="x", repo="y", number=1))
        assert "super-secret" not in str(exc.value)

    async def test_transport_error_is_wrapped(self, respx_mock) -> None:
        respx_mock.get(f"{API}/repos/x/y/pulls/1").mock(side_effect=httpx.ConnectError("boom"))
        async with GitHubFetcher(token="") as fetcher:
            with pytest.raises(FetchError, match="cannot reach GitHub"):
                await fetcher.fetch(PRRef(owner="x", repo="y", number=1))

    async def test_read_file_returns_none_when_absent(self, respx_mock) -> None:
        respx_mock.get(url__startswith=f"{API}/repos/x/y/contents/").mock(
            return_value=httpx.Response(404, json={}))
        async with GitHubFetcher(token="") as fetcher:
            assert await fetcher.read_file(
                PRRef(owner="x", repo="y", number=1), "gone.py", "head") is None


class TestLocalDiff:
    def test_parses_a_multi_file_diff(self, tmp_path) -> None:
        diff = tmp_path / "change.patch"
        diff.write_text(
            "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n"
            "@@ -1,1 +1,2 @@\n x\n+y\n"
            "diff --git a/b.py b/b.py\nnew file mode 100644\n--- /dev/null\n+++ b/b.py\n"
            "@@ -0,0 +1,1 @@\n+z\n",
            encoding="utf-8")
        pr = load_local_diff(diff)
        assert [f.filename for f in pr.files] == ["a.py", "b.py"]
        assert pr.files[1].status == "added"

    def test_empty_file_is_an_error(self, tmp_path) -> None:
        empty = tmp_path / "empty.patch"
        empty.write_text("not a diff", encoding="utf-8")
        with pytest.raises(FetchError, match="no reviewable file"):
            load_local_diff(empty)
