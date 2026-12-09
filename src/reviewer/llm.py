"""Interface LLM minimale, plusieurs fournisseurs, cache et retries.

Le fournisseur est choisi par `--provider` ou la variable `LLM_PROVIDER` (sans LLM :
`rules` et `fake`, voir `orchestrator.make_backend`). Les fournisseurs gratuits
(sans carte bancaire, compte gratuit + clé) passent tous par l'API compatible
OpenAI ; voir `FREE_PROVIDERS`. Ollama tourne en local.
`anthropic` et `openai` sont payants et optionnels.

Les clés ne sont lues que dans l'environnement ; elles ne sont jamais journalisées
ni mises en cache.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import random
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol, TypeVar

from pydantic import BaseModel

from reviewer.cache import DiskCache, hash_key

log = logging.getLogger(__name__)

DEFAULT_PROVIDER = "gemini"
DEFAULT_ANTHROPIC_MODEL = "claude-opus-5-5"


@dataclass(frozen=True)
class CompatProvider:
    """Service gratuit compatible OpenAI (offres vérifiées fin 2026, à revérifier)."""

    label: str
    base_url: str
    key_env: str
    model_env: str
    default_model: str | None
    signup: str


FREE_PROVIDERS: dict[str, CompatProvider] = {
    "gemini": CompatProvider(
        "Google Gemini",
        "https://generativelanguage.googleapis.com/v1beta/openai/",
        "GEMINI_API_KEY",
        "GEMINI_MODEL",
        "gemini-2.5-flash",
        "clé gratuite sur https://aistudio.google.com/apikey (compte Google)",
    ),
    "groq": CompatProvider(
        "Groq",
        "https://api.groq.com/openai/v1",
        "GROQ_API_KEY",
        "GROQ_MODEL",
        "openai/gpt-oss-120b",
        "clé gratuite sur https://console.groq.com/keys",
    ),
    "openrouter": CompatProvider(
        "OpenRouter",
        "https://openrouter.ai/api/v1",
        "OPENROUTER_API_KEY",
        "OPENROUTER_MODEL",
        None,  # la liste des modèles « :free » change souvent : à choisir explicitement
        "clé gratuite sur https://openrouter.ai/keys (modèles suffixés « :free »)",
    ),
    "hetzner": CompatProvider(
        "Hetzner Inference",
        "https://inference.hetzner.com/api/v1",
        "HETZNER_API_KEY",
        "HETZNER_MODEL",
        "Qwen/Qwen3.6-35B-A3B-FP8",
        "jeton gratuit depuis un compte Hetzner (service expérimental)",
    ),
}
DEFAULT_OLLAMA_URL = "http://localhost:11434/v1"
DEFAULT_OLLAMA_MODEL = "qwen2.5-coder:7b"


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
    """API « chat completions » via le SDK `openai` : OpenAI, ou tout service compatible
    (Gemini, Groq, OpenRouter, Hetzner, Ollama…) en passant `base_url` et `api_key`.

    Si le service refuse la sortie contrainte par schéma, on bascule une fois pour
    toutes sur du JSON libre (validé ensuite par Pydantic comme d'habitude).
    """

    def __init__(
        self,
        model: str,
        *,
        provider: str = "openai",
        base_url: str | None = None,
        api_key: str | None = None,
        max_tokens: int = 16000,
        token_param: str = "max_completion_tokens",
        timeout: float = 120.0,
    ) -> None:
        import openai

        self.model = model
        self.provider = provider
        self.max_tokens = max_tokens
        self.token_param = token_param
        self.schema_supported = True
        self._client = openai.AsyncOpenAI(
            api_key=api_key, base_url=base_url, timeout=timeout, max_retries=0
        )

    async def complete(
        self, system: str, user: str, *, json_schema: dict[str, Any] | None = None
    ) -> LLMResponse:
        import openai

        label = self.provider
        kwargs: dict[str, Any] = {self.token_param: self.max_tokens}
        if json_schema is not None and self.schema_supported:
            kwargs["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "review", "schema": json_schema, "strict": True},
            }
        from openai.types.chat import ChatCompletionMessageParam

        messages: list[ChatCompletionMessageParam] = [
            {"role": "system", "content": system},
            {"role": "user", "content": user},
        ]
        try:
            try:
                response = await self._client.chat.completions.create(
                    model=self.model,
                    messages=messages,
                    **kwargs,
                )
            except openai.BadRequestError as exc:
                if "response_format" not in kwargs:
                    raise
                log.warning(
                    "%s : sortie par schéma refusée (%s), bascule en JSON libre", label, exc.message
                )
                self.schema_supported = False
                kwargs.pop("response_format")
                response = await self._client.chat.completions.create(
                    model=self.model,
                    messages=messages,
                    **kwargs,
                )
        except openai.AuthenticationError as exc:
            raise LLMError(f"{label} : identifiants refusés (HTTP 401)") from exc
        except openai.PermissionDeniedError as exc:
            raise LLMError(f"{label} : accès refusé (HTTP 403) {exc.message}") from exc
        except openai.RateLimitError as exc:
            retry_after = exc.response.headers.get("retry-after")
            raise LLMRateLimitError(
                f"{label} : limite de débit (429)",
                float(retry_after) if retry_after and retry_after.isdigit() else None,
            ) from exc
        except (openai.APITimeoutError, openai.APIConnectionError) as exc:
            raise LLMTransientError(f"{label} : {type(exc).__name__}") from exc
        except openai.InternalServerError as exc:
            raise LLMTransientError(f"{label} : erreur serveur {exc.status_code}") from exc
        except openai.APIStatusError as exc:
            raise LLMError(f"{label} : HTTP {exc.status_code} {exc.message}") from exc

        if not hasattr(response, "choices"):
            # Proxy, page d'erreur ou service non compatible : la réponse n'est pas du JSON.
            raise LLMError(
                f"{label} : réponse inattendue du service ({type(response).__name__} : "
                f"{str(response)[:80]!r}) — vérifier l'URL et l'accès réseau"
            )
        if not response.choices:
            raise LLMTransientError(f"{label} : réponse vide")
        choice = response.choices[0]
        if getattr(choice.message, "refusal", None):
            raise LLMRefusal(f"{label} : le modèle a refusé la requête")
        usage = response.usage
        return LLMResponse(
            text=choice.message.content or "",
            model=response.model or self.model,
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
            str(getattr(self.inner, "provider", "")),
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


PROVIDERS = (*FREE_PROVIDERS, "ollama", "anthropic", "openai")


def make_llm(
    model: str | None = None,
    *,
    provider: str | None = None,
    effort: str = "medium",
    cache: DiskCache | None = None,
) -> LLMClient:
    """Construit le client LLM selon `provider` ou `LLM_PROVIDER` (défaut : gemini, gratuit)."""
    provider = (provider or os.environ.get("LLM_PROVIDER") or DEFAULT_PROVIDER).lower()
    client: LLMClient
    if provider in FREE_PROVIDERS:
        spec = FREE_PROVIDERS[provider]
        key = os.environ.get(spec.key_env)
        if not key:
            raise ValueError(f"{spec.label} a besoin de {spec.key_env} : {spec.signup}.")
        name = model or os.environ.get(spec.model_env) or spec.default_model
        if not name:
            raise ValueError(f"Préciser le modèle {spec.label} avec --model ou {spec.model_env}.")
        client = OpenAIClient(
            name,
            provider=spec.label,
            base_url=spec.base_url,
            api_key=key,
            max_tokens=4000,
            token_param="max_tokens",
        )
    elif provider == "ollama":
        client = OpenAIClient(
            model or os.environ.get("OLLAMA_MODEL") or DEFAULT_OLLAMA_MODEL,
            provider="Ollama",
            base_url=os.environ.get("OLLAMA_BASE_URL") or DEFAULT_OLLAMA_URL,
            api_key="ollama",  # ignoré par Ollama, exigé par le SDK
            max_tokens=4000,
            token_param="max_tokens",
            timeout=600.0,
        )
    elif provider == "anthropic":
        client = AnthropicClient(model or DEFAULT_ANTHROPIC_MODEL, effort=effort)
    elif provider == "openai":
        name = model or os.environ.get("OPENAI_MODEL")
        if not name:
            raise ValueError("Préciser le modèle OpenAI avec --model ou OPENAI_MODEL.")
        client = OpenAIClient(name)
    else:
        raise ValueError(f"LLM_PROVIDER inconnu : {provider!r} (attendu : {', '.join(PROVIDERS)})")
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
