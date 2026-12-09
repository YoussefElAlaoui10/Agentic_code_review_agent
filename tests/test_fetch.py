"""Tests du client GitHub avec une API simulée (respx) : aucun appel réseau."""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from reviewer.cache import DiskCache
from reviewer.fetch import API_ROOT, GitHubClient, GitHubError, fetch_pull_request, parse_pr_url

PULL = {"title": "Corrige f", "body": "desc", "head": {"sha": "h" * 40}, "base": {"sha": "b" * 40}}


def gh_file(i: int, **kw: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "filename": f"pkg/mod_{i}.py",
        "status": "modified",
        "additions": 1,
        "deletions": 1,
        "patch": f"@@ -1,1 +1,1 @@\n-a = {i}\n+a = {i + 1}",
    }
    data.update(kw)
    return data


class Sleeps:
    def __init__(self) -> None:
        self.calls: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.calls.append(delay)


@pytest.fixture
async def http() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(base_url=API_ROOT) as client:
        yield client


@respx.mock
async def test_pagination(http: httpx.AsyncClient) -> None:
    route = respx.get(f"{API_ROOT}/repos/o/r/pulls/1/files")
    route.side_effect = [
        httpx.Response(200, json=[gh_file(i) for i in range(100)]),
        httpx.Response(200, json=[gh_file(i) for i in range(100, 105)]),
    ]
    client = GitHubClient(token="t", http=http)
    files = await client.list_files(parse_pr_url("o/r#1"))
    assert len(files) == 105
    assert [c.request.url.params["page"] for c in route.calls] == ["1", "2"]
    assert route.calls[0].request.headers["Authorization"] == "Bearer t"


@respx.mock
async def test_retry_sur_429_puis_succes(http: httpx.AsyncClient) -> None:
    route = respx.get(f"{API_ROOT}/repos/o/r/pulls/1")
    route.side_effect = [
        httpx.Response(429, headers={"Retry-After": "7"}),
        httpx.Response(502),
        httpx.Response(200, json=PULL),
    ]
    sleeps = Sleeps()
    client = GitHubClient(token="t", http=http, sleep=sleeps, backoff_base=0.5)
    info = await client.get_pull(parse_pr_url("o/r#1"))
    assert info.title == "Corrige f" and info.head_sha == "h" * 40
    assert sleeps.calls[0] == 7.0  # Retry-After respecté
    assert 1.0 <= sleeps.calls[1] <= 1.5  # backoff exponentiel : 0.5 * 2**1 + jitter


@respx.mock
async def test_quota_epuise_403(http: httpx.AsyncClient) -> None:
    route = respx.get(f"{API_ROOT}/repos/o/r/pulls/1")
    route.side_effect = [
        httpx.Response(403, headers={"X-RateLimit-Remaining": "0"}, text="API rate limit exceeded"),
        httpx.Response(200, json=PULL),
    ]
    client = GitHubClient(token="t", http=http, sleep=Sleeps())
    assert (await client.get_pull(parse_pr_url("o/r#1"))).body == "desc"


@respx.mock
async def test_echec_apres_retries(http: httpx.AsyncClient) -> None:
    respx.get(f"{API_ROOT}/repos/o/r/pulls/1").mock(return_value=httpx.Response(503))
    sleeps = Sleeps()
    client = GitHubClient(token="t", http=http, sleep=sleeps, max_retries=2)
    with pytest.raises(GitHubError, match="503"):
        await client.get_pull(parse_pr_url("o/r#1"))
    assert len(sleeps.calls) == 2


@respx.mock
async def test_timeout_reessaye(http: httpx.AsyncClient) -> None:
    route = respx.get(f"{API_ROOT}/repos/o/r/pulls/1")
    route.side_effect = [httpx.ReadTimeout("lent"), httpx.Response(200, json=PULL)]
    client = GitHubClient(token="t", http=http, sleep=Sleeps())
    assert (await client.get_pull(parse_pr_url("o/r#1"))).title == "Corrige f"


@respx.mock
async def test_404_non_reessaye(http: httpx.AsyncClient) -> None:
    route = respx.get(f"{API_ROOT}/repos/o/r/pulls/1").mock(
        return_value=httpx.Response(404, text="Not Found")
    )
    client = GitHubClient(token="t", http=http, sleep=Sleeps())
    with pytest.raises(GitHubError, match="404"):
        await client.get_pull(parse_pr_url("o/r#1"))
    assert route.call_count == 1


@respx.mock
async def test_cache_disque(http: httpx.AsyncClient, tmp_path: Path) -> None:
    route = respx.get(f"{API_ROOT}/repos/o/r/pulls/1").mock(
        return_value=httpx.Response(200, json=PULL)
    )
    cache = DiskCache(tmp_path, "github")
    ref = parse_pr_url("o/r#1")
    await GitHubClient(token="secret-token", http=http, cache=cache).get_pull(ref)
    await GitHubClient(token="secret-token", http=http, cache=cache).get_pull(ref)
    assert route.call_count == 1
    # Le token n'apparaît nulle part dans le cache.
    for path in tmp_path.rglob("*.json"):
        assert "secret-token" not in path.read_text(encoding="utf-8")


@respx.mock
async def test_get_file(http: httpx.AsyncClient) -> None:
    respx.get(f"{API_ROOT}/repos/o/r/contents/a.py", params={"ref": "h"}).mock(
        return_value=httpx.Response(200, text="print(1)\n")
    )
    respx.get(f"{API_ROOT}/repos/o/r/contents/absent.py").mock(return_value=httpx.Response(404))
    client = GitHubClient(token="t", http=http)
    ref = parse_pr_url("o/r#1")
    assert await client.get_file(ref, "a.py", "h") == "print(1)\n"
    assert await client.get_file(ref, "absent.py", "h") is None


@respx.mock
async def test_fetch_pull_request_de_bout_en_bout(http: httpx.AsyncClient) -> None:
    respx.get(f"{API_ROOT}/repos/o/r/pulls/3").mock(return_value=httpx.Response(200, json=PULL))
    respx.get(f"{API_ROOT}/repos/o/r/pulls/3/files").mock(
        return_value=httpx.Response(
            200,
            json=[
                gh_file(1),
                gh_file(2, filename="uv.lock"),
                gh_file(3, filename="logo.png", patch=None),
            ],
        )
    )
    client = GitHubClient(token="t", http=http)
    pr = await fetch_pull_request(client, "https://github.com/o/r/pull/3")
    assert [f.filename for f in pr.files] == ["pkg/mod_1.py"]
    assert {s.filename for s in pr.skipped} == {"uv.lock", "logo.png"}
    assert len(pr.chunks) == 1 and pr.chunks[0].line_start == 1
