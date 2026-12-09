"""Scorer tests. The benchmark's numbers are only as trustworthy as these."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bench.scoring import (
    CATEGORIES,
    Label,
    Predicted,
    matches,
    score,
    score_by_category,
)

LABELS_DIR = Path(__file__).resolve().parents[1] / "bench" / "labels"


def label(file: str = "a.py", start: int = 10, end: int | None = None,
          category: str = "bug") -> Label:
    return Label(file=file, line_start=start,
                 line_end=end if end is not None else start, category=category)


def pred(file: str = "a.py", start: int | None = 10, end: int | None = None,
         category: str = "bug", confidence: float = 0.8,
         title: str = "t") -> Predicted:
    return Predicted(file=file, line_start=start,
                     line_end=end if end is not None else start,
                     category=category, confidence=confidence, title=title)


class TestMatchRule:
    def test_exact_line_and_category(self) -> None:
        assert matches(label(start=10), pred(start=10))

    @pytest.mark.parametrize("line", [7, 8, 9, 10, 11, 12, 13])
    def test_within_tolerance(self, line: int) -> None:
        assert matches(label(start=10), pred(start=line))

    @pytest.mark.parametrize("line", [6, 14, 40])
    def test_outside_tolerance(self, line: int) -> None:
        assert not matches(label(start=10), pred(start=line))

    def test_overlapping_ranges(self) -> None:
        assert matches(label(start=10, end=20), pred(start=18, end=25))

    def test_different_file_never_matches(self) -> None:
        assert not matches(label(file="a.py"), pred(file="b.py"))

    def test_different_category_never_matches(self) -> None:
        assert not matches(label(category="bug"), pred(category="style"))

    def test_file_level_finding_is_not_a_match(self) -> None:
        """Counting a finding with no line as a hit would reward vagueness."""
        assert not matches(label(), pred(start=None, end=None))

    def test_tolerance_is_configurable(self) -> None:
        assert not matches(label(start=10), pred(start=20))
        assert matches(label(start=10), pred(start=20), tolerance=10)


class TestOneToOneMatching:
    def test_two_findings_on_one_label_give_one_tp_and_one_fp(self) -> None:
        """Without one-to-one matching precision would be inflated."""
        result = score([label(start=10)], [pred(start=10), pred(start=11)])
        assert (result.tp, result.fp, result.fn) == (1, 1, 0)

    def test_one_finding_cannot_claim_two_labels(self) -> None:
        result = score([label(start=10), label(start=12)], [pred(start=11)])
        assert (result.tp, result.fp, result.fn) == (1, 0, 1)

    def test_most_confident_finding_wins_the_label(self) -> None:
        weak = pred(start=10, confidence=0.3, title="weak")
        strong = pred(start=11, confidence=0.95, title="strong")
        result = score([label(start=10)], [weak, strong])
        assert result.tp == 1
        assert result.spurious[0].title == "weak"

    def test_disjoint_labels_and_findings(self) -> None:
        result = score([label(start=10), label(start=50)],
                       [pred(start=10), pred(start=50)])
        assert (result.tp, result.fp, result.fn) == (2, 0, 0)


class TestRates:
    def test_perfect(self) -> None:
        result = score([label()], [pred()])
        assert (result.precision, result.recall, result.f1) == (1.0, 1.0, 1.0)

    def test_all_missed(self) -> None:
        result = score([label()], [])
        assert (result.tp, result.fn) == (0, 1)
        assert result.recall == 0.0
        assert result.precision == 0.0
        assert result.f1 == 0.0

    def test_all_spurious(self) -> None:
        result = score([], [pred()])
        assert (result.fp, result.support) == (1, 0)
        assert result.precision == 0.0

    def test_no_labels_and_no_findings_is_not_an_error(self) -> None:
        result = score([], [])
        assert (result.tp, result.fp, result.fn) == (0, 0, 0)
        assert result.f1 == 0.0

    def test_f1_is_the_harmonic_mean(self) -> None:
        # 2 tp, 2 fp, 2 fn -> p = r = 0.5 -> f1 = 0.5
        labels = [label(start=10), label(start=50), label(start=90)]
        preds = [pred(start=10), pred(start=50), pred(start=200), pred(start=300)]
        result = score(labels, preds)
        assert (result.tp, result.fp, result.fn) == (2, 2, 1)
        assert result.precision == pytest.approx(0.5)
        assert result.recall == pytest.approx(2 / 3)
        assert result.f1 == pytest.approx(2 * 0.5 * (2 / 3) / (0.5 + 2 / 3))

    def test_support_counts_labels_not_findings(self) -> None:
        result = score([label(start=10), label(start=90)], [pred(start=10)])
        assert result.support == 2


class TestPerCategory:
    def test_each_category_is_scored_in_isolation(self) -> None:
        labels = [label(start=10, category="bug"), label(start=50, category="style")]
        preds = [pred(start=10, category="bug"), pred(start=50, category="perf")]
        by_cat = score_by_category(labels, preds)
        assert by_cat["bug"].tp == 1 and by_cat["bug"].fp == 0
        assert by_cat["style"].fn == 1
        assert by_cat["perf"].fp == 1
        assert by_cat["test"].support == 0

    def test_all_categories_are_always_present(self) -> None:
        by_cat = score_by_category([], [])
        assert set(by_cat) == set(CATEGORIES)

    def test_category_totals_agree_with_the_overall_score(self) -> None:
        labels = [label(start=10, category="bug"), label(start=50, category="style"),
                  label(start=90, category="test")]
        preds = [pred(start=10, category="bug"), pred(start=52, category="style"),
                 pred(start=300, category="perf")]
        overall = score(labels, preds)
        by_cat = score_by_category(labels, preds)
        assert sum(s.tp for s in by_cat.values()) == overall.tp
        assert sum(s.fp for s in by_cat.values()) == overall.fp
        assert sum(s.fn for s in by_cat.values()) == overall.fn


class TestLabelFiles:
    """The committed ground truth must stay well-formed and self-consistent."""

    @staticmethod
    def _files() -> list[Path]:
        return sorted(LABELS_DIR.glob("*.json"))

    def test_twenty_cases_are_committed(self) -> None:
        assert len(self._files()) == 20, "the brief asks for 10-20 labelled PRs"

    def test_every_label_parses_and_is_well_formed(self) -> None:
        total = 0
        for path in self._files():
            payload = json.loads(path.read_text(encoding="utf-8"))
            assert payload["pr_url"].startswith("https://github.com/")
            assert payload["reviewed_sha"], f"{path.name}: no reviewed revision"
            for raw in payload["expected"]:
                parsed = Label.from_dict(raw)
                assert parsed.category in CATEGORIES, parsed.category
                assert parsed.severity in {"high", "medium", "low"}
                assert parsed.line_start >= 1
                assert parsed.line_end >= parsed.line_start
                assert parsed.note, f"{path.name}: a label with no note"
                total += 1
        assert total == 42, f"expected 42 labels, found {total}"

    def test_every_exclusion_carries_a_reason(self) -> None:
        kinds: set[str] = set()
        count = 0
        for path in self._files():
            payload = json.loads(path.read_text(encoding="utf-8"))
            for excluded in payload["excluded"]:
                assert excluded["reason"], f"{path.name}: exclusion with no reason"
                kinds.add(excluded["reason_kind"])
                count += 1
        assert count == 19
        assert kinds == {"enhancement", "not-in-diff", "question", "withdrawn",
                         "formatter", "out-of-scope", "value-objection"}

    def test_labels_and_exclusions_do_not_exceed_the_comments(self) -> None:
        """Every label and exclusion traces back to a real human comment."""
        for path in self._files():
            payload = json.loads(path.read_text(encoding="utf-8"))
            accounted = len(payload["expected"]) + len(payload["excluded"])
            assert accounted <= payload["human_comments_on_revision"], (
                f"{path.name}: {accounted} labels/exclusions for "
                f"{payload['human_comments_on_revision']} comments"
            )

    def test_no_two_labels_in_one_file_collide_under_the_match_rule(self) -> None:
        """Two labels a finding could both satisfy would make scoring ambiguous."""
        collisions: list[str] = []
        for path in self._files():
            payload = json.loads(path.read_text(encoding="utf-8"))
            labels = [Label.from_dict(r) for r in payload["expected"]]
            for i, first in enumerate(labels):
                for second in labels[i + 1:]:
                    if first.file != second.file or first.category != second.category:
                        continue
                    probe = Predicted(file=first.file, line_start=first.line_start,
                                      line_end=first.line_end,
                                      category=first.category)
                    if matches(second, probe):
                        collisions.append(
                            f"{path.name}: {first.where} vs {second.where} "
                            f"({first.category})")
        assert collisions == [], f"overlapping same-category labels: {collisions}"
