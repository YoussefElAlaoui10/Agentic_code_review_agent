"""Hito 5 : CLI (mode local, mock heuristique, erreurs d'arguments)."""

from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from reviewer.cli import app

runner = CliRunner()


def make_case(tmp_path: Path) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "a.py").write_text(
        "def f(a):\n    if a == None:\n        return 1 / 0\n", encoding="utf-8"
    )
    diff = (
        "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1,2 +1,3 @@\n def f(a):\n"
        "-    return a\n+    if a == None:\n+        return 1 / 0\n"
    )
    (tmp_path / "c.diff").write_text(diff, encoding="utf-8")
    return tmp_path / "c.diff", repo


def test_cli_local_mock_writes_outputs(tmp_path: Path) -> None:
    diff, repo = make_case(tmp_path)
    out = tmp_path / "out"
    res = runner.invoke(
        app,
        [
            "--diff",
            str(diff),
            "--repo",
            str(repo),
            "--provider",
            "mock",
            "--out",
            str(out),
            "-c",
            "2",
            "--min-confidence",
            "0.6",
        ],
    )
    assert res.exit_code == 0, res.output
    data = json.loads((out / "review.json").read_text(encoding="utf-8"))
    titles = {f["title"] for f in data["findings"]}
    assert titles == {"Division par zéro", "Comparaison à None avec =="}
    assert data["timings"]["concurrency"] == 2
    md = (out / "review.md").read_text(encoding="utf-8")
    assert "## Bugs (1)" in md and "## Style (1)" in md


def test_cli_threshold_drops_low_confidence(tmp_path: Path) -> None:
    diff, repo = make_case(tmp_path)
    out = tmp_path / "out"
    res = runner.invoke(
        app,
        [
            "--diff",
            str(diff),
            "--repo",
            str(repo),
            "--provider",
            "mock",
            "--out",
            str(out),
            "--min-confidence",
            "0.8",
        ],
    )
    assert res.exit_code == 0
    data = json.loads((out / "review.json").read_text(encoding="utf-8"))
    assert [f["title"] for f in data["findings"]] == ["Division par zéro"]
    assert "seuil" in data["dropped"][0]["reason"]


def test_cli_argument_errors(tmp_path: Path) -> None:
    diff, repo = make_case(tmp_path)
    assert runner.invoke(app, ["--provider", "mock"]).exit_code == 2
    assert runner.invoke(app, ["pas-une-url", "--provider", "mock"]).exit_code == 2
    res = runner.invoke(
        app,
        [
            "--diff",
            str(diff),
            "--repo",
            str(repo),
            "--provider",
            "mock",
            "--post",
            "--out",
            str(tmp_path / "o"),
        ],
    )
    assert res.exit_code == 2
    assert runner.invoke(app, ["o/r#1", "--provider", "inconnu"]).exit_code == 2
