"""Hito 1 : modèles, fetcher (GitHub simulé) et découpage du diff."""

from __future__ import annotations

import base64
import json
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from reviewer.diff import changed_lines, parse_hunks, parse_unified_diff, split_into_chunks
from reviewer.fetch import (
    GitHubClient,
    GitHubSource,
    LocalSource,
    filter_files,
    parse_pr_url,
)
from reviewer.models import ChangedFile, Finding

PATCH = """@@ -1,3 +1,4 @@
 import os
+import sys
 x = 1
 y = 2
@@ -10,2 +11,3 @@ def f():
     a = 1
+    b = a / 0
     return a"""


async def no_sleep(_: float) -> None:
    return None


def test_finding_validation() -> None:
    f = Finding(
        file="a.py",
        line_start=9,
        line_end=3,
        severity="high",
        category="bug",
        title="  deux\nlignes ",
        justification="x",
        confidence=0.7,
    )
    assert (f.line_start, f.line_end) == (3, 9)
    assert f.title == "deux lignes"
    with pytest.raises(ValidationError):
        Finding(
            file="a.py",
            severity="critical",
            category="bug",
            title="t",  # type: ignore[arg-type]
            justification="j",
            confidence=0.5,
        )
    with pytest.raises(ValidationError):
        Finding(
            file="a.py",
            severity="low",
            category="bug",
            title="t",
            justification="j",
            confidence=1.5,
        )


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/dask/dask/pull/11500",
        "https://github.com/dask/dask/pull/11500/files",
        "dask/dask#11500",
    ],
)
def test_parse_pr_url(url: str) -> None:
    assert parse_pr_url(url) == ("dask", "dask", 11500)


def test_parse_pr_url_rejects_garbage() -> None:
    with pytest.raises(ValueError):
        parse_pr_url("https://github.com/dask/dask/issues/3")


def test_hunks_and_changed_lines() -> None:
    hunks = parse_hunks(PATCH)
    assert [(h.new_start, h.new_count) for h in hunks] == [(1, 4), (11, 3)]
    assert changed_lines(PATCH) == {2, 12}


def test_split_respects_budget() -> None:
    chunks = split_into_chunks("a.py", PATCH, max_tokens=10_000)
    assert len(chunks) == 1 and chunks[0].line_ranges == [(1, 4), (11, 13)]
    small = split_into_chunks("a.py", PATCH, max_tokens=20)
    assert len(small) >= 2
    assert all(c.total == len(small) for c in small)


def test_split_big_hunk_is_marked_truncated() -> None:
    body = "\n".join(f"+ligne_{i} = {i}" for i in range(400))
    patch = f"@@ -0,0 +1,400 @@\n{body}"
    chunks = split_into_chunks("big.py", patch, max_tokens=500)
    assert len(chunks) > 1 and all(c.truncated for c in chunks)
    assert chunks[0].line_ranges[0][0] == 1
    assert chunks[-1].line_ranges[0][1] == 400


def test_filters() -> None:
    files = [
        ChangedFile(filename="src/a.py", patch=PATCH),
        ChangedFile(filename="uv.lock", patch=PATCH),
        ChangedFile(filename="web/dist/app.min.js", patch=PATCH),
        ChangedFile(filename="img/logo.png"),
        ChangedFile(filename="old.py", status="removed", patch=PATCH),
        ChangedFile(filename="third_party/x/y.c", patch=PATCH),
    ]
    kept, skipped = filter_files(files)
    assert [f.filename for f in kept] == ["src/a.py"]
    assert len(skipped) == 5 and all(s.reason for s in skipped)


def _fake_github(requests: list[httpx.Request]) -> httpx.MockTransport:
    state = {"rate_limited": False}

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        path = request.url.path
        if path.endswith("/pulls/7"):
            return httpx.Response(
                200, json={"title": "Fix", "body": "desc", "head": {"sha": "abc123"}}
            )
        if path.endswith("/pulls/7/files"):
            page = int(request.url.params["page"])
            if page == 2 and not state["rate_limited"]:
                state["rate_limited"] = True
                return httpx.Response(429, headers={"retry-after": "1"})
            n = 100 if page == 1 else 5
            return httpx.Response(
                200,
                json=[
                    {
                        "filename": f"f{page}_{i}.py",
                        "status": "modified",
                        "additions": 1,
                        "deletions": 0,
                        "patch": PATCH,
                    }
                    for i in range(n)
                ],
            )
        if "/contents/" in path:
            assert request.url.params["ref"] == "abc123"
            return httpx.Response(
                200,
                json={"encoding": "base64", "content": base64.b64encode(b"print(1)\n").decode()},
            )
        return httpx.Response(404, json={})

    return httpx.MockTransport(handler)


async def test_github_pagination_retry_and_cache(tmp_path: Path) -> None:
    requests: list[httpx.Request] = []
    client = GitHubClient(
        token="secret-token", transport=_fake_github(requests), cache_root=tmp_path, sleep=no_sleep
    )
    source = GitHubSource("https://github.com/o/r/pull/7", client=client)
    pr = await source.get_pr()
    assert pr.title == "Fix" and pr.head_sha == "abc123"
    files = await source.list_files()
    assert len(files) == 105
    assert await source.read_file("f.py") == "print(1)\n"
    assert requests[0].headers["Authorization"] == "Bearer secret-token"
    n = len(requests)
    # Deuxième passage : tout vient du cache disque, aucune requête réseau.
    source2 = GitHubSource(
        "o/r#7",
        client=GitHubClient(
            token="", transport=_fake_github(requests), cache_root=tmp_path, sleep=no_sleep
        ),
    )
    assert len(await source2.list_files()) == 105
    assert len(requests) == n
    # Le jeton n'est jamais écrit dans le cache.
    for f in tmp_path.rglob("*.json"):
        assert "secret-token" not in f.read_text(encoding="utf-8")
    await client.aclose()


async def test_local_source(tmp_path: Path) -> None:
    (tmp_path / "repo").mkdir()
    (tmp_path / "repo" / "a.py").write_text("x = 1\n", encoding="utf-8")
    diff = (
        "diff --git a/a.py b/a.py\nindex 1..2 100644\n--- a/a.py\n+++ b/a.py\n"
        "@@ -1 +1 @@\n-x = 0\n+x = 1\n"
        "diff --git a/img.png b/img.png\nBinary files a/img.png and b/img.png differ\n"
    )
    (tmp_path / "c.diff").write_text(diff, encoding="utf-8")
    src = LocalSource(tmp_path / "c.diff", tmp_path / "repo")
    files = await src.list_files()
    assert [(f.filename, f.additions, f.deletions) for f in files] == [
        ("a.py", 1, 1),
        ("img.png", 0, 0),
    ]
    assert files[1].patch is None
    assert await src.read_file("a.py") == "x = 1\n"
    assert await src.read_file("../c.diff") is None  # pas de sortie du dépôt
    assert await src.search("x = 1") == ["a.py"]


def test_parse_unified_diff_new_file() -> None:
    diff = (
        "diff --git a/n.py b/n.py\nnew file mode 100644\nindex 0..1\n--- /dev/null\n"
        "+++ b/n.py\n@@ -0,0 +1,2 @@\n+a = 1\n+b = 2\n"
    )
    (f,) = parse_unified_diff(diff)
    assert f.status == "added" and f.additions == 2
    assert json.loads(f.model_dump_json())["filename"] == "n.py"
