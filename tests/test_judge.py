"""Judge tests: merging, bounded LLM re-scoring, filtering, ordering."""

from __future__ import annotations

import json

import pytest

from reviewer.judge import Judge, JudgeConfig, normalise_text, similarity
from reviewer.llm import FakeLLMClient
from reviewer.models import ChangedFile, Chunk, Finding, Hunk

LOCK_A = "`self._lock.acquire()` has no matching finally"
LOCK_B = "self._lock.acquire() lacks a finally block"


def finding(file: str = "a.py", line: int = 14, severity: str = "high",
            category: str = "bug", title: str = "Lock never released",
            justification: str = LOCK_A, confidence: float = 0.9,
            reviewer: str = "r1") -> Finding:
    return Finding(file=file, line_start=line, line_end=line, severity=severity,
                   category=category, title=title, justification=justification,
                   confidence=confidence, reviewer=reviewer)


def chunk_for(file: str = "a.py", start: int = 13) -> Chunk:
    hunk = Hunk(old_start=start, old_count=1, new_start=start, new_count=4,
                lines=(" ctx", "+    self._lock.acquire()", "+    self._store[k] = v",
                       "+    self._lock.release()"))
    return Chunk(file=ChangedFile(filename=file, additions=3, hunks=(hunk,)),
                 hunks=(hunk,))


def verdicts(*items: dict) -> str:
    return json.dumps({"verdicts": list(items)})


class TestSimilarity:
    def test_normalisation_strips_code_punctuation(self) -> None:
        assert normalise_text("`self._lock.acquire()`") == "self _lock acquire"

    def test_paraphrase_scores_high(self) -> None:
        assert similarity(LOCK_A, LOCK_B) > 0.6

    def test_unrelated_text_scores_low(self) -> None:
        assert similarity(LOCK_A, "print() left in library code") < 0.5

    def test_identical_is_one(self) -> None:
        assert similarity(LOCK_A, LOCK_A) == 1.0

    @pytest.mark.parametrize(("left", "right"), [("", "x"), ("x", ""), ("", "")])
    def test_empty_is_zero(self, left: str, right: str) -> None:
        assert similarity(left, right) == 0.0


class TestMerging:
    async def test_paraphrased_duplicate_is_merged(self) -> None:
        candidates = [
            finding(line=14, severity="high", confidence=0.9, reviewer="r1"),
            finding(line=15, severity="medium", justification=LOCK_B,
                    title="Lock not released", confidence=0.7, reviewer="r2"),
        ]
        outcome = await Judge(config=JudgeConfig(rescore_with_llm=False)).judge(candidates)
        assert outcome.merged_groups == 1
        assert outcome.after_merge == 1
        assert len(outcome.findings) == 1

    async def test_merged_finding_keeps_the_highest_severity(self) -> None:
        candidates = [
            finding(line=14, severity="low", confidence=0.95, reviewer="r1"),
            finding(line=14, severity="high", justification=LOCK_B, confidence=0.7,
                    reviewer="r2"),
        ]
        outcome = await Judge(config=JudgeConfig(rescore_with_llm=False)).judge(candidates)
        assert outcome.findings[0].severity == "high"

    async def test_merge_records_the_other_reviewers(self) -> None:
        candidates = [
            finding(reviewer="r1"),
            finding(line=15, justification=LOCK_B, reviewer="r2"),
        ]
        outcome = await Judge(config=JudgeConfig(rescore_with_llm=False)).judge(candidates)
        assert outcome.findings[0].agreed_by == ("r2",)

    async def test_merge_inherits_a_missing_suggestion(self) -> None:
        a = finding(confidence=0.95)
        b = finding(line=15, justification=LOCK_B, confidence=0.7).model_copy(
            update={"suggestion": "use `with self._lock:`"})
        outcome = await Judge(config=JudgeConfig(rescore_with_llm=False)).judge([a, b])
        assert outcome.findings[0].suggestion == "use `with self._lock:`"

    async def test_distant_lines_are_not_merged(self) -> None:
        candidates = [finding(line=14), finding(line=90)]
        outcome = await Judge(config=JudgeConfig(rescore_with_llm=False)).judge(candidates)
        assert outcome.after_merge == 2

    async def test_different_files_are_not_merged(self) -> None:
        candidates = [finding(file="a.py"), finding(file="b.py")]
        outcome = await Judge(config=JudgeConfig(rescore_with_llm=False)).judge(candidates)
        assert outcome.after_merge == 2

    async def test_same_line_different_problems_are_not_merged(self) -> None:
        """Overlapping lines alone must not merge two unrelated findings."""
        candidates = [
            finding(line=14, category="bug", title="Lock never released",
                    justification=LOCK_A),
            finding(line=14, category="style", title="Leftover debug print",
                    justification="print() left in library code"),
        ]
        outcome = await Judge(config=JudgeConfig(rescore_with_llm=False)).judge(candidates)
        assert outcome.after_merge == 2

    async def test_grouping_compares_against_the_representative(self) -> None:
        """A must not pull in C just because B matched both."""
        candidates = [
            finding(line=14, justification="lock acquired with no finally clause"),
            finding(line=15, justification="lock acquired with no finally clause here"),
            finding(line=16, category="perf", title="Dict rebuilt in a loop",
                    justification="this loop rebuilds the dict on every iteration"),
        ]
        outcome = await Judge(config=JudgeConfig(rescore_with_llm=False)).judge(candidates)
        assert outcome.after_merge == 2

    async def test_identical_generic_title_does_not_merge_different_defects(self) -> None:
        """The title corroborates; it can never carry a merge on its own."""
        candidates = [
            finding(line=14, category="test", title="Missing test",
                    justification="new function parse_rule has no test"),
            finding(line=15, category="test", title="Missing test",
                    justification="the retry branch in fetch_all is never exercised"),
        ]
        outcome = await Judge(config=JudgeConfig(rescore_with_llm=False)).judge(candidates)
        assert outcome.after_merge == 2, "generic titles must not collapse two findings"


