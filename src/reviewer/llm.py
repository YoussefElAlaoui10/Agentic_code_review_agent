"""Interface LLM minimale (``LLMClient``) et ses implémentations.

- ``AnthropicClient`` : SDK officiel ``anthropic`` (défaut, modèle ``claude-opus-5-5``) ;
- ``OpenAIClient`` : SDK ``openai`` (dépendance optionnelle ``[openai]``) ;
- ``OllamaClient`` : modèle local (Hugging Face via Ollama), gratuit et hors ligne ;
- ``MockLLM`` : réponses scriptées, hors ligne (tests et benchmark de vitesse) ;
- ``CachedLLM`` : enveloppe de cache disque (même modèle + mêmes prompts = même réponse).

Les erreurs sont normalisées pour que la logique de réessai (``call_with_retries``)
reste indépendante du fournisseur. Les clés d'API ne sont lues que depuis
l'environnement et ne sont jamais journalisées.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Literal, Protocol, TypedDict, cast

from .cache import DiskCache, cache_key, default_cache_root
from .fetch import backoff_delay

log = logging.getLogger(__name__)

DEFAULT_ANTHROPIC_MODEL = "claude-opus-5-5"
DEFAULT_OPENAI_MODEL = "gpt-4.1"
DEFAULT_OLLAMA_MODEL = "qwen3.5:9b"


# Schéma JSON attendu pour la réponse en cours (reviewer ou juge). Les clients qui savent
# contraindre leur sortie sur un schéma (Ollama) s'en servent ; les autres l'ignorent.
# Une variable de contexte évite d'élargir l'interface LLMClient : chaque tâche asyncio
# a sa propre valeur.
RESPONSE_SCHEMA: ContextVar[dict[str, Any] | None] = ContextVar("response_schema", default=None)


@contextlib.contextmanager
def response_schema(schema: dict[str, Any]) -> Iterator[None]:
    token = RESPONSE_SCHEMA.set(schema)
    try:
        yield
    finally:
        RESPONSE_SCHEMA.reset(token)


class LLMMessage(TypedDict):
    role: Literal["user", "assistant"]
    content: str


@dataclass
class LLMResult:
    text: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cached: bool = False


class LLMError(RuntimeError):
    """Erreur définitive (requête invalide, authentification...) : pas de réessai."""


class LLMRetryableError(LLMError):
    """Erreur passagère : surcharge, 5xx, réseau, délai dépassé."""


class LLMRateLimitError(LLMRetryableError):
    """HTTP 429 : on attend (``retry_after`` si fourni) puis on réessaie."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class LLMContextError(LLMError):
    """Le prompt dépasse la fenêtre de contexte du modèle : il faut le raccourcir."""


class LLMRefusalError(LLMError):
    """Le modèle a décliné la requête (``stop_reason == "refusal"``)."""


class LLMClient(Protocol):
    model: str

    async def complete(
        self, system: str, messages: Sequence[LLMMessage], max_tokens: int = 16000
    ) -> LLMResult: ...


def _retry_after(headers: Any) -> float | None:
    try:
        value = headers.get("retry-after") if headers is not None else None
        return float(value) if value else None
    except (TypeError, ValueError):
        return None


