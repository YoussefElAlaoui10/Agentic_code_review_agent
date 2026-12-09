"""Tests des fournisseurs gratuits (Gemini, Groq, OpenRouter, Hetzner, Ollama) sans réseau."""

from types import SimpleNamespace
from typing import Any

import httpx2
import openai
import pytest

from reviewer.llm import (
    FREE_PROVIDERS,
    LLMError,
    LLMRateLimitError,
    OpenAIClient,
    make_llm,
)

SCHEMA = {"type": "object", "properties": {}, "required": [], "additionalProperties": False}


def completion(text: str) -> Any:
    return SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content=text, refusal=None))],
        model="openai/gpt-4.1-mini",
        usage=SimpleNamespace(prompt_tokens=12, completion_tokens=3),
    )


def api_error(cls: type[openai.APIStatusError], status: int, **headers: str) -> Exception:
    request = httpx2.Request("POST", "http://x/v1/chat/completions")
    response = httpx2.Response(status, request=request, headers=headers)
    return cls("erreur simulée", response=response, body=None)


def test_gemini_par_defaut(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in ("LLM_PROVIDER", "GEMINI_MODEL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "cle-test")
    llm = make_llm()
    assert isinstance(llm, OpenAIClient)
    assert llm.provider == "Google Gemini" and llm.model == "gemini-2.5-flash"
    assert str(llm._client.base_url) == FREE_PROVIDERS["gemini"].base_url
    assert llm.token_param == "max_tokens"


@pytest.mark.parametrize("name", list(FREE_PROVIDERS))
def test_cle_manquante_explique_ou_l_obtenir(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    spec = FREE_PROVIDERS[name]
    monkeypatch.delenv(spec.key_env, raising=False)
    with pytest.raises(ValueError, match=spec.key_env) as info:
        make_llm(provider=name)
    assert "gratuit" in str(info.value)


def test_openrouter_exige_un_modele(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_KEY", "cle")
    monkeypatch.delenv("OPENROUTER_MODEL", raising=False)
    with pytest.raises(ValueError, match="OPENROUTER_MODEL"):
        make_llm(provider="openrouter")
    llm = make_llm("vendor/modele:free", provider="openrouter")
    assert isinstance(llm, OpenAIClient) and llm.model == "vendor/modele:free"


def test_groq_modele_surchargeable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GROQ_API_KEY", "cle")
    monkeypatch.setenv("GROQ_MODEL", "openai/gpt-oss-20b")
    llm = make_llm(provider="groq")
    assert isinstance(llm, OpenAIClient) and llm.model == "openai/gpt-oss-20b"


def test_ollama_local(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OLLAMA_BASE_URL", raising=False)
    llm = make_llm("qwen2.5-coder:3b", provider="ollama")
    assert isinstance(llm, OpenAIClient)
    assert llm.model == "qwen2.5-coder:3b"
    assert str(llm._client.base_url).startswith("http://localhost:11434/v1")


async def test_bascule_sans_schema_si_refuse(monkeypatch: pytest.MonkeyPatch) -> None:
    llm = OpenAIClient("m", provider="Ollama", base_url="http://x/v1", api_key="k")
    calls: list[dict[str, Any]] = []

    async def create(**kwargs: Any) -> Any:
        calls.append(kwargs)
        if "response_format" in kwargs:
            raise api_error(openai.BadRequestError, 400)
        return completion('{"findings": []}')

    monkeypatch.setattr(llm._client.chat.completions, "create", create)
    first = await llm.complete("s", "u", json_schema=SCHEMA)
    second = await llm.complete("s", "u", json_schema=SCHEMA)
    assert first.text == second.text == '{"findings": []}'
    assert ["response_format" in c for c in calls] == [True, False, False]
    assert llm.schema_supported is False and first.input_tokens == 12


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (api_error(openai.RateLimitError, 429, **{"retry-after": "30"}), LLMRateLimitError),
        (api_error(openai.AuthenticationError, 401), LLMError),
    ],
)
async def test_erreurs_traduites(
    monkeypatch: pytest.MonkeyPatch, error: Exception, expected: type[Exception]
) -> None:
    llm = OpenAIClient("m", provider="Groq", base_url="http://x/v1", api_key="k")

    async def create(**kwargs: Any) -> Any:
        raise error

    monkeypatch.setattr(llm._client.chat.completions, "create", create)
    with pytest.raises(expected) as info:
        await llm.complete("s", "u")
    assert "Groq" in str(info.value)
    if isinstance(info.value, LLMRateLimitError):
        assert info.value.retry_after == 30


async def test_reponse_non_conforme(monkeypatch: pytest.MonkeyPatch) -> None:
    llm = OpenAIClient("m", provider="Groq", base_url="http://x/v1", api_key="k")

    async def create(**kwargs: Any) -> Any:
        return "OK"  # ce que renvoie un proxy qui intercepte la requête

    monkeypatch.setattr(llm._client.chat.completions, "create", create)
    with pytest.raises(LLMError, match="réponse inattendue"):
        await llm.complete("s", "u")
