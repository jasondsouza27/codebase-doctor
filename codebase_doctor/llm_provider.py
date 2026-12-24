"""
LLM providers.

All providers expose generate(prompt, system_prompt) -> str and raise LLMError
on failure. OfflineProvider means "no LLM": callers check `.offline` and fall
back to deterministic output instead of calling generate().

Models can be overridden with CODEBASE_DOCTOR_MODEL or the model_name argument.
"""

import os
from abc import ABC, abstractmethod
from typing import Dict, Optional, Tuple

try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass


class LLMError(RuntimeError):
    """Raised when a provider is misconfigured or its API call fails."""


class BaseLLMProvider(ABC):
    offline = False
    name = "llm"

    @abstractmethod
    def generate(self, prompt: str, system_prompt: Optional[str] = None) -> str:
        ...

    def is_available(self) -> Tuple[bool, str]:
        return True, "Ready"


class OfflineProvider(BaseLLMProvider):
    """No model configured. Analysis features work; free-text answers come from the graph."""

    offline = True
    name = "offline"

    def generate(self, prompt: str, system_prompt: Optional[str] = None) -> str:
        raise LLMError("No LLM configured (set an API key or choose a provider).")

    def is_available(self) -> Tuple[bool, str]:
        return True, "Offline (graph-only answers)"


# Kept for backwards compatibility with older imports.
OfflineDoctorEngine = OfflineProvider


def _post_json(url: str, headers: Dict[str, str], payload: dict, timeout: float) -> dict:
    import httpx

    try:
        resp = httpx.post(url, headers=headers, json=payload, timeout=timeout)
    except httpx.HTTPError as exc:
        raise LLMError(f"Request to {url} failed: {exc}") from exc
    if resp.status_code != 200:
        raise LLMError(f"HTTP {resp.status_code} from {url}: {resp.text[:500]}")
    return resp.json()


class OpenAICompatibleProvider(BaseLLMProvider):
    """Any /chat/completions endpoint: OpenAI, Groq, Ollama, LM Studio, vLLM, ..."""

    def __init__(self, name: str, base_url: str, model: str, api_key: Optional[str], key_env: Optional[str] = None):
        self.name = name
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key
        self.key_env = key_env

    def is_available(self) -> Tuple[bool, str]:
        if self.key_env and not self.api_key:
            return False, f"Missing {self.key_env}"
        return True, f"{self.name} ({self.model})"

    def generate(self, prompt: str, system_prompt: Optional[str] = None) -> str:
        if self.key_env and not self.api_key:
            raise LLMError(f"Missing {self.key_env}")
        messages = []
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        data = _post_json(
            f"{self.base_url}/chat/completions",
            headers,
            {"model": self.model, "messages": messages, "temperature": 0.2},
            timeout=60.0,
        )
        try:
            return data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"Unexpected response shape from {self.name}: {data}") from exc


class OllamaProvider(OpenAICompatibleProvider):
    def __init__(self, base_url: str = "http://localhost:11434", model: str = "qwen2.5-coder"):
        super().__init__("Ollama", f"{base_url.rstrip('/')}/v1", model, api_key=None)
        self.root_url = base_url.rstrip("/")

    def is_available(self) -> Tuple[bool, str]:
        import httpx

        try:
            resp = httpx.get(f"{self.root_url}/api/tags", timeout=1.5)
        except httpx.HTTPError:
            return False, f"Ollama not reachable at {self.root_url}"
        if resp.status_code != 200:
            return False, f"Ollama HTTP {resp.status_code}"
        return True, f"Ollama ({self.model})"