class AnthropicClient:
    """Claude via le SDK officiel. Réflexion adaptative (toujours active sur Opus 5.5),
    profondeur réglée par ``effort`` ; repli serveur ``fallbacks="default"`` en cas de refus."""

    def __init__(
        self, model: str = DEFAULT_ANTHROPIC_MODEL, effort: str = "medium", client: Any = None
    ) -> None:
        import anthropic

        self._anthropic = anthropic
        # Les réessais sont gérés par call_with_retries (backoff commun aux fournisseurs).
        self._client = client or anthropic.AsyncAnthropic(max_retries=0)
        self.model = model
        self.effort = effort

    async def complete(
        self, system: str, messages: Sequence[LLMMessage], max_tokens: int = 16000
    ) -> LLMResult:
        a = self._anthropic
        from anthropic.types.beta import BetaMessageParam, BetaTextBlock

        payload = cast(
            "list[BetaMessageParam]",
            [{"role": m["role"], "content": m["content"]} for m in messages],
        )
        effort: Any = self.effort
        try:
            response = await self._client.beta.messages.create(
                model=self.model,
                max_tokens=max_tokens,
                system=system,
                messages=payload,
                output_config={"effort": effort},
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
        except a.RateLimitError as exc:
            raise LLMRateLimitError(str(exc), _retry_after(exc.response.headers)) from exc
        except a.InternalServerError as exc:
            raise LLMRetryableError(f"erreur serveur {exc.status_code}") from exc
        except a.APIStatusError as exc:
            if exc.status_code in (408, 409, 529):
                raise LLMRetryableError(f"erreur {exc.status_code}") from exc
            if exc.status_code == 400 and "prompt is too long" in str(exc.message):
                raise LLMContextError("prompt trop long pour le modèle") from exc
            raise LLMError(f"erreur API {exc.status_code} : {exc.message}") from exc
        except a.APIConnectionError as exc:  # inclut APITimeoutError
            raise LLMRetryableError(f"connexion : {exc}") from exc
        if response.stop_reason == "refusal":
            raise LLMRefusalError("le modèle a décliné la requête")
        text = "".join(b.text for b in response.content if isinstance(b, BetaTextBlock))
        return LLMResult(
            text=text,
            model=response.model,
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
        )


class OpenAIClient:
    """Implémentation OpenAI (Chat Completions, mode JSON). Nécessite ``uv sync --extra openai``."""

    def __init__(self, model: str = DEFAULT_OPENAI_MODEL) -> None:
        try:
            import openai
        except ImportError as exc:  # pragma: no cover - dépend de l'installation
            raise LLMError("installer l'extra : uv sync --extra openai") from exc
        self._openai = openai
        self._client = openai.AsyncOpenAI(max_retries=0)
        self.model = model

    async def complete(
        self, system: str, messages: Sequence[LLMMessage], max_tokens: int = 16000
    ) -> LLMResult:  # pragma: no cover - nécessite le réseau
        o = self._openai
        try:
            resp = await self._client.chat.completions.create(
                model=self.model,
                max_tokens=max_tokens,
                response_format={"type": "json_object"},
                messages=[
                    {"role": "system", "content": system},
                    *({"role": m["role"], "content": m["content"]} for m in messages),
                ],
            )
        except o.RateLimitError as exc:
            raise LLMRateLimitError(str(exc), _retry_after(exc.response.headers)) from exc
        except o.InternalServerError as exc:
            raise LLMRetryableError(str(exc)) from exc
        except o.APIStatusError as exc:
            raise LLMError(f"erreur API {exc.status_code}") from exc
        except o.APIConnectionError as exc:
            raise LLMRetryableError(str(exc)) from exc
        choice = resp.choices[0]
        usage = resp.usage
        return LLMResult(
            text=choice.message.content or "",
            model=resp.model,
            input_tokens=usage.prompt_tokens if usage else 0,
            output_tokens=usage.completion_tokens if usage else 0,
        )


Responder = Callable[[str, Sequence[LLMMessage]], str]


class MockLLM:
    """LLM scripté : une fonction ``(system, messages) -> texte``, plus une latence simulée."""

    def __init__(self, responder: Responder, latency: float = 0.0, model: str = "mock") -> None:
        self.responder = responder
        self.latency = latency
        self.model = model
        self.calls = 0

    async def complete(
        self, system: str, messages: Sequence[LLMMessage], max_tokens: int = 16000
    ) -> LLMResult:
        self.calls += 1
        if self.latency:
            await asyncio.sleep(self.latency)
        text = self.responder(system, messages)
        return LLMResult(
            text=text, model=self.model, input_tokens=len(system) // 4, output_tokens=len(text) // 4
        )


class OllamaClient:
    """Modèle local servi par Ollama (API native ``/api/chat``), sans clé ni coût par token.

    - sortie contrainte en JSON (``format="json"``), ce qui aide beaucoup les petits modèles ;
    - température 0 : un modèle local l'accepte, ce qui rend les runs reproductibles ;
    - ``think`` active ou non le raisonnement des modèles qui en ont un (Qwen3.5...) ;
    - ``num_ctx`` : fenêtre de contexte allouée (Ollama prend 4096 par défaut, trop peu
      pour un morceau de diff accompagné du fichier complet) ;
    - boucle de répétition : si Ollama interrompt la génération (« token repeat limit »),
      les nouveaux essais de la même requête passent à une température non nulle avec une
      pénalité de répétition, sinon ils échoueraient à l'identique (température 0).
    """

    REPEAT_ERROR = "repeat limit"

    def __init__(
        self,
        model: str = DEFAULT_OLLAMA_MODEL,
        *,
        host: str | None = None,
        think: bool | None = None,
        num_ctx: int | None = None,
        client: Any = None,
    ) -> None:
        import httpx

        self._httpx = httpx
        self.host = (host or os.environ.get("OLLAMA_HOST") or "http://localhost:11434").rstrip("/")
        if not self.host.startswith("http"):
            self.host = f"http://{self.host}"
        env_think = os.environ.get("OLLAMA_THINK", "").lower()
        self.think = think if think is not None else env_think in ("1", "true", "oui")
        self.num_ctx = num_ctx or int(os.environ.get("OLLAMA_NUM_CTX", "32768"))
        self._client = client or httpx.AsyncClient(timeout=httpx.Timeout(900.0, connect=5.0))
        self.model = model
        # La réflexion change les réponses : elle fait partie de la clé de cache.
        self.cache_tag = f"ollama:{model}:think={self.think}:ctx={self.num_ctx}"
        self._repeat_failures: dict[str, int] = {}
        self.uses_schema = True  # la sortie suit RESPONSE_SCHEMA : il entre dans la clé de cache

    async def complete(
        self, system: str, messages: Sequence[LLMMessage], max_tokens: int = 16000
    ) -> LLMResult:
        httpx = self._httpx
        key = cache_key(system, json.dumps(list(messages), ensure_ascii=False))
        failures = self._repeat_failures.get(key, 0)
        options: dict[str, Any] = {
            "temperature": 0,
            "num_ctx": self.num_ctx,
            "num_predict": max_tokens,
        }
        if failures:
            options |= {"temperature": min(0.3 * failures, 0.9), "repeat_penalty": 1.15}
        payload = {
            "model": self.model,
            "stream": False,
            # Schéma exact si l'appelant en fournit un, sinon simple JSON valide.
            "format": RESPONSE_SCHEMA.get() or "json",
            "think": self.think,
            "keep_alive": "15m",
            "messages": [
                {"role": "system", "content": system},
                *({"role": m["role"], "content": m["content"]} for m in messages),
            ],
            "options": options,
        }
        try:
            resp = await self._client.post(f"{self.host}/api/chat", json=payload)
        except httpx.ConnectError as exc:
            raise LLMError(
                f"Ollama ne répond pas sur {self.host} (lancer l'application ou `ollama serve`)"
            ) from exc
        except httpx.TransportError as exc:  # inclut les délais dépassés
            raise LLMRetryableError(f"connexion Ollama : {exc!r}") from exc
        if resp.status_code == 404:
            raise LLMError(f"modèle {self.model!r} absent : lancer `ollama pull {self.model}`")
        if resp.status_code >= 500 and self.REPEAT_ERROR in resp.text:
            self._repeat_failures[key] = failures + 1
            raise LLMRetryableError(
                "Ollama : boucle de répétition, nouvel essai moins déterministe"
            )
        if resp.status_code == 429 or resp.status_code >= 500:
            raise LLMRetryableError(f"Ollama : erreur {resp.status_code} {resp.text[:200]}")
        if resp.status_code == 400 and "context length" in resp.text:
            raise LLMContextError(f"prompt trop long pour num_ctx={self.num_ctx}")
        if resp.status_code >= 400:
            raise LLMError(f"Ollama : erreur {resp.status_code} {resp.text[:200]}")
        self._repeat_failures.pop(key, None)
        data = resp.json()
        return LLMResult(
            text=data.get("message", {}).get("content", ""),
            model=data.get("model", self.model),
            input_tokens=int(data.get("prompt_eval_count") or 0),
            output_tokens=int(data.get("eval_count") or 0),
        )


class CachedLLM:
    """Met en cache disque les réponses d'un ``LLMClient`` (clé = modèle + prompts)."""

    def __init__(self, inner: LLMClient, cache: DiskCache) -> None:
        self.inner = inner
        self.cache = cache
        self.model = inner.model

    async def complete(
        self, system: str, messages: Sequence[LLMMessage], max_tokens: int = 16000
    ) -> LLMResult:
        tag = getattr(self.inner, "cache_tag", self.model)
        schema = RESPONSE_SCHEMA.get()
        if schema is not None and getattr(self.inner, "uses_schema", False):
            tag += ":schema=" + cache_key(json.dumps(schema, sort_keys=True))[:12]
        key = cache_key(tag, system, json.dumps(list(messages), ensure_ascii=False))
        hit = self.cache.get(key)
        if hit is not None:
            return LLMResult(text=hit["text"], model=hit["model"], cached=True)
        result = await self.inner.complete(system, messages, max_tokens)
        self.cache.set(key, {"text": result.text, "model": result.model})
        return result


def make_llm(
    provider: str | None = None, model: str | None = None, use_cache: bool = True
) -> LLMClient:
    """Fabrique le client choisi par ``LLM_PROVIDER`` (anthropic | openai | ollama)."""
    provider = (provider or os.environ.get("LLM_PROVIDER") or "anthropic").lower()
    client: LLMClient
    if provider == "anthropic":
        client = AnthropicClient(model or DEFAULT_ANTHROPIC_MODEL)
    elif provider == "openai":
        client = OpenAIClient(model or DEFAULT_OPENAI_MODEL)
    elif provider == "ollama":
        client = OllamaClient(model or DEFAULT_OLLAMA_MODEL)
    else:
        raise LLMError(f"fournisseur LLM inconnu : {provider!r} (anthropic, openai ou ollama)")
    root = default_cache_root()
    return CachedLLM(client, DiskCache(root, "llm")) if use_cache and root else client


Sleep = Callable[[float], Awaitable[None]]


async def call_with_retries(
    llm: LLMClient,
    system: str,
    messages: Sequence[LLMMessage],
    *,
    timeout: float = 180.0,
    max_retries: int = 3,
    sleep: Sleep = asyncio.sleep,
) -> LLMResult:
    """Appel avec délai maximal, et backoff exponentiel sur 429 / erreurs passagères."""
    for attempt in range(max_retries + 1):
        try:
            return await asyncio.wait_for(llm.complete(system, messages), timeout=timeout)
        except TimeoutError as exc:
            err: LLMRetryableError = LLMRetryableError(f"délai de {timeout:.0f}s dépassé")
            err.__cause__ = exc
        except LLMRateLimitError as exc:
            err = exc
            if exc.retry_after is not None and attempt < max_retries:
                log.warning("429 reçu, attente de %.1fs", exc.retry_after)
                await sleep(min(exc.retry_after, 60.0))
                continue
        except LLMRetryableError as exc:
            err = exc
        if attempt == max_retries:
            raise err
        delay = backoff_delay(attempt)
        log.warning("appel LLM en échec (%s), nouvel essai dans %.1fs", err, delay)
        await sleep(delay)
    raise LLMError("nombre maximal d'essais atteint")  # pragma: no cover
