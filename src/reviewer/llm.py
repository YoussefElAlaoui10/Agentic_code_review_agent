"""Interface LLM minimale, implémentations Anthropic et OpenAI, cache et retries.

Le fournisseur est choisi par la variable d'environnement `LLM_PROVIDER`
(`anthropic` par défaut, ou `openai`). Les clés (`ANTHROPIC_API_KEY`,
`OPENAI_API_KEY`) sont lues par les SDK eux-mêmes et ne sont jamais journalisées.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
from collections.abc import Awaitable, Callable
from typing import Any, Protocol, TypeVar

from pydantic import BaseModel

from reviewer.cache import DiskCache, hash_key

log = logging.getLogger(__name__)

DEFAULT_ANTHROPIC_MODEL = "claude-opus-5-5"


class LLMResponse(BaseModel):
    text: str
    model: str
    input_tokens: int = 0
    output_tokens: int = 0
    cached: bool = False


class LLMError(RuntimeError):
    """Erreur LLM définitive (pas de nouvelle tentative)."""


class LLMTransientError(LLMError):
    """Erreur temporaire : timeout, réseau, 5xx. On peut réessayer."""


class LLMRateLimitError(LLMTransientError):
    """HTTP 429. `retry_after` en secondes si le serveur l'a indiqué."""

    def __init__(self, message: str, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class LLMRefusal(LLMError):
    """Le modèle a refusé de répondre (stop_reason = refusal)."""


class LLMClient(Protocol):
    """Contrat commun à tous les fournisseurs."""

    model: str

    async def complete(
        self, system: str, user: str, *, json_schema: dict[str, Any] | None = None
    ) -> LLMResponse: ...


# --------------------------------------------------------------------------- Anthropic


class AnthropicClient:
    """Claude via le SDK officiel `anthropic` (sortie JSON contrainte par schéma)."""

    def __init__(
        self,
        model: str = DEFAULT_ANTHROPIC_MODEL,
        *,
        effort: str = "medium",
        max_tokens: int = 16000,
        timeout: float = 120.0,
    ) -> None:
        import anthropic

        self.model = model
        self.effort = effort
        self.max_tokens = max_tokens
        # Les retries sont gérés par `call_with_retries` pour garder la main
        # sur le backoff et la journalisation.
        self._client = anthropic.AsyncAnthropic(timeout=timeout, max_retries=0)

    async def complete(
        self, system: str, user: str, *, json_schema: dict[str, Any] | None = None
    ) -> LLMResponse:
        import anthropic

        output_config: dict[str, Any] = {"effort": self.effort}
        if json_schema is not None:
            output_config["format"] = {"type": "json_schema", "schema": json_schema}
        try:
            response = await self._client.beta.messages.create(  # type: ignore[call-overload]
                model=self.model,
                max_tokens=self.max_tokens,
                system=system,
                messages=[{"role": "user", "content": user}],
                output_config=output_config,
                # Repli côté serveur si les classifieurs de sécurité refusent
                # (faux positifs possibles sur du code « sensible »).
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
        except TypeError as exc:
            # Levée par le SDK quand aucune méthode d'authentification n'est trouvée.
            if "authentication" in str(exc):
                raise LLMError(
                    "Anthropic : aucun identifiant (lancer `ant auth login` "
                    "ou définir ANTHROPIC_API_KEY)"
                ) from exc
            raise
        except anthropic.AuthenticationError as exc:
            raise LLMError("Anthropic : identifiants refusés (HTTP 401)") from exc
        except anthropic.RateLimitError as exc:
            retry_after = exc.response.headers.get("retry-after")
            raise LLMRateLimitError(
                "Anthropic : limite de débit (429)",
                float(retry_after) if retry_after and retry_after.isdigit() else None,
            ) from exc
        except (anthropic.APITimeoutError, anthropic.APIConnectionError) as exc:
            raise LLMTransientError(f"Anthropic : {type(exc).__name__}") from exc
        except anthropic.InternalServerError as exc:
            raise LLMTransientError(f"Anthropic : erreur serveur {exc.status_code}") from exc
        except anthropic.APIStatusError as exc:
            raise LLMError(f"Anthropic : HTTP {exc.status_code} {exc.message}") from exc

        if response.stop_reason == "refusal":
            raise LLMRefusal("Anthropic : le modèle a refusé la requête")
        text = "".join(block.text for block in response.content if block.type == "text")
        return LLMResponse(
            text=text,
            model=response.model,
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
        )


# --------------------------------------------------------------------------- OpenAI


class OpenAIClient:
    """Modèles OpenAI via le SDK officiel `openai` (Structured Outputs)."""

    def __init__(self, model: str, *, max_tokens: int = 16000, timeout: float = 120.0) -> None:
        import openai

        self.model = model
        self.max_tokens = max_tokens
        self._client = openai.AsyncOpenAI(timeout=timeout, max_retries=0)

    async def complete(
        self, system: str, user: str, *, json_schema: dict[str, Any] | None = None
    ) -> LLMResponse:
        import openai

        kwargs: dict[str, Any] = {}
        if json_schema is not None:
            kwargs["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "review", "schema": json_schema, "strict": True},
            }
        try:
            response = await self._client.chat.completions.create(
                model=self.model,
                max_completion_tokens=self.max_tokens,
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": user},
                ],
                **kwargs,
            )
        except openai.RateLimitError as exc:
            retry_after = exc.response.headers.get("retry-after")
            raise LLMRateLimitError(
                "OpenAI : limite de débit (429)",
                float(retry_after) if retry_after and retry_after.isdigit() else None,
            ) from exc
        except (openai.APITimeoutError, openai.APIConnectionError) as exc:
            raise LLMTransientError(f"OpenAI : {type(exc).__name__}") from exc
        except openai.InternalServerError as exc:
            raise LLMTransientError(f"OpenAI : erreur serveur {exc.status_code}") from exc
        except openai.APIStatusError as exc:
            raise LLMError(f"OpenAI : HTTP {exc.status_code} {exc.message}") from exc

        choice = response.choices[0]
        if choice.message.refusal:
            raise LLMRefusal("OpenAI : le modèle a refusé la requête")
        usage = response.usage
        return LLMResponse(
            text=choice.message.content or "",
            model=response.model,
            input_tokens=usage.prompt_tokens if usage else 0,
            output_tokens=usage.completion_tokens if usage else 0,
        )


# --------------------------------------------------------------------------- cache


class CachedLLM:
    """Enveloppe un LLMClient avec un cache disque (clé = modèle + prompts + schéma)."""

    def __init__(self, inner: LLMClient, cache: DiskCache) -> None:
        self.inner = inner
        self.cache = cache
        self.model = inner.model

    async def complete(
        self, system: str, user: str, *, json_schema: dict[str, Any] | None = None
    ) -> LLMResponse:
        key = hash_key(
            type(self.inner).__name__,
            self.inner.model,
            str(getattr(self.inner, "effort", "")),
            system,
            user,
            json.dumps(json_schema, sort_keys=True),
        )
        if (hit := self.cache.get(key)) is not None:
            return LLMResponse.model_validate({**hit, "cached": True})
        response = await self.inner.complete(system, user, json_schema=json_schema)
        self.cache.set(key, response.model_dump(exclude={"cached"}))
        return response


# --------------------------------------------------------------------------- fabrique


def make_llm(
    model: str | None = None,
    *,
    provider: str | None = None,
    effort: str = "medium",
    cache: DiskCache | None = None,
) -> LLMClient:
    """Construit le client LLM selon `LLM_PROVIDER` (anthropic | openai)."""
    provider = (provider or os.environ.get("LLM_PROVIDER") or "anthropic").lower()
    client: LLMClient
    if provider == "anthropic":
        client = AnthropicClient(model or DEFAULT_ANTHROPIC_MODEL, effort=effort)
    elif provider == "openai":
        name = model or os.environ.get("OPENAI_MODEL")
        if not name:
            raise ValueError("Préciser le modèle OpenAI avec --model ou OPENAI_MODEL.")
        client = OpenAIClient(name)
    else:
        raise ValueError(f"LLM_PROVIDER inconnu : {provider!r} (attendu : anthropic ou openai)")
    return CachedLLM(client, cache) if cache is not None else client


# --------------------------------------------------------------------------- retries

T = TypeVar("T")
SleepFn = Callable[[float], Awaitable[None]]


async def call_with_retries(
    fn: Callable[[], Awaitable[T]],
    *,
    max_retries: int = 3,
    timeout: float = 180.0,
    backoff_base: float = 2.0,
    max_backoff: float = 60.0,
    sleep: SleepFn = asyncio.sleep,
    label: str = "appel LLM",
) -> T:
    """Exécute `fn` avec timeout et nouvelles tentatives (backoff exponentiel + jitter).

    Réessaie sur timeout, erreurs réseau/5xx et 429 (en respectant `retry_after`).
    Les autres erreurs (requête invalide, refus) remontent immédiatement.
    """
    for attempt in range(max_retries + 1):
        try:
            return await asyncio.wait_for(fn(), timeout=timeout)
        except (LLMTransientError, TimeoutError) as exc:
            if attempt == max_retries:
                reason = str(exc) or type(exc).__name__
                raise LLMTransientError(
                    f"{label} : échec après {max_retries + 1} tentatives ({reason})"
                ) from exc
            if isinstance(exc, LLMRateLimitError) and exc.retry_after is not None:
                delay = min(exc.retry_after, max_backoff)
            else:
                delay = min(
                    backoff_base * 2**attempt + random.uniform(0, backoff_base), max_backoff
                )
            log.warning(
                "%s : %s, nouvelle tentative dans %.1fs (%d/%d)",
                label,
                exc or type(exc).__name__,
                delay,
                attempt + 1,
                max_retries,
            )
            await sleep(delay)
    raise AssertionError("inaccessible")  # pragma: no cover
