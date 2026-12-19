"""Client Ollama (modèle local) : forme de la requête et normalisation des erreurs."""

from __future__ import annotations

import json

import httpx
import pytest

from reviewer.llm import (
    CachedLLM,
    LLMError,
    LLMMessage,
    LLMRetryableError,
    OllamaClient,
    make_llm,
)


def client_with(handler: httpx.MockTransport, **kw: object) -> OllamaClient:
    return OllamaClient(
        "qwen3.5:9b",
        host="http://ollama.test",
        client=httpx.AsyncClient(transport=handler),
        **kw,  # type: ignore[arg-type]
    )


async def test_requete_et_reponse() -> None:
    seen: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["body"] = json.loads(request.content)
        return httpx.Response(
            200,
            json={
                "model": "qwen3.5:9b",
                "message": {"role": "assistant", "content": '{"findings": []}'},
                "prompt_eval_count": 120,
                "eval_count": 7,
            },
        )

    llm = client_with(httpx.MockTransport(handler), think=False, num_ctx=8192)
    result = await llm.complete("système", [{"role": "user", "content": "diff"}], max_tokens=500)

    assert seen["url"] == "http://ollama.test/api/chat"
    body = seen["body"]
    assert isinstance(body, dict)
    assert body["format"] == "json"
    assert body["stream"] is False
    assert body["think"] is False
    assert body["messages"][0] == {"role": "system", "content": "système"}
    assert body["messages"][1] == {"role": "user", "content": "diff"}
    assert body["options"] == {"temperature": 0, "num_ctx": 8192, "num_predict": 500}
    assert result.text == '{"findings": []}'
    assert (result.input_tokens, result.output_tokens) == (120, 7)


async def test_modele_absent() -> None:
    llm = client_with(httpx.MockTransport(lambda r: httpx.Response(404, text="not found")))
    with pytest.raises(LLMError, match="ollama pull"):
        await llm.complete("s", [{"role": "user", "content": "x"}])


async def test_erreur_serveur_reessayable() -> None:
    llm = client_with(httpx.MockTransport(lambda r: httpx.Response(503, text="busy")))
    with pytest.raises(LLMRetryableError):
        await llm.complete("s", [{"role": "user", "content": "x"}])


async def test_serveur_injoignable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    llm = client_with(httpx.MockTransport(handler))
    with pytest.raises(LLMError, match="ne répond pas") as info:
        await llm.complete("s", [{"role": "user", "content": "x"}])
    assert not isinstance(info.value, LLMRetryableError)


def test_cle_de_cache_depend_de_la_reflexion() -> None:
    a = OllamaClient("m", think=True, num_ctx=4096)
    b = OllamaClient("m", think=False, num_ctx=4096)
    assert a.cache_tag != b.cache_tag


def test_fabrique(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("REVIEWER_CACHE_DIR", "off")
    llm = make_llm("ollama", None)
    assert isinstance(llm, OllamaClient)
    assert llm.model == "qwen3.5:9b"
    monkeypatch.delenv("REVIEWER_CACHE_DIR")
    assert isinstance(
        make_llm("ollama", "inkling-2-mini", use_cache=True), (CachedLLM, OllamaClient)
    )


async def test_boucle_de_repetition_puis_reessai_moins_deterministe() -> None:
    bodies: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        if len(bodies) == 1:
            return httpx.Response(
                500, json={"error": "prediction aborted, token repeat limit reached"}
            )
        return httpx.Response(200, json={"message": {"content": "{}"}})

    llm = client_with(httpx.MockTransport(handler))
    msgs: list[LLMMessage] = [{"role": "user", "content": "x"}]
    with pytest.raises(LLMRetryableError, match="répétition"):
        await llm.complete("s", msgs)
    await llm.complete("s", msgs)
    first, second = (b["options"] for b in bodies)
    assert isinstance(first, dict) and isinstance(second, dict)
    assert first["temperature"] == 0 and "repeat_penalty" not in first
    assert second["temperature"] > 0 and second["repeat_penalty"] > 1


async def test_schema_de_reponse_transmis_a_ollama() -> None:
    from reviewer.llm import response_schema
    from reviewer.models import REVIEWER_OUTPUT_SCHEMA

    bodies: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return httpx.Response(200, json={"message": {"content": "{}"}})

    llm = client_with(httpx.MockTransport(handler))
    msgs: list[LLMMessage] = [{"role": "user", "content": "x"}]
    await llm.complete("s", msgs)
    with response_schema(REVIEWER_OUTPUT_SCHEMA):
        await llm.complete("s", msgs)
    assert bodies[0]["format"] == "json"
    assert bodies[1]["format"] == REVIEWER_OUTPUT_SCHEMA