class AnthropicProvider(BaseLLMProvider):
    name = "Anthropic"

    def __init__(self, api_key: Optional[str] = None, model: str = "claude-sonnet-5-5"):
        self.api_key = api_key or os.getenv("ANTHROPIC_API_KEY")
        self.model = model

    def is_available(self) -> Tuple[bool, str]:
        return (True, f"Anthropic ({self.model})") if self.api_key else (False, "Missing ANTHROPIC_API_KEY")

    def generate(self, prompt: str, system_prompt: Optional[str] = None) -> str:
        if not self.api_key:
            raise LLMError("Missing ANTHROPIC_API_KEY")
        payload = {
            "model": self.model,
            "max_tokens": 4096,
            "messages": [{"role": "user", "content": prompt}],
        }
        if system_prompt:
            payload["system"] = system_prompt
        data = _post_json(
            "https://api.anthropic.com/v1/messages",
            {"x-api-key": self.api_key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
            payload,
            timeout=120.0,
        )
        text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        if not text:
            raise LLMError(f"Empty response from Anthropic: {data}")
        return text


class GeminiProvider(BaseLLMProvider):
    name = "Gemini"

    def __init__(self, api_key: Optional[str] = None, model: str = "gemini-2.5-flash"):
        self.api_key = api_key or os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
        self.model = model

    def is_available(self) -> Tuple[bool, str]:
        return (True, f"Gemini ({self.model})") if self.api_key else (False, "Missing GEMINI_API_KEY")

    def generate(self, prompt: str, system_prompt: Optional[str] = None) -> str:
        if not self.api_key:
            raise LLMError("Missing GEMINI_API_KEY")
        payload = {
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.2},
        }
        if system_prompt:
            payload["systemInstruction"] = {"parts": [{"text": system_prompt}]}
        data = _post_json(
            f"https://generativelanguage.googleapis.com/v1beta/models/{self.model}:generateContent",
            {"Content-Type": "application/json", "x-goog-api-key": self.api_key},
            payload,
            timeout=60.0,
        )
        try:
            return "".join(p.get("text", "") for p in data["candidates"][0]["content"]["parts"])
        except (KeyError, IndexError, TypeError) as exc:
            raise LLMError(f"Unexpected response shape from Gemini: {data}") from exc


def _openai(api_key: Optional[str], model: Optional[str]) -> OpenAICompatibleProvider:
    return OpenAICompatibleProvider(
        "OpenAI",
        os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1"),
        model or "gpt-5-mini",
        api_key or os.getenv("OPENAI_API_KEY"),
        key_env="OPENAI_API_KEY",
    )


def _groq(api_key: Optional[str], model: Optional[str]) -> OpenAICompatibleProvider:
    return OpenAICompatibleProvider(
        "Groq",
        "https://api.groq.com/openai/v1",
        model or "openai/gpt-oss-120b",
        api_key or os.getenv("GROQ_API_KEY"),
        key_env="GROQ_API_KEY",
    )


def get_llm_provider(
    provider_name: str = "auto",
    api_key: Optional[str] = None,
    model_name: Optional[str] = None,
) -> BaseLLMProvider:
    """
    Returns a provider by name ("anthropic", "openai", "groq", "gemini",
    "ollama", "offline") or, for "auto", the first one with credentials in the
    environment. Falls back to OfflineProvider.
    """
    name = (provider_name or "auto").lower().strip()
    model = model_name or os.getenv("CODEBASE_DOCTOR_MODEL") or None

    if "anthropic" in name or "claude" in name:
        return AnthropicProvider(api_key, model or "claude-sonnet-5-5")
    if "openai" in name:
        return _openai(api_key, model)
    if "groq" in name:
        return _groq(api_key, model)
    if "gemini" in name or "google" in name:
        return GeminiProvider(api_key, model or "gemini-2.5-flash")
    if "ollama" in name:
        return OllamaProvider(os.getenv("OLLAMA_HOST", "http://localhost:11434"), model or "qwen2.5-coder")
    if name == "offline":
        return OfflineProvider()

    if os.getenv("ANTHROPIC_API_KEY"):
        return AnthropicProvider(model=model or "claude-sonnet-5-5")
    if os.getenv("OPENAI_API_KEY"):
        return _openai(None, model)
    if os.getenv("GROQ_API_KEY"):
        return _groq(None, model)
    if os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY"):
        return GeminiProvider(model=model or "gemini-2.5-flash")
    return OfflineProvider()
