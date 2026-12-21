"""Felles grensesnitt mot lokal AI (Ollama) og nettbaserte modeller (Claude, Gemini, ChatGPT).

Hver leverandør kan liste modeller og svare på en enkel prompt. Det er nok som
grunnlag for kategorisering og analyse i senere steg.
"""
from __future__ import annotations

import httpx

# Lokale modeller på CPU kan bruke flere minutter på et svar
READ_TIMEOUT = 600.0
TIMEOUT = httpx.Timeout(10.0, read=READ_TIMEOUT)


class AIError(RuntimeError):
    pass


def _host(url: str) -> str:
    try:
        u = httpx.URL(url)
        return f"{u.scheme}://{u.host}" + (f":{u.port}" if u.port else "")
    except Exception:  # noqa: BLE001
        return url


def _raise_for(resp: httpx.Response) -> None:
    if resp.is_success:
        return
    try:
        body = resp.json()
        err = body.get("error", body)
        msg = err.get("message") if isinstance(err, dict) else str(err)
    except ValueError:
        msg = resp.text[:300]
    raise AIError(f"HTTP {resp.status_code}: {msg}")


class AIProvider:
    key: str = ""
    label: str = ""
    is_cloud: bool = True

    def __init__(self, model: str = "", client: httpx.Client | None = None):
        self.model = model
        self.client = client or httpx.Client(timeout=TIMEOUT)

    def list_models(self) -> list[str]:
        raise NotImplementedError

    def complete(self, prompt: str, system: str | None = None, json: bool = False) -> str:
        """Svar på en prompt. json=True ber modellen svare med gyldig JSON der leverandøren støtter det."""
        raise NotImplementedError

    def _require_model(self) -> str:
        if not self.model:
            raise AIError("Ingen modell valgt.")
        return self.model

    def _request(self, method: str, url: str, **kwargs) -> dict:
        try:
            resp = self.client.request(method, url, **kwargs)
        except httpx.TimeoutException as exc:
            if isinstance(exc, httpx.ConnectTimeout):
                raise AIError(f"Får ikke kontakt med {self.label} ({_host(url)}): tidsavbrudd ved tilkobling.") from exc
            raise AIError(
                f"{self.label} svarte ikke innen {int(READ_TIMEOUT)} sekunder (tidsavbrudd). "
                "Modellen er trolig for treg på denne maskinen. Prøv en mindre modell."
            ) from exc
        except httpx.HTTPError as exc:
            raise AIError(f"Får ikke kontakt med {self.label} ({_host(url)}): {exc or exc.__class__.__name__}") from exc
        _raise_for(resp)
        return resp.json()


class OllamaProvider(AIProvider):
    key, label, is_cloud = "ollama", "Ollama (lokal)", False

    def __init__(self, url: str, model: str = "", client: httpx.Client | None = None):
        super().__init__(model, client)
        self.url = url.rstrip("/")

    def list_models(self) -> list[str]:
        data = self._request("GET", f"{self.url}/api/tags")
        return sorted(m["name"] for m in data.get("models", []))

    def complete(self, prompt: str, system: str | None = None, json: bool = False) -> str:
        messages = ([{"role": "system", "content": system}] if system else []) + [
            {"role": "user", "content": prompt}
        ]
        # Større kontekstvindu enn standard, så lange analyseprompter ikke kuttes
        body = {"model": self._require_model(), "messages": messages, "stream": False,
                "options": {"num_ctx": 8192}}
        if json:
            body["format"] = "json"
        data = self._request("POST", f"{self.url}/api/chat", json=body)
        return data["message"]["content"]


