"""Serveur MCP d'outils de code et leur usage par le reviewer."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path

import pytest

from reviewer.fetch import LocalSource
from reviewer.llm import LLMMessage, MockLLM
from reviewer.mcp_tools import CodeTools, build_server
from reviewer.models import ToolCall
from reviewer.orchestrator import plan_review
from reviewer.reviewer import review_task
from reviewer.tools import McpToolbox


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / "src").mkdir(parents=True)
    (root / "node_modules").mkdir()
    (root / "node_modules" / "x.js").write_text("function clamp() {}\n", encoding="utf-8")
    (root / "src" / "math.js").write_text(
        "function clamp(v, a=0, b=1) { return v < a ? a : v > b ? b : v; }\n"
        "const lerp = (a, b, t) => a + clamp(t) * (b - a);\n",
        encoding="utf-8",
    )
    (root / "src" / "lib.c").write_text(
        "static int helper(int x);\n"
        "CJSON_PUBLIC(int) helper(int x)\n{\n    return x + 1;\n}\n"
        "int main(void) { return helper(1); }\n",
        encoding="utf-8",
    )
    (root / "src" / "lib.rs").write_text(
        "pub struct Input {}\nimpl Input {\n    pub fn key_down(&self) -> bool { true }\n}\n",
        encoding="utf-8",
    )
    return root


def test_find_definition_per_language(repo: Path) -> None:
    t = CodeTools(repo)
    assert "src/math.js:1" in t.find_definition("clamp")
    assert "node_modules" not in t.find_definition("clamp")
    c = t.find_definition("helper")
    assert "src/lib.c:2" in c and "src/lib.c:1 " not in c  # le prototype (;) est ignoré
    assert "src/lib.rs:3" in t.find_definition("key_down")
    assert "src/lib.rs:1" in t.find_definition("Input")
    assert "aucune définition" in t.find_definition("absent")


def test_references_search_read_and_list(repo: Path) -> None:
    t = CodeTools(repo)
    refs = t.find_references("clamp")
    assert "src/math.js:1" in refs and "src/math.js:2" in refs
    assert "src/math.js:2" in t.search_repo("a + clamp(t)")
    out = t.read_file("src/lib.c", start_line=2, end_line=3)
    assert "    2 | CJSON_PUBLIC(int) helper(int x)" in out and "    4 |" not in out
    assert t.list_dir(".").splitlines() == ["src/"]
    with pytest.raises(ValueError):
        t.read_file("../secret.txt")
    with pytest.raises(ValueError):
        t.find_definition("a b")


async def test_mcp_toolbox_in_process(repo: Path) -> None:
    async with McpToolbox.connect(build_server(repo)) as box:
        assert set(box.names) == {
            "read_file",
            "search_repo",
            "find_definition",
            "find_references",
            "list_dir",
        }
        note = box.prompt_note()
        assert '"name": "find_definition", "symbol": "<symbol>"' in note
        out = await box.call(ToolCall(name="find_definition", symbol="clamp", path="ignoré"))
        assert "src/math.js:1" in out
        assert (await box.call(ToolCall(name="inconnu"))).startswith("outil inconnu")
        err = await box.call(ToolCall(name="read_file", path="../x"))
        assert "hors du dépôt" in err


async def test_reviewer_uses_mcp_tools(repo: Path, tmp_path: Path) -> None:
    diff = tmp_path / "c.diff"
    diff.write_text(
        "diff --git a/src/math.js b/src/math.js\n--- a/src/math.js\n+++ b/src/math.js\n"
        "@@ -2 +2 @@\n-const lerp = (a, b, t) => a + clamp(t) * (b - a);\n"
        "+const lerp = (a, b, t) => a + t * (b - a);\n",
        encoding="utf-8",
    )
    seen: list[str] = []

    def responder(_system: str, messages: Sequence[LLMMessage]) -> str:
        seen.append(str(messages[-1]["content"]))
        if len(messages) == 1:
            return json.dumps(
                {"tool_calls": [{"name": "find_definition", "symbol": "clamp"}], "findings": []}
            )
        return json.dumps({"tool_calls": [], "findings": []})

    source = LocalSource(diff, repo)
    plan = await plan_review(source)
    async with McpToolbox.connect(build_server(repo)) as box:
        out = await review_task(plan.tasks[0], plan.pr, MockLLM(responder), source, tools=box)
    assert out.findings == []
    assert "serveur MCP" in seen[0]
    assert "find_definition(symbol=clamp)" in seen[1] and "src/math.js:1" in seen[1]
