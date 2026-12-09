"""Reviewer tests: JSON recovery, the repair retry, and diff-grounded validation."""

from __future__ import annotations

import json

import pytest

from reviewer.llm import FakeLLMClient
from reviewer.models import ChangedFile, Chunk, Hunk
from reviewer.reviewer import (
    PromptNotFoundError,
    Reviewer,
    extract_json,
    findings_from_payload,
    load_prompt,
)


def make_chunk(*, filename: str = "app/cache.py", start: int = 10) -> Chunk:
    """A chunk whose added lines are start+1 .. start+3."""
    hunk = Hunk(old_start=start, old_count=1, new_start=start, new_count=4,
                lines=(" context", "+added one", "+added two", "+added three"))
    file = ChangedFile(filename=filename, additions=3, hunks=(hunk,))
    return Chunk(file=file, hunks=(hunk,))


def finding_json(line: int = 11, **overrides: object) -> str:
    payload: dict[str, object] = {
        "file": "app/cache.py", "line_start": line, "line_end": line,
        "severity": "high", "category": "bug",
        "title": "Lock released outside a finally",
        "justification": "`self._lock.acquire()` has no matching finally",
        "suggestion": "use `with self._lock:`", "confidence": 0.9,
    }
    payload.update(overrides)
    return json.dumps({"findings": [payload]})


class TestPromptLoading:
    def test_reviewer_prompt_ships_with_the_package(self) -> None:
        """Assert the rules the brief requires are present, not exact wording.

        Pinning prose would make every prompt edit a test failure, and the
        prompt is meant to be tuned.
        """
        prompt = load_prompt("reviewer")
        assert "JSON only" in prompt
        for category in ("bug", "style", "test", "perf"):
            assert f"`{category}`" in prompt
        for severity in ("high", "medium", "low"):
            assert f"`{severity}`" in prompt
        assert '{"findings": []}' in prompt, "the empty answer must be shown"
        assert "confidence" in prompt

    def test_missing_prompt_is_a_clear_error(self, tmp_path) -> None:
        with pytest.raises(PromptNotFoundError, match="not found"):
            load_prompt("nope", directory=tmp_path)


class TestExtractJSON:
    def test_plain_object(self) -> None:
        assert extract_json('{"findings": []}') == {"findings": []}

    def test_code_fence(self) -> None:
        assert extract_json('```json\n{"findings": []}\n```') == {"findings": []}

    def test_unlabelled_fence(self) -> None:
        assert extract_json('```\n{"findings": []}\n```') == {"findings": []}

    def test_prose_before_and_after(self) -> None:
        text = 'Sure, here is my review:\n{"findings": []}\nHope that helps!'
        assert extract_json(text) == {"findings": []}

    def test_bare_list(self) -> None:
        assert extract_json('[{"severity": "low"}]') == [{"severity": "low"}]

    @pytest.mark.parametrize("text", ["", "   ", "I cannot review this file.", None])
    def test_unrecoverable_returns_none(self, text: str | None) -> None:
        assert extract_json(text) is None

    def test_truncated_json_is_unrecoverable(self) -> None:
        assert extract_json('{"findings": [{"file": "a.py",') is None


class TestFindingsFromPayload:
    def test_standard_key(self) -> None:
        assert findings_from_payload({"findings": [{"a": 1}]}) == [{"a": 1}]

    @pytest.mark.parametrize("key", ["issues", "comments", "results", "review"])
    def test_alternative_keys(self, key: str) -> None:
        assert findings_from_payload({key: [{"a": 1}]}) == [{"a": 1}]

    def test_empty_object_means_nothing_to_report(self) -> None:
        assert findings_from_payload({}) == []

    def test_single_bare_finding(self) -> None:
        payload = {"severity": "low", "category": "style", "title": "t"}
        assert findings_from_payload(payload) == [payload]

    def test_unknown_shape_requests_a_repair(self) -> None:
        assert findings_from_payload({"summary": "all good"}) is None

    def test_non_dict_entries_are_dropped(self) -> None:
        assert findings_from_payload({"findings": [{"a": 1}, "garbage", None]}) == [{"a": 1}]


class TestReviewHappyPath:
    async def test_valid_finding_is_returned(self) -> None:
        client = FakeLLMClient(default=finding_json(11))
        task = await Reviewer(client).review(make_chunk())
        assert task.ok
        assert len(task.findings) == 1
        assert task.findings[0].severity == "high"
        assert task.findings[0].line_span == (11, 11)
        assert task.attempts == 1 and not task.repaired

    async def test_empty_findings_is_a_success_not_a_failure(self) -> None:
        """A clean diff must not look like a parse error."""
        client = FakeLLMClient(default='{"findings": []}')
        task = await Reviewer(client).review(make_chunk())
        assert task.ok
        assert task.findings == []
        assert not task.repaired and not task.dropped_invalid_json

    async def test_reviewer_role_is_stamped_on_findings(self) -> None:
        client = FakeLLMClient(default=finding_json(11))
        task = await Reviewer(client, role="correctness").review(make_chunk())
        assert task.findings[0].reviewer == "correctness"

    async def test_token_usage_is_recorded(self) -> None:
        client = FakeLLMClient(default=finding_json(11))
        task = await Reviewer(client).review(make_chunk())
        assert task.prompt_tokens > 0
        assert task.completion_tokens > 0


