"""Matching and scoring for the benchmark.

The rule is the brief's: a finding is a true positive when it is on the **same
file**, its line range **overlaps** the label's within **±3 lines**, and the
**category matches**.

Two details the rule does not state but which decide whether the numbers mean
anything:

* **One-to-one matching.** Each label may be claimed by at most one finding, and
  each finding may claim at most one label. Without it, three findings on one
  line would each count as a true positive and precision would be inflated.
* **Greedy by confidence.** Candidate pairs are considered most-confident first,
  so when two findings could claim the same label the better one wins and the
  other is correctly counted as a false positive.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

LINE_TOLERANCE = 3
CATEGORIES = ("bug", "style", "test", "perf")


@dataclass(frozen=True, slots=True)
class Label:
    """One hand-annotated expected finding."""

    file: str
    line_start: int
    line_end: int
    category: str
    severity: str = "medium"
    note: str = ""
    provenance: str = "human"

    @property
    def where(self) -> str:
        if self.line_start == self.line_end:
            return f"{self.file}:{self.line_start}"
        return f"{self.file}:{self.line_start}-{self.line_end}"

    @classmethod
    def from_dict(cls, payload: dict[str, Any]) -> Label:
        start = int(payload["line_start"])
        end = int(payload.get("line_end") or start)
        return cls(
            file=str(payload["file"]), line_start=start, line_end=end,
            category=str(payload["category"]),
            severity=str(payload.get("severity", "medium")),
            note=str(payload.get("note", "")),
            provenance=str(payload.get("provenance", "human")),
        )


@dataclass(frozen=True, slots=True)
class Predicted:
    """One published finding, reduced to what matching needs."""

    file: str
    line_start: int | None
    line_end: int | None
    category: str
    confidence: float = 0.0
    title: str = ""

    @property
    def where(self) -> str:
        if self.line_start is None:
            return self.file
        if self.line_start == self.line_end:
            return f"{self.file}:{self.line_start}"
        return f"{self.file}:{self.line_start}-{self.line_end}"


def matches(label: Label, predicted: Predicted, *,
            tolerance: int = LINE_TOLERANCE) -> bool:
    """The brief's rule: same file, overlapping lines within ±tolerance, same category."""
    if label.file != predicted.file:
        return False
    if label.category != predicted.category:
        return False
    if predicted.line_start is None or predicted.line_end is None:
        # A file-level finding cannot be checked against a line range, so it is
        # never a true positive. Counting it as one would reward vagueness.
        return False
    return (label.line_start - tolerance <= predicted.line_end
            and predicted.line_start - tolerance <= label.line_end)


@dataclass
class Score:
    """Confusion counts plus the derived rates."""

    name: str = "overall"
    tp: int = 0
    fp: int = 0
    fn: int = 0
    matched: list[tuple[str, str]] = field(default_factory=list)
    missed: list[Label] = field(default_factory=list)
    spurious: list[Predicted] = field(default_factory=list)

    @property
    def precision(self) -> float:
        denominator = self.tp + self.fp
        return self.tp / denominator if denominator else 0.0

    @property
    def recall(self) -> float:
        denominator = self.tp + self.fn
        return self.tp / denominator if denominator else 0.0

    @property
    def f1(self) -> float:
        p, r = self.precision, self.recall
        return 2 * p * r / (p + r) if (p + r) else 0.0

    @property
    def support(self) -> int:
        """Number of labels in this slice; a rate over 0 labels is meaningless."""
        return self.tp + self.fn

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name, "tp": self.tp, "fp": self.fp, "fn": self.fn,
            "support": self.support,
            "precision": round(self.precision, 4),
            "recall": round(self.recall, 4),
            "f1": round(self.f1, 4),
            "missed": [{"where": m.where, "category": m.category, "note": m.note}
                       for m in self.missed],
            "spurious": [{"where": s.where, "category": s.category,
                          "confidence": s.confidence, "title": s.title}
                         for s in self.spurious],
        }


def score(labels: Sequence[Label], predictions: Sequence[Predicted], *,
          tolerance: int = LINE_TOLERANCE, name: str = "overall") -> Score:
    """One-to-one greedy matching, most-confident candidate pair first."""
    result = Score(name=name)

    pairs: list[tuple[float, int, int]] = []
    for pi, predicted in enumerate(predictions):
        for li, label in enumerate(labels):
            if matches(label, predicted, tolerance=tolerance):
                pairs.append((predicted.confidence, pi, li))
    pairs.sort(key=lambda t: (-t[0], t[1], t[2]))

    used_predictions: set[int] = set()
    used_labels: set[int] = set()
    for _confidence, pi, li in pairs:
        if pi in used_predictions or li in used_labels:
            continue
        used_predictions.add(pi)
        used_labels.add(li)
        result.tp += 1
        result.matched.append((labels[li].where, predictions[pi].where))

    for pi, predicted in enumerate(predictions):
        if pi not in used_predictions:
            result.fp += 1
            result.spurious.append(predicted)
    for li, label in enumerate(labels):
        if li not in used_labels:
            result.fn += 1
            result.missed.append(label)
    return result


def score_by_category(labels: Sequence[Label], predictions: Sequence[Predicted],
                      *, tolerance: int = LINE_TOLERANCE) -> dict[str, Score]:
    """Per-category scores.

    Each category is scored in isolation, which is the only reading that makes
    sense: a `bug` finding can never match a `style` label under the rule, so a
    category's false positives are its own.
    """
    out: dict[str, Score] = {}
    for category in CATEGORIES:
        out[category] = score(
            [lab for lab in labels if lab.category == category],
            [p for p in predictions if p.category == category],
            tolerance=tolerance, name=category,
        )
    return out
