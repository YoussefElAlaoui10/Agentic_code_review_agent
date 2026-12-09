import itertools

import pytest

from reviewer.fetch import HUNK_RE, estimate_tokens, filter_files, parse_pr_url, split_patch
from reviewer.models import ChangedFile

PATCH = """@@ -1,3 +1,4 @@ def f():
 a = 1
-b = 2
+b = 3
+c = 4
 d = 5
@@ -40,2 +41,3 @@ def g():
 x = 1
+y = 2
 z = 3"""


def test_parse_pr_url() -> None:
    ref = parse_pr_url("https://github.com/dask/dask/pull/11512/files")
    assert (ref.owner, ref.repo, ref.number) == ("dask", "dask", 11512)
    assert parse_pr_url("dask/dask#7").number == 7
    with pytest.raises(ValueError):
        parse_pr_url("https://gitlab.com/a/b/merge_requests/1")


def test_petit_patch_un_seul_morceau() -> None:
    chunks = split_patch("a.py", PATCH, max_tokens=1000)
    assert len(chunks) == 1
    c = chunks[0]
    assert (c.line_start, c.line_end, c.partial, c.total) == (1, 43, False, 1)
    assert c.patch.count("@@ -") == 2


def test_budget_separe_les_hunks() -> None:
    chunks = split_patch("a.py", PATCH, max_tokens=20)
    assert len(chunks) == 2
    assert [(c.line_start, c.line_end) for c in chunks] == [(1, 4), (41, 43)]
    assert [c.key for c in chunks] == ["a.py#1/2", "a.py#2/2"]
    assert not any(c.partial for c in chunks)


def test_hunk_trop_gros_coupe_avec_entetes_valides() -> None:
    lines = [f"+ligne_ajoutee_{i} = {i}" for i in range(200)]
    patch = "@@ -0,0 +1,200 @@\n" + "\n".join(lines)
    chunks = split_patch("big.py", patch, max_tokens=300)
    assert len(chunks) > 1
    assert all(c.partial for c in chunks)
    assert all(estimate_tokens(c.patch) <= 300 + 20 for c in chunks)
    # Les plages se suivent et couvrent exactement 1..200.
    assert chunks[0].line_start == 1 and chunks[-1].line_end == 200
    for prev, nxt in itertools.pairwise(chunks):
        assert prev.line_end is not None and nxt.line_start == prev.line_end + 1
    # Chaque en-tête annonce le bon nombre de lignes.
    for c in chunks:
        header, *body = c.patch.split("\n")
        m = HUNK_RE.match(header)
        assert m is not None and int(m[4]) == len(body)


def test_suppression_pure_sans_plage() -> None:
    chunks = split_patch("a.py", "@@ -5,2 +4,0 @@\n-x\n-y")
    assert chunks[0].line_start is None


def file(name: str, **kw: object) -> ChangedFile:
    data: dict[str, object] = {
        "filename": name,
        "status": "modified",
        "additions": 1,
        "deletions": 0,
        "patch": "@@ -1 +1 @@\n+x",
    }
    data.update(kw)
    return ChangedFile.model_validate(data)


def test_filtrage() -> None:
    files = [
        file("src/core.py"),
        file("uv.lock"),
        file("web/node_modules/x/index.js"),
        file("img/logo.png", patch=None),
        file("data.bin", patch=None, additions=0, deletions=0),
        file("old.py", status="removed"),
        file("big.sql", patch=None, additions=50000),
    ]
    kept, skipped = filter_files(files)
    assert [f.filename for f in kept] == ["src/core.py"]
    reasons = {s.filename: s.reason for s in skipped}
    assert "uv.lock" in reasons and "*.lock" in reasons["uv.lock"]
    assert "node_modules" in reasons["web/node_modules/x/index.js"]
    assert reasons["old.py"] == "fichier supprimé"
    assert "binaire" in reasons["big.sql"]
    assert reasons["data.bin"] == "aucune modification de contenu"
