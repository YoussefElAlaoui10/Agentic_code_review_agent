"""Model validation: the boundary where untrusted LLM JSON becomes typed data."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from reviewer.models import ChangedFile, Chunk, Finding, Hunk, PRRef, ReviewReport


def make_finding(**overrides: object) -> Finding:
    base: dict[str, object] = {
        "file": "app/cache.py", "line_start": 12, "line_end": 12,
        "severity": "high", "category": "bug", "title": "Lock never released",
        "justification": "release() is unreachable when the body raises",
        "confidence": 0.8,
    }
    base.update(overrides)
    return Finding.model_validate(base)


class TestFindingNormalisation:
    @pytest.mark.parametrize(
        ("raw", "expected"),
        [("CRITICAL", "high"), ("blocker", "high"), ("Warning", "medium"),
         ("nit", "low"), ("high", "high")],
    )
    def test_severity_aliases(self, raw: str, expected: str) -> None:
        assert make_finding(severity=raw).severity == expected

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [("performance", "perf"), ("correctness", "bug"), ("security", "bug"),
         ("missing_test", "test"), ("readability", "style"), ("perf", "perf")],
    )
    def test_category_aliases(self, raw: str, expected: str) -> None:
        assert make_finding(category=raw).category == expected

    def test_unknown_severity_is_rejected(self) -> None:
        with pytest.raises(ValidationError):
            make_finding(severity="catastrophic")

    def test_unknown_category_is_rejected(self) -> None:
        with pytest.raises(ValidationError):
            make_finding(category="vibes")

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [(0.8, 0.8), (85, 0.85), (100, 1.0), (1.5, 1.0), (-0.2, 0.0), ("0.4", 0.4)],
    )
    def test_confidence_is_clamped_and_rescaled(self, raw: object, expected: float) -> None:
        assert make_finding(confidence=raw).confidence == pytest.approx(expected)

    def test_title_is_collapsed_to_one_line(self) -> None:
        finding = make_finding(title="  ## Lock\n   never   released  ")
        assert finding.title == "Lock never released"

    def test_empty_title_is_rejected(self) -> None:
        with pytest.raises(ValidationError):
            make_finding(title="   ")

    def test_extra_keys_are_ignored(self) -> None:
        """Models add commentary fields; they must not break parsing."""
        finding = Finding.model_validate({
            "file": "a.py", "severity": "low", "category": "style",
            "title": "t", "justification": "j", "confidence": 0.5,
            "hallucinated_extra": {"nested": True},
        })
        assert finding.title == "t"


class TestFindingLineRanges:
    def test_string_line_numbers_are_coerced(self) -> None:
        assert make_finding(line_start="L42", line_end="42").line_span == (42, 42)

    def test_inverted_range_is_repaired(self) -> None:
        assert make_finding(line_start=20, line_end=12).line_span == (12, 20)

    def test_half_specified_range_is_filled(self) -> None:
        assert make_finding(line_start=None, line_end=42).line_span == (42, 42)
        assert make_finding(line_start=7, line_end=None).line_span == (7, 7)

    def test_missing_range_is_allowed(self) -> None:
        assert make_finding(line_start=None, line_end=None).line_span is None

    def test_zero_line_is_rejected(self) -> None:
        with pytest.raises(ValidationError):
            make_finding(line_start=0, line_end=0)


class TestOverlap:
    def test_within_tolerance_overlaps(self) -> None:
        a = make_finding(line_start=12, line_end=12)
        b = make_finding(line_start=15, line_end=15)
        assert a.overlaps(b, tolerance=3)

    def test_beyond_tolerance_does_not(self) -> None:
        a = make_finding(line_start=12, line_end=12)
        b = make_finding(line_start=40, line_end=40)
        assert not a.overlaps(b, tolerance=3)

    def test_different_files_never_overlap(self) -> None:
        a = make_finding(file="a.py")
        b = make_finding(file="b.py")
        assert not a.overlaps(b)

    def test_file_level_finding_overlaps_any_line(self) -> None:
        whole_file = make_finding(line_start=None, line_end=None)
        assert whole_file.overlaps(make_finding(line_start=99, line_end=99))


class TestSorting:
    def test_severity_then_confidence(self) -> None:
        findings = [
            make_finding(severity="low", confidence=0.99, title="low but certain"),
            make_finding(severity="high", confidence=0.2, title="high but unsure"),
            make_finding(severity="high", confidence=0.9, title="high and certain"),
        ]
        report = ReviewReport(pr_url="u", findings=findings)
        assert [f.title for f in report.sorted_findings()] == [
            "high and certain", "high but unsure", "low but certain",
        ]

    def test_grouping_skips_empty_categories(self) -> None:
        report = ReviewReport(pr_url="u", findings=[make_finding(category="bug")])
        assert list(report.by_category()) == ["bug"]


class TestHunk:
    def test_added_lines_carry_new_file_numbers(self) -> None:
        hunk = Hunk(old_start=10, old_count=2, new_start=10, new_count=4,
                    lines=(" ctx", "+one", "+two", "-gone"))
        assert hunk.added_lines() == [(11, "one"), (12, "two")]

    def test_removed_lines_do_not_advance_numbering(self) -> None:
        hunk = Hunk(old_start=1, old_count=3, new_start=1, new_count=2,
                    lines=("-a", "-b", "+c"))
        assert hunk.added_lines() == [(1, "c")]

    def test_rendered_text_marks_added_lines(self) -> None:
        hunk = Hunk(old_start=1, old_count=1, new_start=1, new_count=2,
                    lines=(" keep", "+new"))
        text = hunk.to_text()
        assert "2 + new" in text
        assert text.startswith("@@ -1,1 +1,2 @@")


class TestChangedFile:
    @pytest.mark.parametrize(
        ("name", "is_test"),
        [("tests/test_a.py", True), ("app/test_b.py", True), ("a/b_test.py", True),
         ("app/cache.py", False), ("contest/thing.py", False)],
    )
    def test_test_file_detection(self, name: str, is_test: bool) -> None:
        assert ChangedFile(filename=name).is_test_file is is_test

    def test_language_from_extension(self) -> None:
        assert ChangedFile(filename="a/b.py").language == "python"
        assert ChangedFile(filename="a/b.tsx").language == "typescript"
        assert ChangedFile(filename="Makefile").language == "text"


class TestChunkRendering:
    def test_prompt_text_announces_a_split(self) -> None:
        file = ChangedFile(filename="a.py", additions=1)
        hunk = Hunk(old_start=1, old_count=1, new_start=1, new_count=2,
                    lines=(" k", "+n"))
        chunk = Chunk(file=file, hunks=(hunk,), index=1, total=3)
        text = chunk.to_prompt_text()
        assert "Chunk: 2 of 3" in text
        assert chunk.chunk_id == "a.py#2/3"

    def test_single_chunk_is_not_announced(self) -> None:
        file = ChangedFile(filename="a.py")
        hunk = Hunk(old_start=1, old_count=1, new_start=1, new_count=1, lines=(" k",))
        assert "Chunk:" not in Chunk(file=file, hunks=(hunk,)).to_prompt_text()


class TestPRRef:
    def test_derived_paths(self) -> None:
        ref = PRRef(owner="dask", repo="dask", number=11000)
        assert ref.slug == "dask/dask#11000"
        assert ref.api_path == "/repos/dask/dask/pulls/11000"
        assert ref.url.endswith("/pull/11000")

    def test_number_must_be_positive(self) -> None:
        with pytest.raises(ValidationError):
            PRRef(owner="a", repo="b", number=0)


class TestConfidenceScaleHeuristic:
    """The 0-100 vs 0-1-overshoot boundary is a documented judgement call."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [(0.0, 0.0), (1.0, 1.0), (1.5, 1.0), (9.9, 1.0),
         (11, 0.11), (85, 0.85), (100, 1.0), (250, 1.0)],
    )
    def test_boundary_behaviour(self, raw: float, expected: float) -> None:
        assert make_finding(confidence=raw).confidence == pytest.approx(expected)

    def test_booleans_are_not_silently_accepted(self) -> None:
        with pytest.raises(ValidationError):
            make_finding(confidence=True)
