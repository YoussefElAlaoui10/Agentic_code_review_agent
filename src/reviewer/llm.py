"""LLM transport behind one small async interface.

`LLMClient.complete()` is all the reviewer and the judge know about. Four
implementations:

* `AnthropicClient`      -- /v1/messages
* `OpenAICompatClient`   -- /v1/chat/completions (OpenAI, vLLM, Ollama, the
                            course's Gemma endpoints, most gateways)
* `RoundRobinClient`     -- spreads calls over several endpoints, so N parallel
                            reviewers hit N servers instead of queueing on one
* `FakeLLMClient`        -- deterministic, offline, scripted; used by the tests
                            and usable for a demo with no credentials

Cross-cutting behaviour lives in `LLMClient` so every implementation gets it:
disk caching (keyed by the logical request, never the API key), retries with
exponential backoff and jitter, `Retry-After` on 429, and per-call timeouts.

Secrets: API keys are read from the environment, are never part of a cache key,
and are never written to a log or an exception message.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
import time
from abc import ABC, abstractmethod
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

import httpx

from .cache import DiskCache, cache_key

logger = logging.getLogger(__name__)

DEFAULT_ANTHROPIC_MODEL = "claude-sonnet-5-5"
DEFAULT_OPENAI_MODEL = "gpt-4o-mini"
DEFAULT_COURSE_MODEL = "gemma-4-26b-a4b"
ANTHROPIC_VERSION = "2023-06-01"

MAX_RETRIES = 4
BACKOFF_BASE = 0.6
BACKOFF_CAP = 20.0


class LLMError(RuntimeError):
    """A call failed after retries. The message never contains a credential."""


class LLMTimeoutError(LLMError):
    """The call exceeded its per-request timeout."""


@dataclass(slots=True)
class LLMResponse:
    text: str = ""
    model: str = ""
    endpoint: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_s: float = 0.0
    attempts: int = 1
    from_cache: bool = False


@dataclass(slots=True)
class LLMUsage:
    """Per-client counters, aggregated into ReviewStats."""

    calls: int = 0
    cache_hits: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    retries: int = 0
    failures: int = 0

    def record(self, response: LLMResponse) -> None:
        self.calls += 1
        if response.from_cache:
            self.cache_hits += 1
        self.prompt_tokens += response.prompt_tokens
        self.completion_tokens += response.completion_tokens
        self.retries += max(0, response.attempts - 1)


def _redact(text: str, *secrets: str) -> str:
    """Strip any credential that might appear in a provider's error body."""
    out = text
    for secret in secrets:
        if secret and len(secret) > 6:
            out = out.replace(secret, "***redacted***")
    return re.sub(r"(sk-|gho_|ghp_)[A-Za-z0-9_-]{8,}", r"\1***redacted***", out)


