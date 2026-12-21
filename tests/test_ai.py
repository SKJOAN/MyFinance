import json

import httpx
import pytest

from app.ai import AIConfig, AIError, build_provider, load_ai_config, save_ai_config


def client_for(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_ollama_list_and_complete():
    def handler(req: httpx.Request):
        if req.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "qwen2.5:7b"}, {"name": "llama3.1:8b"}]})
        body = json.loads(req.content)
        assert body["model"] == "qwen2.5:7b" and body["stream"] is False
        return httpx.Response(200, json={"message": {"content": "OK"}})

    cfg = AIConfig(provider="ollama", model="qwen2.5:7b", ollama_url="http://ollama:11434")
    p = build_provider(cfg, client=client_for(handler))
    assert p.list_models() == ["llama3.1:8b", "qwen2.5:7b"]
    assert p.complete("hei") == "OK"


def test_anthropic_complete():
    def handler(req: httpx.Request):
        assert req.headers["x-api-key"] == "sk-ant"
        assert req.headers["anthropic-version"]
        body = json.loads(req.content)
        assert body["system"] == "sys" and body["max_tokens"] > 0
        return httpx.Response(200, json={"content": [{"type": "text", "text": "OK"}]})

    cfg = AIConfig(provider="anthropic", model="claude-x", anthropic_api_key="sk-ant")
    assert build_provider(cfg, client=client_for(handler)).complete("hei", system="sys") == "OK"


def test_openai_filters_models():
    def handler(req: httpx.Request):
        assert req.headers["authorization"] == "Bearer sk"
        return httpx.Response(200, json={"data": [{"id": "gpt-x"}, {"id": "text-embedding-3"}, {"id": "whisper-1"}]})

    cfg = AIConfig(provider="openai", openai_api_key="sk")
    assert build_provider(cfg, client=client_for(handler)).list_models() == ["gpt-x"]


def test_gemini_complete_and_models():
    def handler(req: httpx.Request):
        assert req.headers["x-goog-api-key"] == "g"
        if req.method == "GET":
            return httpx.Response(200, json={"models": [
                {"name": "models/gemini-x", "supportedGenerationMethods": ["generateContent"]},
                {"name": "models/embed", "supportedGenerationMethods": ["embedContent"]},
            ]})
        assert req.url.path.endswith("/models/gemini-x:generateContent")
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "OK"}]}}]})

    p = build_provider(AIConfig(provider="gemini", model="gemini-x", gemini_api_key="g"), client=client_for(handler))
    assert p.list_models() == ["gemini-x"]
    assert p.complete("hei") == "OK"


def test_error_message_is_readable():
    def handler(req):
        return httpx.Response(401, json={"error": {"message": "invalid x-api-key"}})

    p = build_provider(AIConfig(provider="anthropic", model="m", anthropic_api_key="bad"), client=client_for(handler))
    with pytest.raises(AIError, match="401: invalid x-api-key"):
        p.complete("hei")


def test_missing_key():
    with pytest.raises(AIError, match="API-nøkkel"):
        build_provider(AIConfig(provider="openai"))


def test_settings_roundtrip(session):
    cfg = load_ai_config(session)
    cfg.provider, cfg.model, cfg.gemini_api_key = "gemini", "gemini-x", "g"
    save_ai_config(session, cfg)
    again = load_ai_config(session)
    assert (again.provider, again.model, again.gemini_api_key) == ("gemini", "gemini-x", "g")
