"""Fake-client behaviour that the offline demo and the benchmarks rely on."""

from __future__ import annotations

import json

import pytest

from reviewer.llm import (
    FakeLLMClient,
    LLMError,
    RoundRobinClient,
    _chunk_ids_in,
    _finding_ids_in,
    build_client,
    build_provider_name,
    endpoints_from_env,
)


class TestFakeScripting:
    async def test_scripted_reply_wins(self) -> None:
        client = FakeLLMClient(responses={"cache.py": '{"findings": [1]}'})
        response = await client.complete([{"role": "user", "content": "File: cache.py"}])
        assert response.text == '{"findings": [1]}'

    async def test_explicit_default_is_never_overridden(self) -> None:
        """A test that scripts an answer must get exactly that answer."""
        client = FakeLLMClient(default="not json at all")
        response = await client.complete(
            [{"role": "user", "content": "Judge these 2 candidate findings."}])
        assert response.text == "not json at all"

    async def test_planner_prompt_gets_a_plan_shaped_answer(self) -> None:
        prompt = ("Chunks to plan (2):\n"
                  "- app/a.py#1/1 | modified | python | +2/-0 | ~10 tokens\n"
                  "- app/b.py#1/2 | added | python | +9/-0 | ~40 tokens\n")
        client = FakeLLMClient()
        response = await client.complete([{"role": "user", "content": prompt}])
        plan = json.loads(response.text)["plan"]
        assert [p["chunk_id"] for p in plan] == ["app/a.py#1/1", "app/b.py#1/2"]
        assert all(p["review"] for p in plan)

    async def test_judge_prompt_gets_a_verdict_shaped_answer(self) -> None:
        prompt = ("Judge these 1 candidate findings.\n\n"
                  "id: abc123def456\nfile: a.py\n")
        client = FakeLLMClient()
        response = await client.complete([{"role": "user", "content": prompt}])
        verdicts = json.loads(response.text)["verdicts"]
        assert verdicts == [{"id": "abc123def456", "verdict": "keep",
                             "reason": "offline fake judge"}]

    async def test_fake_judge_never_invents_a_verdict(self) -> None:
        client = FakeLLMClient()
        response = await client.complete(
            [{"role": "user", "content": "Judge these 0 candidate findings.\n"}])
        assert json.loads(response.text)["verdicts"] == []

    async def test_ordinary_prompt_still_gets_the_stock_default(self) -> None:
        client = FakeLLMClient()
        response = await client.complete([{"role": "user", "content": "File: a.py"}])
        assert json.loads(response.text) == {"findings": []}


class TestIDExtraction:
    def test_chunk_ids(self) -> None:
        listing = "- src/a.py#1/2 | modified | python | +1/-0 | ~5 tokens\nnoise\n"
        assert _chunk_ids_in(listing) == ["src/a.py#1/2"]

    def test_finding_ids(self) -> None:
        assert _finding_ids_in("id: deadbeef1234\nid: cafe5678abcd\n") == [
            "deadbeef1234", "cafe5678abcd"]

    def test_no_matches(self) -> None:
        assert _chunk_ids_in("nothing here") == []
        assert _finding_ids_in("nothing here") == []


class TestRetriesAndFailures:
    async def test_retries_then_succeeds(self) -> None:
        client = FakeLLMClient(fail_times=2)
        response = await client.complete([{"role": "user", "content": "x"}])
        assert response.attempts == 3
        assert client.usage.retries == 2

    async def test_exhausted_budget_raises(self) -> None:
        client = FakeLLMClient(fail_times=99, max_retries=1)
        with pytest.raises(LLMError):
            await client.complete([{"role": "user", "content": "x"}])
        assert client.usage.failures == 1


class TestCaching:
    async def test_second_identical_call_is_served_from_disk(self, tmp_cache) -> None:
        client = FakeLLMClient(cache=tmp_cache)
        await client.complete([{"role": "user", "content": "same"}])
        second = await client.complete([{"role": "user", "content": "same"}])
        assert second.from_cache is True
        assert len(client.prompts) == 1, "the model must not be called twice"

    async def test_different_prompt_is_a_different_entry(self, tmp_cache) -> None:
        client = FakeLLMClient(cache=tmp_cache)
        await client.complete([{"role": "user", "content": "a"}])
        second = await client.complete([{"role": "user", "content": "b"}])
        assert second.from_cache is False

    async def test_scripts_do_not_collide_in_a_shared_cache(self, tmp_cache) -> None:
        """Two fakes with different scripts must not read each other's entries."""
        first = FakeLLMClient(cache=tmp_cache, responses={"x": "reply-one"})
        second = FakeLLMClient(cache=tmp_cache, responses={"x": "reply-two"})
        await first.complete([{"role": "user", "content": "x"}])
        got = await second.complete([{"role": "user", "content": "x"}])
        assert got.text == "reply-two"


class TestRoundRobin:
    async def test_calls_are_spread_evenly(self) -> None:
        clients = [FakeLLMClient(model=f"m{i}") for i in range(3)]
        rr = RoundRobinClient(clients)
        for _ in range(7):
            await rr.complete([{"role": "user", "content": "q"}])
        assert rr.per_endpoint_calls == [3, 2, 2]

    def test_requires_at_least_one_client(self) -> None:
        with pytest.raises(ValueError, match="at least one"):
            RoundRobinClient([])


class TestProviderResolution:
    def test_defaults_to_fake_without_credentials(self, monkeypatch) -> None:
        for var in ("REVIEWER_PROVIDER", "REVIEWER_ENDPOINTS", "REVIEWER_BASE_URL",
                    "ANTHROPIC_API_KEY", "OPENAI_API_KEY"):
            monkeypatch.delenv(var, raising=False)
        assert build_provider_name() == "fake"
        assert isinstance(build_client(), FakeLLMClient)

    def test_endpoints_select_the_course_provider(self, monkeypatch) -> None:
        monkeypatch.delenv("REVIEWER_PROVIDER", raising=False)
        monkeypatch.setenv("REVIEWER_ENDPOINTS", "http://a:8000, http://b:8000")
        assert endpoints_from_env() == ["http://a:8000", "http://b:8000"]
        assert build_provider_name() == "course"
        client = build_client()
        assert isinstance(client, RoundRobinClient)
        assert len(client.clients) == 2

    def test_single_endpoint_is_not_wrapped(self, monkeypatch) -> None:
        monkeypatch.delenv("REVIEWER_PROVIDER", raising=False)
        monkeypatch.setenv("REVIEWER_ENDPOINTS", "http://only:8000")
        assert not isinstance(build_client(), RoundRobinClient)

    def test_anthropic_key_selects_anthropic(self, monkeypatch) -> None:
        for var in ("REVIEWER_PROVIDER", "REVIEWER_ENDPOINTS", "REVIEWER_BASE_URL"):
            monkeypatch.delenv(var, raising=False)
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
        assert build_provider_name() == "anthropic"

    def test_explicit_provider_overrides_the_environment(self, monkeypatch) -> None:
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-test")
        monkeypatch.setenv("REVIEWER_PROVIDER", "fake")
        assert build_provider_name() == "fake"

    def test_course_provider_without_endpoints_is_an_error(self, monkeypatch) -> None:
        for var in ("REVIEWER_ENDPOINTS", "REVIEWER_BASE_URL"):
            monkeypatch.delenv(var, raising=False)
        with pytest.raises(LLMError, match="REVIEWER_ENDPOINTS"):
            build_client(provider="course")

    def test_unknown_provider_is_rejected(self) -> None:
        with pytest.raises(LLMError, match="unknown provider"):
            build_client(provider="llamazord")
