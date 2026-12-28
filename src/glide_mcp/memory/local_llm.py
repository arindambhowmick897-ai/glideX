"""Pluggable CPU-friendly local LLM adapter for rolling state summarization.

Backends supported:
- deterministic: 0 MB extra RAM, <1ms on any CPU (default for weak systems)
- ollama: local Ollama server (e.g. qwen2.5:1.5b, llama3.2:1b)
- openai_compat: LM Studio / llama-server / vLLM local endpoint
- llama_cpp: direct GGUF execution via optional llama-cpp-python

Always falls back gracefully to deterministic compression if the local model is
offline, slow, or returns empty output.
"""

from __future__ import annotations

from typing import Protocol

import httpx

from glide_mcp.config import GlideConfig


class LocalLLMBackend(Protocol):
    name: str

    def summarize(self, prompt: str, max_tokens: int = 160) -> str | None: ...


class DeterministicBackend:
    """Zero-overhead backend signaling caller to use deterministic state compression."""

    name = "deterministic"

    def summarize(self, prompt: str, max_tokens: int = 160) -> str | None:
        return None


class OllamaBackend:
    """Local Ollama HTTP adapter tuned for fast 1B-3B CPU models."""

    def __init__(self, base_url: str, model: str, timeout: float = 4.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.name = f"ollama:{model}"

    def summarize(self, prompt: str, max_tokens: int = 160, format_json: bool = False) -> str | None:
        payload: dict = {
            "model": self.model,
            "prompt": prompt,
            "stream": False,
            "keep_alive": "5m",
            "options": {
                "num_predict": max_tokens,
                "temperature": 0.1,
                "num_thread": 2,
            },
        }
        if format_json:
            payload["format"] = "json"
        try:
            resp = httpx.post(
                f"{self.base_url}/api/generate",
                json=payload,
                timeout=self.timeout,
            )
            resp.raise_for_status()
            data = resp.json()
            text = (data.get("response") or "").strip()
            return text or None
        except Exception:
            return None


class OpenAICompatBackend:
    """Local OpenAI-compatible server adapter (LM Studio, llama-server, etc.)."""

    def __init__(self, base_url: str, model: str, timeout: float = 4.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.timeout = timeout
        self.name = f"openai_compat:{model}"

    def summarize(self, prompt: str, max_tokens: int = 160) -> str | None:
        try:
            resp = httpx.post(
                f"{self.base_url}/chat/completions",
                json={
                    "model": self.model,
                    "messages": [
                        {
                            "role": "system",
                            "content": "Compress desktop automation state into 3-5 ultra-concise bullet lines.",
                        },
                        {"role": "user", "content": prompt},
                    ],
                    "max_tokens": max_tokens,
                    "temperature": 0.1,
                },
                timeout=self.timeout,
            )
            resp.raise_for_status()
            data = resp.json()
            choices = data.get("choices") or []
            if not choices:
                return None
            text = (choices[0].get("message", {}).get("content") or "").strip()
            return text or None
        except Exception:
            return None


class LlamaCppBackend:
    """Optional in-process GGUF adapter via llama-cpp-python."""

    def __init__(self, model_path: str) -> None:
        self.model_path = model_path
        self.name = "llama_cpp"
        self._llm = None

    def _ensure_loaded(self) -> bool:
        if self._llm is not None:
            return True
        if not self.model_path:
            return False
        try:
            from llama_cpp import Llama

            self._llm = Llama(model_path=self.model_path, n_ctx=2048, n_threads=4, verbose=False)
            return True
        except Exception:
            return False

    def summarize(self, prompt: str, max_tokens: int = 160) -> str | None:
        if not self._ensure_loaded():
            return None
        try:
            out = self._llm(prompt, max_tokens=max_tokens, temperature=0.1, stop=["\n\n\n"])
            text = (out["choices"][0]["text"] or "").strip()
            return text or None
        except Exception:
            return None


def create_local_llm(config: GlideConfig) -> LocalLLMBackend:
    """Instantiate the configured CPU-friendly local LLM backend."""
    backend = (config.llm_backend or "auto").lower()
    if backend in ("auto", "ollama"):
        return OllamaBackend(
            base_url=config.ollama_url,
            model=config.ollama_model,
            timeout=config.llm_timeout_seconds,
        )
    if backend == "openai_compat":
        return OpenAICompatBackend(
            base_url=config.openai_compat_url,
            model=config.openai_compat_model,
            timeout=config.llm_timeout_seconds,
        )
    if backend == "llama_cpp":
        return LlamaCppBackend(model_path=config.llama_cpp_model_path)
    return DeterministicBackend()