class TestRepairRetry:
    async def test_prose_answer_triggers_one_repair_then_succeeds(self) -> None:
        client = FakeLLMClient(
            default="I think this code looks fine overall.",
            responses={"not valid JSON": '{"findings": []}'},
        )
        task = await Reviewer(client).review(make_chunk())
        assert task.ok
        assert task.repaired
        assert task.attempts == 2
        assert not task.dropped_invalid_json

    async def test_second_failure_drops_the_chunk_with_an_error(self) -> None:
        """The brief allows exactly one repair; then drop and log."""
        client = FakeLLMClient(default="still not json")
        task = await Reviewer(client).review(make_chunk())
        assert not task.ok
        assert task.dropped_invalid_json
        assert task.attempts == 2
        assert "valid JSON" in (task.error or "")

    async def test_repair_is_not_attempted_when_the_first_answer_parses(self) -> None:
        client = FakeLLMClient(default=finding_json(12))
        task = await Reviewer(client).review(make_chunk())
        assert task.attempts == 1
        assert len(client.prompts) == 1


class TestDiffGroundedValidation:
    async def test_finding_outside_the_diff_is_dropped(self) -> None:
        """The largest source of false positives: invented line numbers."""
        client = FakeLLMClient(default=finding_json(9999))
        task = await Reviewer(client).review(make_chunk())
        assert task.ok
        assert task.findings == []
        assert task.rejected_findings == 1

    async def test_near_miss_is_snapped_to_a_changed_line(self) -> None:
        client = FakeLLMClient(default=finding_json(14))  # touched: 11, 12, 13
        task = await Reviewer(client).review(make_chunk())
        assert len(task.findings) == 1
        assert task.findings[0].line_span == (13, 13)

    async def test_far_miss_is_not_snapped(self) -> None:
        client = FakeLLMClient(default=finding_json(40))
        task = await Reviewer(client).review(make_chunk())
        assert task.findings == []
        assert task.rejected_findings == 1

    async def test_file_level_finding_without_lines_is_kept(self) -> None:
        client = FakeLLMClient(default=finding_json(11, line_start=None, line_end=None))
        task = await Reviewer(client).review(make_chunk())
        assert len(task.findings) == 1
        assert task.findings[0].line_span is None

    async def test_wrong_filename_is_rewritten_to_the_reviewed_file(self) -> None:
        client = FakeLLMClient(default=finding_json(11, file="some/other.py"))
        task = await Reviewer(client).review(make_chunk())
        assert task.findings[0].file == "app/cache.py"

    async def test_malformed_finding_is_rejected_but_siblings_survive(self) -> None:
        payload = {"findings": [
            {"file": "app/cache.py", "line_start": 11, "severity": "nonsense",
             "category": "bug", "title": "bad", "justification": "j",
             "confidence": 0.9},
            {"file": "app/cache.py", "line_start": 12, "line_end": 12,
             "severity": "low", "category": "style", "title": "good",
             "justification": "j", "confidence": 0.7},
        ]}
        client = FakeLLMClient(default=json.dumps(payload))
        task = await Reviewer(client).review(make_chunk())
        assert [f.title for f in task.findings] == ["good"]
        assert task.rejected_findings == 1

    async def test_missing_file_field_defaults_to_the_chunk(self) -> None:
        payload = {"findings": [{"line_start": 11, "line_end": 11, "severity": "low",
                                 "category": "style", "title": "t",
                                 "justification": "j", "confidence": 0.5}]}
        client = FakeLLMClient(default=json.dumps(payload))
        task = await Reviewer(client).review(make_chunk())
        assert task.findings[0].file == "app/cache.py"


class TestFailureContainment:
    async def test_transport_failure_is_captured_not_raised(self) -> None:
        client = FakeLLMClient(fail_times=99, max_retries=1)
        task = await Reviewer(client).review(make_chunk())
        assert not task.ok
        assert "simulated" in (task.error or "")
        assert task.findings == []

    async def test_latency_is_always_recorded(self) -> None:
        client = FakeLLMClient(fail_times=99, max_retries=0)
        task = await Reviewer(client).review(make_chunk())
        assert task.latency_s >= 0.0


class TestPromptComposition:
    def test_missing_test_rule_is_announced_when_no_test_changed(self) -> None:
        reviewer = Reviewer(FakeLLMClient())
        message = reviewer.build_user_message(make_chunk(), pr_touches_tests=False)
        assert "changes no test file at all" in message

    def test_rule_is_narrowed_when_tests_did_change(self) -> None:
        reviewer = Reviewer(FakeLLMClient())
        message = reviewer.build_user_message(make_chunk(), pr_touches_tests=True)
        assert "does change test files elsewhere" in message

    def test_diff_carries_real_line_numbers(self) -> None:
        reviewer = Reviewer(FakeLLMClient())
        message = reviewer.build_user_message(make_chunk())
        assert "11 + added one" in message

    def test_extra_context_is_included(self) -> None:
        reviewer = Reviewer(FakeLLMClient())
        message = reviewer.build_user_message(make_chunk(), extra_context="full file here")
        assert "full file here" in message