class LLMClient(ABC):
    """Async chat interface with caching, retries and backoff built in."""

    name: str = "llm"
    model: str = ""

    def __init__(
        self,
        *,
        model: str,
        name: str,
        cache: DiskCache | None = None,
        timeout: float = 120.0,
        max_retries: int = MAX_RETRIES,
    ) -> None:
        self.model = model
        self.name = name
        self.cache = cache or DiskCache(enabled=False)
        self.timeout = timeout
        self.max_retries = max_retries
        self.usage = LLMUsage()

    # -- subclass contract -------------------------------------------------- #

    @abstractmethod
    async def _send(self, system: str, messages: Sequence[dict[str, str]],
                    temperature: float, max_tokens: int) -> LLMResponse:
        """Perform one HTTP call. Raise `_RetryableError` to request a retry."""

    def _cache_identity(self) -> dict[str, Any]:
        """What distinguishes this client for caching. Never include a key."""
        return {"provider": type(self).__name__, "model": self.model}

    # -- public API --------------------------------------------------------- #

    async def complete(
        self,
        messages: Sequence[dict[str, str]],
        *,
        system: str = "",
        temperature: float = 0.0,
        max_tokens: int = 2000,
    ) -> LLMResponse:
        """Cached, retried completion. Raises `LLMError` only when unrecoverable."""
        key = cache_key("llm", {
            **self._cache_identity(),
            "system": system,
            "messages": list(messages),
            "temperature": temperature,
            "max_tokens": max_tokens,
        })
        cached = self.cache.get(key)
        if isinstance(cached, dict) and "text" in cached:
            response = LLMResponse(
                text=cached["text"], model=cached.get("model", self.model),
                endpoint=cached.get("endpoint", self.name),
                prompt_tokens=cached.get("prompt_tokens", 0),
                completion_tokens=cached.get("completion_tokens", 0),
                from_cache=True,
            )
            self.usage.record(response)
            return response

        started = time.perf_counter()
        last_error: Exception | None = None

        for attempt in range(1, self.max_retries + 2):
            try:
                response = await asyncio.wait_for(
                    self._send(system, messages, temperature, max_tokens),
                    timeout=self.timeout,
                )
            except TimeoutError:
                last_error = LLMTimeoutError(
                    f"{self.name}: no answer within {self.timeout:.0f}s")
                if attempt > self.max_retries:
                    break
                await self._sleep_before_retry(attempt, None)
                continue
            except _RetryableError as exc:
                last_error = LLMError(f"{self.name}: {exc.reason}")
                if attempt > self.max_retries:
                    break
                await self._sleep_before_retry(attempt, exc.retry_after)
                continue
            except LLMError as exc:
                self.usage.failures += 1
                raise exc
            except httpx.HTTPError as exc:
                last_error = LLMError(f"{self.name}: {type(exc).__name__}")
                if attempt > self.max_retries:
                    break
                await self._sleep_before_retry(attempt, None)
                continue

            response.attempts = attempt
            response.latency_s = time.perf_counter() - started
            self.cache.set(key, {
                "text": response.text, "model": response.model,
                "endpoint": response.endpoint,
                "prompt_tokens": response.prompt_tokens,
                "completion_tokens": response.completion_tokens,
            })
            self.usage.record(response)
            return response

        self.usage.failures += 1
        raise last_error or LLMError(f"{self.name}: call failed")

    async def _sleep_before_retry(self, attempt: int, retry_after: float | None) -> None:
        """Exponential backoff with jitter, or the server's `Retry-After`.

        The jitter is not cosmetic: reviewers started together would otherwise
        retry in lockstep and rebuild the burst that caused the 429.
        """
        if retry_after is not None:
            delay = min(retry_after, BACKOFF_CAP)
        else:
            delay = min(BACKOFF_CAP, BACKOFF_BASE * (2 ** (attempt - 1)))
            delay *= 0.5 + random.random()
        logger.debug("%s: retry %d in %.2fs", self.name, attempt, delay)
        await asyncio.sleep(delay)

    async def aclose(self) -> None:
        return None

    async def __aenter__(self) -> LLMClient:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()


@dataclass(slots=True)
class _RetryableError(Exception):
    """Internal signal: this failure is worth another attempt."""

    reason: str
    retry_after: float | None = None

    def __str__(self) -> str:
        return self.reason


def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        return None  # HTTP-date form; fall back to exponential backoff


class _HTTPClientBase(LLMClient):
    """Shared httpx plumbing and status-code policy."""

    def __init__(self, *, base_url: str, api_key: str, model: str, name: str,
                 cache: DiskCache | None = None, timeout: float = 120.0,
                 max_retries: int = MAX_RETRIES,
                 client: httpx.AsyncClient | None = None) -> None:
        super().__init__(model=model, name=name, cache=cache, timeout=timeout,
                         max_retries=max_retries)
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._client = client
        self._owns_client = client is None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.timeout)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and self._owns_client:
            await self._client.aclose()
            self._client = None

    def _cache_identity(self) -> dict[str, Any]:
        # The base URL is part of the identity (a different server may answer
        # differently) but the key never is.
        return {"provider": type(self).__name__, "model": self.model,
                "base_url": self.base_url}

    def _check_status(self, response: httpx.Response) -> None:
        """Map HTTP status to retry / fail-fast, without leaking the key."""
        status = response.status_code
        if status < 400:
            return
        body = _redact(response.text[:300], self._api_key)

        if status == 429:
            raise _RetryableError(
                f"rate limited (429): {body}",
                retry_after=_parse_retry_after(response.headers.get("retry-after")),
            )
        if status in (408, 409, 425, 500, 502, 503, 504, 529):
            raise _RetryableError(f"transient {status}: {body}")
        if status in (401, 403):
            # Retrying a bad credential just wastes the whole run.
            raise LLMError(
                f"{self.name}: authentication rejected ({status}). Check the "
                "API key environment variable; its value is never logged."
            )
        if status == 404:
            raise LLMError(
                f"{self.name}: {self.base_url} returned 404. Wrong base URL, or "
                f"the model {self.model!r} is not served here."
            )
        raise LLMError(f"{self.name}: HTTP {status}: {body}")


