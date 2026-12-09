"""The judge: turn candidate findings into a publishable review.

Four stages, in this order:

1. **Merge duplicates** -- same file, overlapping lines, similar justification.
   Deterministic, so it is unit-testable and cannot hallucinate.
2. **Re-score with the diff in view** -- an LLM pass that replaces each
   reviewer's self-reported confidence with its own, and may drop a finding
   outright. This is the only stage that needs a model: judging whether a
   justification is actually supported by the diff is not a string operation.
3. **Filter** below `min_confidence` (default 0.6 per the brief).
4. **Sort** by severity, then confidence.

The LLM stage is bounded so it cannot damage the review: verdicts are matched
back to findings by id, and anything the model invents, renames, re-files or
returns twice is discarded. A model failure degrades the review to the
reviewers' own confidences rather than failing the run.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from .llm import LLMClient, LLMError
from .models import Chunk, Finding, Severity
from .reviewer import extract_json, load_prompt

logger = logging.getLogger(__name__)

DEFAULT_MIN_CONFIDENCE = 0.6
DEFAULT_LINE_TOLERANCE = 3
DEFAULT_SIMILARITY = 0.62
MAX_DIFF_EVIDENCE_LINES = 24


class Verdict(BaseModel):
    """One judge decision, as returned by the model."""

    model_config = ConfigDict(extra="ignore")

    id: str
    verdict: Literal["keep", "drop"] = "keep"
    confidence: float | None = None
    severity: Severity | None = None
    reason: str = ""


@dataclass(slots=True)
class JudgeConfig:
    min_confidence: float = DEFAULT_MIN_CONFIDENCE
    line_tolerance: int = DEFAULT_LINE_TOLERANCE
    similarity_threshold: float = DEFAULT_SIMILARITY
    rescore_with_llm: bool = True
    max_findings: int = 50
    # A high-severity finding just below the threshold is still shown, because
    # the cost of missing a crash outweighs one borderline comment.
    high_severity_floor: float = 0.45


@dataclass(slots=True)
class JudgeOutcome:
    findings: list[Finding] = field(default_factory=list)
    raw_count: int = 0
    after_merge: int = 0
    merged_groups: int = 0
    dropped_by_judge: int = 0
    dropped_low_confidence: int = 0
    dropped_over_cap: int = 0
    rescored: int = 0
    used_llm: bool = False
    llm_error: str | None = None
    elapsed_s: float = 0.0
    reasons: dict[str, str] = field(default_factory=dict)


def normalise_text(text: str) -> str:
    """Lowercase, strip code punctuation, collapse whitespace.

    Reviewers quote the offending code with varying backticks and quoting, so
    comparing raw strings under-merges obvious duplicates.
    """
    cleaned = re.sub(r"[`'\"()\[\]{},.;:]+", " ", (text or "").lower())
    return " ".join(cleaned.split())


def similarity(left: str, right: str) -> float:
    """Ratio in [0, 1] between two justifications."""
    a, b = normalise_text(left), normalise_text(right)
    if not a or not b:
        return 0.0
    if a == b:
        return 1.0
    return SequenceMatcher(None, a, b).ratio()


class Judge:
    """Deterministic merge and filter, with a bounded LLM re-scoring pass."""

    def __init__(
        self,
        client: LLMClient | None = None,
        *,
        config: JudgeConfig | None = None,
        prompts_dir: Path | None = None,
    ) -> None:
        self.client = client
        self.config = config or JudgeConfig()
        self.prompts_dir = prompts_dir

    async def judge(
        self,
        findings: Sequence[Finding],
        *,
        chunks: Sequence[Chunk] = (),
    ) -> JudgeOutcome:
        """Run the four stages. Never raises on a model problem."""
        started = time.perf_counter()
        outcome = JudgeOutcome(raw_count=len(findings))
        if not findings:
            outcome.elapsed_s = time.perf_counter() - started
            return outcome

        merged = self._merge_duplicates(findings, outcome)
        outcome.after_merge = len(merged)

        if self.config.rescore_with_llm and self.client is not None:
            merged = await self._rescore(merged, chunks, outcome)

        kept = self._filter(merged, outcome)
        ordered = sorted(kept, key=lambda f: f.sort_key())

        if len(ordered) > self.config.max_findings:
            outcome.dropped_over_cap = len(ordered) - self.config.max_findings
            ordered = ordered[: self.config.max_findings]

        outcome.findings = ordered
        outcome.elapsed_s = time.perf_counter() - started
        logger.info(
            "judge: %d raw -> %d merged -> %d published "
            "(%d dropped by judge, %d below %.2f, %d over cap)",
            outcome.raw_count, outcome.after_merge, len(ordered),
            outcome.dropped_by_judge, outcome.dropped_low_confidence,
            self.config.min_confidence, outcome.dropped_over_cap,
        )
        return outcome

    # ------------------------------------------------------------------ #
    # 1. Merge duplicates
    # ------------------------------------------------------------------ #

    def _merge_duplicates(self, findings: Sequence[Finding],
                          outcome: JudgeOutcome) -> list[Finding]:
        """Group by same file + overlapping lines + similar justification.

        Linear grouping against each group's representative, not pairwise over
        everything: with a cap of a few dozen findings the quadratic version
        would be fine, but comparing against the representative keeps groups
        from drifting -- A merging with B and B with C must not pull in a C that
        is nothing like A.
        """
        groups: list[list[Finding]] = []
        for finding in findings:
            for group in groups:
                head = group[0]
                if head.file != finding.file:
                    continue
                if not head.overlaps(finding, tolerance=self.config.line_tolerance):
                    continue
                if self._similar_enough(head, finding):
                    group.append(finding)
                    break
            else:
                groups.append([finding])

        merged: list[Finding] = []
        for group in groups:
            if len(group) > 1:
                outcome.merged_groups += 1
            merged.append(self._best_of(group))
        return merged

    def _similar_enough(self, left: Finding, right: Finding) -> bool:
        """Same defect described twice?

        The brief names the *justification* as the signal, and measurement backs
        that: real duplicates score 0.76-0.94 while unrelated findings on nearby
        lines score 0.24-0.27, so the justification separates them cleanly.

        The title is corroborating evidence only, never sufficient on its own.
        An earlier version took `max(justification, title)`, which merged
        genuinely different defects whenever two reviewers happened to reuse a
        generic title such as "Missing test".

        Identical category plus overlapping lines is itself evidence, so the bar
        is lower there than across categories.
        """
        threshold = self.config.similarity_threshold
        if left.category == right.category:
            threshold *= 0.8
        justification = similarity(left.justification, right.justification)
        if justification >= threshold:
            return True
        # Borderline justification, rescued by a near-identical title.
        title = similarity(left.title, right.title)
        return justification >= threshold * 0.7 and title >= 0.85

    @staticmethod
    def _best_of(group: Sequence[Finding]) -> Finding:
        """Keep the most severe, then most confident, then best explained.

        Severity is taken from the most severe member: if one reviewer saw a
        crash where another saw a nit, the crash is the finding that matters.
        """
        # SEVERITY_ORDER puts high at rank 0, so the most severe member is the
        # minimum rank and `-rank` sorts it first.
        best = max(group, key=lambda f: (-f.severity_rank, f.confidence,
                                         len(f.justification)))
        most_severe = min(group, key=lambda f: f.severity_rank).severity
        others = tuple(sorted({f.reviewer for f in group if f.reviewer} -
                              {best.reviewer}))
        update: dict[str, object] = {}
        if most_severe != best.severity:
            update["severity"] = most_severe
        if others:
            update["agreed_by"] = others
        if not best.suggestion:
            suggestion = next((f.suggestion for f in group if f.suggestion), None)
            if suggestion:
                update["suggestion"] = suggestion
        return best.model_copy(update=update) if update else best

    # ------------------------------------------------------------------ #
    # 2. Re-score with the diff in view
    # ------------------------------------------------------------------ #

    def _evidence_for(self, finding: Finding,
                      chunks: Sequence[Chunk]) -> str:
        """The diff lines a finding points at, for the judge to check against."""
        span = finding.line_span
        lines: list[str] = []
        for chunk in chunks:
            if chunk.file.filename != finding.file:
                continue
            for hunk in chunk.hunks:
                for lineno, text in hunk.added_lines():
                    if span is None or (span[0] - 2 <= lineno <= span[1] + 2):
                        lines.append(f"{lineno:>6} + {text}")
        if not lines:
            return "(diff lines unavailable)"
        return "\n".join(lines[:MAX_DIFF_EVIDENCE_LINES])

    def _rescore_payload(self, findings: Sequence[Finding],
                         chunks: Sequence[Chunk]) -> str:
        blocks: list[str] = []
        for finding in findings:
            span = finding.line_span
            where = f"{span[0]}-{span[1]}" if span else "whole file"
            blocks.append(
                f"id: {finding.fingerprint()}\n"
                f"file: {finding.file}\n"
                f"lines: {where}\n"
                f"category: {finding.category}\n"
                f"severity: {finding.severity}\n"
                f"title: {finding.title}\n"
                f"justification: {finding.justification}\n"
                f"reviewer confidence: {finding.confidence:.2f}\n"
                f"diff evidence:\n{self._evidence_for(finding, chunks)}"
            )
        return (
            f"Judge these {len(findings)} candidate findings.\n\n"
            + "\n\n---\n\n".join(blocks)
            + "\n\nReturn your verdicts as JSON only."
        )

    async def _rescore(self, findings: Sequence[Finding],
                       chunks: Sequence[Chunk],
                       outcome: JudgeOutcome) -> list[Finding]:
        """Ask the model for verdicts; ignore anything it makes up."""
        if not findings or self.client is None:
            return list(findings)
        try:
            system = load_prompt("judge", directory=self.prompts_dir)
            response = await self.client.complete(
                [{"role": "user", "content": self._rescore_payload(findings, chunks)}],
                system=system, temperature=0.0, max_tokens=2000,
            )
        except LLMError as exc:
            outcome.llm_error = str(exc)
            logger.warning("judge re-scoring failed (%s); keeping reviewer scores", exc)
            return list(findings)

        payload = extract_json(response.text)
        raw = payload.get("verdicts") if isinstance(payload, dict) else payload
        if not isinstance(raw, list):
            outcome.llm_error = "judge did not return a verdict list"
            logger.warning("%s; keeping reviewer scores", outcome.llm_error)
            return list(findings)

        by_id = {f.fingerprint(): f for f in findings}
        verdicts: dict[str, Verdict] = {}
        for item in raw:
            if not isinstance(item, dict):
                continue
            try:
                verdict = Verdict.model_validate(item)
            except ValidationError:
                continue
            if verdict.id not in by_id:
                logger.debug("judge returned unknown id %r; ignored", verdict.id)
                continue
            if verdict.id in verdicts:
                continue  # first verdict wins; a duplicate is a model slip
            verdicts[verdict.id] = verdict

        if not verdicts:
            outcome.llm_error = "no judge verdict matched a real finding"
            logger.warning("%s; keeping reviewer scores", outcome.llm_error)
            return list(findings)

        outcome.used_llm = True
        kept: list[Finding] = []
        for finding in findings:
            verdict = verdicts.get(finding.fingerprint())
            if verdict is None:
                # Not judged: keep it as the reviewer scored it rather than
                # dropping it on the model's silence.
                kept.append(finding)
                continue
            if verdict.reason:
                outcome.reasons[finding.fingerprint()] = verdict.reason
            if verdict.verdict == "drop":
                outcome.dropped_by_judge += 1
                logger.debug("judge dropped %s:%s (%s)", finding.file,
                             finding.line_start, verdict.reason)
                continue
            update: dict[str, object] = {}
            if verdict.confidence is not None:
                update["confidence"] = verdict.confidence
            if verdict.severity is not None:
                update["severity"] = verdict.severity
            if update:
                outcome.rescored += 1
                finding = finding.model_copy(update=update)
            kept.append(finding)
        return kept

    # ------------------------------------------------------------------ #
    # 3. Filter
    # ------------------------------------------------------------------ #

    def _filter(self, findings: Sequence[Finding],
                outcome: JudgeOutcome) -> list[Finding]:
        kept: list[Finding] = []
        for finding in findings:
            above_threshold = finding.confidence >= self.config.min_confidence
            # A borderline high-severity finding is still worth a human glance:
            # missing a crash costs more than one extra comment.
            high_severity_exception = (
                finding.severity == "high"
                and finding.confidence >= self.config.high_severity_floor
            )
            if above_threshold or high_severity_exception:
                kept.append(finding)
            else:
                outcome.dropped_low_confidence += 1
        return kept