class AnthropicProvider(AIProvider):
    key, label = "anthropic", "Claude (Anthropic)"
    base_url = "https://api.anthropic.com/v1"

    def __init__(self, api_key: str, model: str = "", client: httpx.Client | None = None):
        super().__init__(model, client)
        if not api_key:
            raise AIError("Mangler API-nøkkel for Claude.")
        self.headers = {"x-api-key": api_key, "anthropic-version": "2023-06-01"}

    def list_models(self) -> list[str]:
        data = self._request("GET", f"{self.base_url}/models", headers=self.headers, params={"limit": 100})
        return [m["id"] for m in data.get("data", [])]

    def complete(self, prompt: str, system: str | None = None, json: bool = False) -> str:
        body = {
            "model": self._require_model(),
            "max_tokens": 4096,
            "messages": [{"role": "user", "content": prompt}],
        }
        if system:
            body["system"] = system
        data = self._request("POST", f"{self.base_url}/messages", headers=self.headers, json=body)
        return "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")


class OpenAIProvider(AIProvider):
    key, label = "openai", "ChatGPT (OpenAI)"
    base_url = "https://api.openai.com/v1"
    _skip = ("embedding", "tts", "whisper", "dall-e", "moderation", "transcribe", "audio", "image", "realtime", "search")

    def __init__(self, api_key: str, model: str = "", client: httpx.Client | None = None):
        super().__init__(model, client)
        if not api_key:
            raise AIError("Mangler API-nøkkel for ChatGPT.")
        self.headers = {"Authorization": f"Bearer {api_key}"}

    def list_models(self) -> list[str]:
        data = self._request("GET", f"{self.base_url}/models", headers=self.headers)
        ids = [m["id"] for m in data.get("data", [])]
        return sorted(i for i in ids if not any(s in i for s in self._skip))

    def complete(self, prompt: str, system: str | None = None, json: bool = False) -> str:
        messages = ([{"role": "system", "content": system}] if system else []) + [
            {"role": "user", "content": prompt}
        ]
        body: dict = {"model": self._require_model(), "messages": messages}
        if json:
            body["response_format"] = {"type": "json_object"}
        data = self._request("POST", f"{self.base_url}/chat/completions", headers=self.headers, json=body)
        return data["choices"][0]["message"]["content"] or ""


class GeminiProvider(AIProvider):
    key, label = "gemini", "Gemini (Google)"
    base_url = "https://generativelanguage.googleapis.com/v1beta"

    def __init__(self, api_key: str, model: str = "", client: httpx.Client | None = None):
        super().__init__(model, client)
        if not api_key:
            raise AIError("Mangler API-nøkkel for Gemini.")
        self.headers = {"x-goog-api-key": api_key}

    def list_models(self) -> list[str]:
        data = self._request("GET", f"{self.base_url}/models", headers=self.headers, params={"pageSize": 1000})
        return sorted(
            m["name"].removeprefix("models/")
            for m in data.get("models", [])
            if "generateContent" in m.get("supportedGenerationMethods", [])
        )

    def complete(self, prompt: str, system: str | None = None, json: bool = False) -> str:
        body: dict = {"contents": [{"role": "user", "parts": [{"text": prompt}]}]}
        if system:
            body["systemInstruction"] = {"parts": [{"text": system}]}
        if json:
            body["generationConfig"] = {"responseMimeType": "application/json"}
        model = self._require_model().removeprefix("models/")
        data = self._request("POST", f"{self.base_url}/models/{model}:generateContent", headers=self.headers, json=body)
        candidates = data.get("candidates") or []
        if not candidates:
            raise AIError("Tomt svar fra Gemini.")
        return "".join(p.get("text", "") for p in candidates[0].get("content", {}).get("parts", []))


PROVIDERS: dict[str, type[AIProvider]] = {
    p.key: p for p in (OllamaProvider, AnthropicProvider, OpenAIProvider, GeminiProvider)
}


def build_provider(config, provider: str | None = None, client: httpx.Client | None = None) -> AIProvider:
    """Lager en leverandør fra lagret konfigurasjon (AIConfig)."""
    key = provider or config.provider
    model = config.model if key == config.provider else ""
    if key == "ollama":
        return OllamaProvider(config.ollama_url, model, client)
    if key == "anthropic":
        return AnthropicProvider(config.anthropic_api_key, model, client)
    if key == "openai":
        return OpenAIProvider(config.openai_api_key, model, client)
    if key == "gemini":
        return GeminiProvider(config.gemini_api_key, model, client)
    raise AIError(f"Ukjent AI-leverandør: {key}")