class AnthropicClient(_HTTPClientBase):
    """Anthropic Messages API."""

    def __init__(self, *, api_key: str | None = None, model: str | None = None,
                 base_url: str = "https://api.anthropic.com", **kwargs: Any) -> None:
        key = api_key if api_key is not None else os.environ.get("ANTHROPIC_API_KEY", "")
        super().__init__(
            base_url=base_url, api_key=key,
            model=model or os.environ.get("REVIEWER_MODEL") or DEFAULT_ANTHROPIC_MODEL,
            name="anthropic", **kwargs,
        )

    async def _send(self, system: str, messages: Sequence[dict[str, str]],
                    temperature: float, max_tokens: int) -> LLMResponse:
        client = await self._get_client()
        payload: dict[str, Any] = {
            "model": self.model,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "messages": [{"role": m["role"], "content": m["content"]} for m in messages],
        }
        if system:
            payload["system"] = system
        headers = {
            "x-api-key": self._api_key,
            "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json",
        }
        response = await client.post(f"{self.base_url}/v1/messages",
                                     json=payload, headers=headers)
        self._check_status(response)
        data = response.json()
        blocks = data.get("content") or []
        text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
        usage = data.get("usage") or {}
        return LLMResponse(
            text=text, model=data.get("model", self.model), endpoint=self.name,
            prompt_tokens=int(usage.get("input_tokens") or 0),
            completion_tokens=int(usage.get("output_tokens") or 0),
        )