class TestFiltering:
    async def test_below_threshold_is_dropped(self) -> None:
        candidates = [finding(confidence=0.4, severity="low", category="style")]
        outcome = await Judge(config=JudgeConfig(rescore_with_llm=False)).judge(candidates)
        assert outcome.findings == []
        assert outcome.dropped_low_confidence == 1

    async def test_default_threshold_is_the_brief_default(self) -> None:
        assert JudgeConfig().min_confidence == 0.6

    async def test_borderline_high_severity_survives(self) -> None:
        """Missing a crash costs more than one borderline comment."""
        candidates = [finding(confidence=0.5, severity="high")]
        outcome = await Judge(config=JudgeConfig(rescore_with_llm=False)).judge(candidates)
        assert len(outcome.findings) == 1

    async def test_very_low_high_severity_is_still_dropped(self) -> None:
        candidates = [finding(confidence=0.2, severity="high")]
        outcome = await Judge(config=JudgeConfig(rescore_with_llm=False)).judge(candidates)
        assert outcome.findings == []

    async def test_cap_is_enforced(self) -> None:
        candidates = [
            finding(line=10 + i * 20, justification=f"problem number {i} here")
            for i in range(10)
        ]
        outcome = await Judge(config=JudgeConfig(
            rescore_with_llm=False, max_findings=3)).judge(candidates)
        assert len(outcome.findings) == 3
        assert outcome.dropped_over_cap == 7

    async def test_empty_input(self) -> None:
        outcome = await Judge(config=JudgeConfig(rescore_with_llm=False)).judge([])
        assert outcome.findings == []
        assert outcome.raw_count == 0


class TestOrdering:
    async def test_severity_then_confidence(self) -> None:
        candidates = [
            finding(line=10, severity="low", confidence=0.99, title="low certain",
                    justification="unrelated style issue alpha"),
            finding(line=40, severity="high", confidence=0.7, title="high unsure",
                    justification="unrelated crash issue beta"),
            finding(line=70, severity="high", confidence=0.95, title="high certain",
                    justification="unrelated crash issue gamma"),
        ]
        outcome = await Judge(config=JudgeConfig(rescore_with_llm=False)).judge(candidates)
        assert [f.title for f in outcome.findings] == [
            "high certain", "high unsure", "low certain"]


