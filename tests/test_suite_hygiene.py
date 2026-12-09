"""Guards against failure modes that make tests vanish instead of fail.

A test that is never collected is worse than a failing one: the suite stays
green and nobody looks. During development five classes decorated with a
class-level `@respx.mock` were silently dropped from collection, hiding about
thirty-seven tests -- including the fetcher's pagination, caching and
token-non-leak checks. These guards make that specific mistake loud.
"""

from __future__ import annotations

import re
from pathlib import Path

TESTS_DIR = Path(__file__).parent
SRC_DIR = TESTS_DIR.parent / "src" / "reviewer"

_CLASS_LEVEL_RESPX = re.compile(r"^@respx\.mock\s*\n\s*class ", re.MULTILINE)


def _test_files() -> list[Path]:
    return sorted(p for p in TESTS_DIR.glob("test_*.py"))


class TestCollectionHygiene:
    def test_no_class_level_respx_mock(self) -> None:
        """`@respx.mock` on a class with async methods prevents collection.

        Use the `respx_mock` fixture instead; it works for sync and async tests
        and shows up in the signature.
        """
        offenders = [
            path.name for path in _test_files()
            if _CLASS_LEVEL_RESPX.search(path.read_text(encoding="utf-8"))
        ]
        assert offenders == [], (
            "class-level @respx.mock silently drops the whole class from "
            f"collection; use the respx_mock fixture in: {offenders}"
        )

    def test_every_test_file_declares_at_least_one_test(self) -> None:
        empty = [
            path.name for path in _test_files()
            if "def test_" not in path.read_text(encoding="utf-8")
        ]
        assert empty == []

    def test_test_package_is_importable(self) -> None:
        """Without __init__.py, `from .conftest import ...` fails at collection."""
        assert (TESTS_DIR / "__init__.py").exists()


class TestSourceHygiene:
    def test_no_module_level_environment_reads(self) -> None:
        """Reading os.environ at import time makes configuration untestable.

        `REVIEWER_CACHE_DIR` was read into a module constant, so a fixture that
        set it afterwards was ignored and the suite wrote into the developer's
        real cache. Environment reads belong inside functions.
        """
        pattern = re.compile(r"^[A-Z_]+\s*(:[^=]+)?=\s*.*os\.environ", re.MULTILINE)
        offenders: list[str] = []
        for path in sorted(SRC_DIR.glob("*.py")):
            for match in pattern.finditer(path.read_text(encoding="utf-8")):
                offenders.append(f"{path.name}: {match.group(0).strip()[:70]}")
        # GITHUB_API and the model defaults are deliberate: they are overridden
        # by argument, never by a late environment change.
        allowed = {"fetch.py", "llm.py"}
        unexpected = [o for o in offenders if o.split(":")[0] not in allowed]
        assert unexpected == [], f"read the environment lazily instead: {unexpected}"

    def test_prompts_are_data_not_code(self) -> None:
        """The brief requires the prompts in prompts/*.md, not hard-coded."""
        prompts_dir = SRC_DIR.parents[1] / "prompts"
        for name in ("reviewer", "orchestrator", "judge"):
            assert (prompts_dir / f"{name}.md").is_file(), f"missing {name}.md"