class OpenAICompatClient(_HTTPClientBase):
    """Any /v1/chat/completions server: OpenAI, vLLM, Ollama, the course endpoints."""

    def __init__(self, *, base_url: str | None = None, api_key: str | None = None,
                 model: str | None = None, name: str | None = None,
                 **kwargs: Any) -> None:
        url = base_url or os.environ.get("REVIEWER_BASE_URL") or "https://api.openai.com"
        key = api_key if api_key is not None else (
            os.environ.get("OPENAI_API_KEY") or os.environ.get("REVIEWER_API_KEY") or ""
        )
        super().__init__(
            base_url=url, api_key=key,
            model=model or os.environ.get("REVIEWER_MODEL") or DEFAULT_OPENAI_MODEL,
            name=name or "openai-compatible", **kwargs,
        )

    @property
    def _endpoint_url(self) -> str:
        """Accept a bare host, a `/v1` suffix, or the full path."""
        if self.base_url.endswith("/chat/completions"):
            return self.base_url
        if self.base_url.endswith("/v1"):
            return f"{self.base_url}/chat/completions"
        return f"{self.base_url}/v1/chat/completions"

    async def _send(self, system: str, messages: Sequence[dict[str, str]],
                    temperature: float, max_tokens: int) -> LLMResponse:
        client = await self._get_client()
        payload_messages: list[dict[str, str]] = []
        if system:
            payload_messages.append({"role": "system", "content": system})
        payload_messages.extend(
            {"role": m["role"], "content": m["content"]} for m in messages
        )
        payload = {
            "model": self.model,
            "messages": payload_messages,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        headers = {"content-type": "application/json"}
        if self._api_key:
            headers["authorization"] = f"Bearer {self._api_key}"

        response = await client.post(self._endpoint_url, json=payload, headers=headers)
        self._check_status(response)
        data = response.json()
        choices = data.get("choices") or []
        if not choices:
            raise _RetryableError("response contained no choices")
        message = choices[0].get("message") or {}
        usage = data.get("usage") or {}
        return LLMResponse(
            text=message.get("content") or "",
            model=data.get("model", self.model), endpoint=self.name,
            prompt_tokens=int(usage.get("prompt_tokens") or 0),
            completion_tokens=int(usage.get("completion_tokens") or 0),
        )


class RoundRobinClient(LLMClient):
    """Spread calls across several backends.

    With one endpoint, raising reviewer concurrency past that server's batch
    size only grows a queue; distributing over the course's endpoints is what
    converts concurrency into wall-clock speedup. The counter is guarded by a
    lock so two coroutines cannot be handed the same index.
    """

    def __init__(self, clients: Sequence[LLMClient], *, name: str | None = None) -> None:
        if not clients:
            raise ValueError("RoundRobinClient needs at least one client")
        first = clients[0]
        super().__init__(model=first.model, name=name or f"round-robin({len(clients)})",
                         cache=first.cache, timeout=first.timeout)
        self.clients = list(clients)
        self._next = 0
        self._lock = asyncio.Lock()
        self.per_endpoint_calls = [0] * len(self.clients)

    async def _pick(self) -> LLMClient:
        async with self._lock:
            index = self._next
            self._next = (self._next + 1) % len(self.clients)
            self.per_endpoint_calls[index] += 1
            return self.clients[index]

    async def complete(self, messages, *, system="", temperature=0.0,
                       max_tokens=2000) -> LLMResponse:
        """Delegate wholesale: the chosen client owns caching and retries."""
        client = await self._pick()
        response = await client.complete(messages, system=system,
                                         temperature=temperature, max_tokens=max_tokens)
        self.usage.record(response)
        return response

    async def _send(self, system, messages, temperature, max_tokens) -> LLMResponse:
        raise NotImplementedError("RoundRobinClient delegates in complete()")

    async def aclose(self) -> None:
        for client in self.clients:
            await client.aclose()


@dataclass
class FakeLLMClient(LLMClient):
    """Deterministic offline client, for tests and credential-free demos.

    `responses` maps a substring of the prompt to the reply to return, so a test
    can script "this file gets that finding". `default` covers everything else.
    `latency` is a real `await asyncio.sleep`, which lets the milestone-3
    speedup measurement be honest about overlap -- while describing the
    orchestrator, not a model's throughput.
    """

    responses: dict[str, str] = field(default_factory=dict)
    default: str = '{"findings": []}'
    latency: float = 0.0
    jitter: float = 0.0
    fail_times: int = 0
    fail_with: str = "simulated transient failure"
    seed: int = 1234

    def __init__(self, *, responses: dict[str, str] | None = None,
                 default: str = '{"findings": []}', latency: float = 0.0,
                 jitter: float = 0.0, fail_times: int = 0,
                 model: str = "fake-model", cache: DiskCache | None = None,
                 seed: int = 1234, max_retries: int = MAX_RETRIES) -> None:
        super().__init__(model=model, name="fake", cache=cache, timeout=30.0,
                         max_retries=max_retries)
        self.responses = responses or {}
        self.default = default
        self.latency = latency
        self.jitter = jitter
        self.fail_times = fail_times
        self.seed = seed
        self.prompts: list[str] = []


    STOCK_DEFAULT = '{"findings": []}'

    def _scripted_reply(self, haystack: str, prompt: str) -> str:
        """Pick the reply: a scripted match, then a shape-aware stand-in.

        A caller that set `default=` explicitly always wins -- tests script the
        exact answer they want. The shape-aware branch only applies when the
        default was left at its stock findings-shaped value, because the planner
        and the judge expect different shapes and answering them with a findings
        list would log a spurious fallback warning on every offline run.

        Neither branch invents a finding: the fake planner reviews everything,
        and the fake judge keeps exactly what it was given.
        """
        for needle, reply in self.responses.items():
            if needle in haystack:
                return reply

        if self.default != self.STOCK_DEFAULT:
            return self.default

        if "Chunks to plan" in prompt:
            return json.dumps({"plan": [
                {"chunk_id": cid, "review": True, "attach": [],
                 "reason": "offline fake planner: review everything"}
                for cid in _chunk_ids_in(prompt)
            ]})
        if "candidate findings" in prompt:
            return json.dumps({"verdicts": [
                {"id": fid, "verdict": "keep", "reason": "offline fake judge"}
                for fid in _finding_ids_in(prompt)
            ]})
        return self.default

    async def _send(self, system: str, messages: Sequence[dict[str, str]],
                    temperature: float, max_tokens: int) -> LLMResponse:
        prompt = "\n".join(m.get("content", "") for m in messages)
        self.prompts.append(prompt)

        if self.latency or self.jitter:
            rng = random.Random(f"{self.seed}:{len(self.prompts)}")
            await asyncio.sleep(max(0.0, self.latency + rng.uniform(-self.jitter,
                                                                   self.jitter)))
        if self.fail_times > 0:
            self.fail_times -= 1
            raise _RetryableError(self.fail_with)

        haystack = f"{system}\n{prompt}"
        text = self._scripted_reply(haystack, prompt)
        return LLMResponse(text=text, model=self.model, endpoint="fake",
                           prompt_tokens=len(haystack) // 4,
                           completion_tokens=len(text) // 4)

    def _cache_identity(self) -> dict[str, Any]:
        # Scripted replies are part of the identity, otherwise two tests with
        # different scripts would collide in a shared cache.
        return {"provider": "FakeLLMClient", "model": self.model,
                "responses": sorted(self.responses.items()), "default": self.default}


_CHUNK_ID_RE = re.compile(r"^- (\S+#\d+/\d+) \|", re.MULTILINE)
_FINDING_ID_RE = re.compile(r"^id: ([0-9a-f]{6,})$", re.MULTILINE)


def _chunk_ids_in(prompt: str) -> list[str]:
    """Chunk ids as the orchestrator lists them, for the fake planner."""
    return _CHUNK_ID_RE.findall(prompt)


def _finding_ids_in(prompt: str) -> list[str]:
    """Finding fingerprints as the judge lists them, for the fake judge."""
    return _FINDING_ID_RE.findall(prompt)


# --------------------------------------------------------------------------- #
# Construction from the environment
# --------------------------------------------------------------------------- #

def endpoints_from_env() -> list[str]:
    """`REVIEWER_ENDPOINTS` (comma/space separated), else `REVIEWER_BASE_URL`."""
    raw = os.environ.get("REVIEWER_ENDPOINTS", "")
    urls = [u.strip() for u in re.split(r"[,\s]+", raw) if u.strip()]
    if urls:
        return urls
    single = os.environ.get("REVIEWER_BASE_URL", "").strip()
    return [single] if single else []


def describe_provider() -> str:
    """One line for the CLI to print, so the user knows what will be called."""
    provider = build_provider_name()
    if provider == "fake":
        return ("offline fake model (no credentials configured; "
                "set REVIEWER_ENDPOINTS, ANTHROPIC_API_KEY or OPENAI_API_KEY)")
    if provider == "course":
        return f"{len(endpoints_from_env())} OpenAI-compatible endpoint(s)"
    return provider


def build_provider_name() -> str:
    """Resolve which provider will be used, by explicit choice then by what exists."""
    explicit = os.environ.get("REVIEWER_PROVIDER", "").strip().lower()
    if explicit:
        return explicit
    if endpoints_from_env():
        return "course"
    if os.environ.get("ANTHROPIC_API_KEY"):
        return "anthropic"
    if os.environ.get("OPENAI_API_KEY"):
        return "openai"
    return "fake"


def build_client(
    *,
    provider: str | None = None,
    model: str | None = None,
    cache: DiskCache | None = None,
    timeout: float = 120.0,
    fake_latency: float = 0.0,
) -> LLMClient:
    """Pick a transport from the environment.

    Falling back to the fake client rather than raising is deliberate: the demo
    and the test suite must always run, and the CLI prints which transport it
    chose so the choice is never silent.
    """
    chosen = (provider or build_provider_name()).lower()

    if chosen in {"fake", "offline", "mock"}:
        # `fake_latency` lets the benchmark measure the orchestrator against a
        # controlled call cost. It is a real `await`, so the concurrency is
        # measured honestly -- but the resulting speedup describes the
        # orchestrator, not a model's throughput.
        return FakeLLMClient(model=model or "fake-model", cache=cache,
                             latency=fake_latency, jitter=fake_latency / 8)

    if chosen == "anthropic":
        return AnthropicClient(model=model, cache=cache, timeout=timeout)

    if chosen in {"course", "openai-compatible", "vllm", "ollama", "local"}:
        urls = endpoints_from_env()
        if not urls:
            raise LLMError(
                f"provider {chosen!r} needs REVIEWER_ENDPOINTS or REVIEWER_BASE_URL"
            )
        resolved = model or os.environ.get("REVIEWER_MODEL") or DEFAULT_COURSE_MODEL
        clients: list[LLMClient] = [
            OpenAICompatClient(base_url=url, model=resolved, cache=cache,
                               timeout=timeout, name=f"ep{i + 1}")
            for i, url in enumerate(urls)
        ]
        return clients[0] if len(clients) == 1 else RoundRobinClient(clients)

    if chosen == "openai":
        return OpenAICompatClient(model=model, cache=cache, timeout=timeout,
                                  name="openai")

    raise LLMError(
        f"unknown provider {chosen!r}; expected one of: anthropic, openai, "
        "course, fake"
    )