class TestLLMRescoring:
    async def test_confidence_is_replaced_by_the_judge(self) -> None:
        candidate = finding(confidence=0.95)
        reply = verdicts({"id": candidate.fingerprint(), "verdict": "keep",
                          "confidence": 0.65, "reason": "arguable"})
        outcome = await Judge(FakeLLMClient(default=reply)).judge(
            [candidate], chunks=[chunk_for()])
        assert outcome.used_llm is True
        assert outcome.rescored == 1
        assert outcome.findings[0].confidence == pytest.approx(0.65)

    async def test_judge_can_drop_a_confident_finding(self) -> None:
        candidate = finding(confidence=0.99)
        reply = verdicts({"id": candidate.fingerprint(), "verdict": "drop",
                          "confidence": 0.1, "reason": "not shown by the diff"})
        outcome = await Judge(FakeLLMClient(default=reply)).judge([candidate])
        assert outcome.findings == []
        assert outcome.dropped_by_judge == 1

    async def test_judge_can_lower_severity(self) -> None:
        candidate = finding(severity="high", confidence=0.9)
        reply = verdicts({"id": candidate.fingerprint(), "verdict": "keep",
                          "confidence": 0.9, "severity": "low"})
        outcome = await Judge(FakeLLMClient(default=reply)).judge([candidate])
        assert outcome.findings[0].severity == "low"

    async def test_reasons_are_recorded(self) -> None:
        candidate = finding()
        reply = verdicts({"id": candidate.fingerprint(), "verdict": "keep",
                          "confidence": 0.9, "reason": "acquire without finally"})
        outcome = await Judge(FakeLLMClient(default=reply)).judge([candidate])
        assert "acquire without finally" in outcome.reasons.values()

    async def test_invented_id_is_ignored(self) -> None:
        """The judge may not add findings."""
        candidate = finding()
        reply = verdicts(
            {"id": candidate.fingerprint(), "verdict": "keep", "confidence": 0.8},
            {"id": "deadbeefcafe", "verdict": "keep", "confidence": 0.99},
        )
        outcome = await Judge(FakeLLMClient(default=reply)).judge([candidate])
        assert len(outcome.findings) == 1

    async def test_duplicate_verdict_takes_the_first(self) -> None:
        candidate = finding()
        reply = verdicts(
            {"id": candidate.fingerprint(), "verdict": "keep", "confidence": 0.8},
            {"id": candidate.fingerprint(), "verdict": "drop", "confidence": 0.1},
        )
        outcome = await Judge(FakeLLMClient(default=reply)).judge([candidate])
        assert len(outcome.findings) == 1
        assert outcome.findings[0].confidence == pytest.approx(0.8)

    async def test_unjudged_finding_keeps_its_reviewer_score(self) -> None:
        """Model silence must not delete a finding."""
        a, b = finding(line=14), finding(line=80, justification="a different problem")
        reply = verdicts({"id": a.fingerprint(), "verdict": "keep", "confidence": 0.9})
        outcome = await Judge(FakeLLMClient(default=reply)).judge([a, b])
        assert len(outcome.findings) == 2

    async def test_unparseable_reply_keeps_reviewer_scores(self) -> None:
        outcome = await Judge(FakeLLMClient(default="I am not sure")).judge([finding()])
        assert outcome.used_llm is False
        assert outcome.llm_error is not None
        assert len(outcome.findings) == 1

    async def test_transport_failure_keeps_reviewer_scores(self) -> None:
        client = FakeLLMClient(fail_times=99, max_retries=0)
        outcome = await Judge(client).judge([finding()])
        assert outcome.used_llm is False
        assert "simulated" in (outcome.llm_error or "")
        assert len(outcome.findings) == 1

    async def test_judge_cannot_rewrite_the_title_or_file(self) -> None:
        candidate = finding()
        reply = verdicts({"id": candidate.fingerprint(), "verdict": "keep",
                          "confidence": 0.9, "title": "rewritten!",
                          "file": "elsewhere.py", "line_start": 999})
        outcome = await Judge(FakeLLMClient(default=reply)).judge([candidate])
        assert outcome.findings[0].title == candidate.title
        assert outcome.findings[0].file == "a.py"
        assert outcome.findings[0].line_span == (14, 14)

    async def test_diff_evidence_is_included_in_the_prompt(self) -> None:
        client = FakeLLMClient(default=verdicts())
        await Judge(client).judge([finding()], chunks=[chunk_for()])
        assert "self._lock.acquire()" in client.prompts[0]
        assert "diff evidence" in client.prompts[0]

    async def test_missing_evidence_is_stated_not_faked(self) -> None:
        client = FakeLLMClient(default=verdicts())
        await Judge(client).judge([finding()], chunks=[])
        assert "(diff lines unavailable)" in client.prompts[0]

    async def test_rescoring_can_be_disabled(self) -> None:
        client = FakeLLMClient(default=verdicts())
        outcome = await Judge(client, config=JudgeConfig(
            rescore_with_llm=False)).judge([finding()])
        assert outcome.used_llm is False
        assert client.prompts == []
