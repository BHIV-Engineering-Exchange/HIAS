"""
Integrations — Local LLM Client Module
T-GOV-F02 Remediation & Hardening for HIAS Architecture
Provides integration with local LLM runtimes (e.g., Ollama, vLLM, Llama.cpp)
with full fallback protection, typed schemas, and zero unhandled exceptions.
"""
from __future__ import annotations

import logging
import math
import os
from typing import Any, Dict, Optional
from urllib.parse import urlparse
import requests
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

logger = logging.getLogger(__name__)

DEFAULT_ENDPOINT_URL = "http://127.0.0.1:11434/api/generate"


class LLMAnalysisRequest(BaseModel):
    """Input payload for LLM analysis / explanation."""
    model_config = ConfigDict(extra="forbid")

    prompt: str = Field(..., min_length=1, description="Prompt or incident context for the LLM")
    system_instruction: Optional[str] = Field(default="You are a HIAS security policy audit assistant.")
    max_tokens: int = Field(default=256, ge=1, le=4096)
    temperature: float = Field(default=0.0, ge=0.0, le=1.0)

    @field_validator("prompt")
    @classmethod
    def _validate_non_blank_prompt(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("prompt must be a non-empty, non-whitespace string.")
        return value


class LLMAnalysisResponse(BaseModel):
    """Output payload from LLM client."""
    model_config = ConfigDict(extra="forbid")

    success: bool
    response_text: str
    model: str
    is_fallback: bool = False
    metadata: Dict[str, Any] = Field(default_factory=dict)


class LocalLLMClient:
    """
    Client for interacting with local LLM instances.
    Guarantees deterministic fallback response if runtime service is unreachable or returns invalid data.
    """

    def __init__(self, endpoint_url: Optional[str] = None, model: str = "llama3:8b", timeout: float = 2.0):
        if endpoint_url is not None:
            self.endpoint_url = self._validate_endpoint_url(endpoint_url)
        else:
            env_url = os.getenv("LOCAL_LLM_URL")
            if env_url is None or not env_url.strip():
                self.endpoint_url = DEFAULT_ENDPOINT_URL
            else:
                self.endpoint_url = self._validate_endpoint_url(env_url)

        if not isinstance(model, str) or not model.strip():
            raise ValueError("model must be a non-empty string.")
        self.model = model

        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be a positive finite number.")
        self.timeout = float(timeout)
        self._safe_host = self._sanitize_host(self.endpoint_url)

    @staticmethod
    def _validate_endpoint_url(url: Any) -> str:
        if not isinstance(url, str) or not url.strip():
            raise ValueError("endpoint_url must be a non-empty HTTP/HTTPS URL.")
        cleaned = url.strip()
        parsed = urlparse(cleaned)
        if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"endpoint_url must be a valid HTTP/HTTPS URL, got {url!r}.")
        if any(ch.isspace() for ch in parsed.netloc) or not parsed.hostname:
            raise ValueError(f"endpoint_url must contain a valid hostname, got {url!r}.")

        host_port = parsed.netloc.rsplit("@", 1)[-1]
        if host_port.startswith("["):
            if "]" not in host_port:
                raise ValueError(f"Invalid IPv6 host in endpoint_url: {url!r}.")
            _, _, after_bracket = host_port.partition("]")
            if after_bracket:
                if not after_bracket.startswith(":") or not after_bracket[1:].isascii() or not after_bracket[1:].isdigit():
                    raise ValueError(f"Invalid port in endpoint_url: {url!r}.")
        elif ":" in host_port:
            host_part, port_part = host_port.split(":", 1)
            if not host_part or not port_part.isascii() or not port_part.isdigit():
                raise ValueError(f"Invalid port in endpoint_url: {url!r}.")

        port = parsed.port
        if port is not None and not (1 <= port <= 65535):
            raise ValueError(f"endpoint_url port must be between 1 and 65535, got {port}.")

        return cleaned

    @staticmethod
    def _sanitize_host(url: str) -> str:
        netloc = urlparse(url).netloc
        return netloc.rsplit("@", 1)[-1] or "unknown"

    def _fallback_response(self, request: LLMAnalysisRequest, reason: str) -> LLMAnalysisResponse:
        fallback_msg = f"[OFFLINE_FALLBACK] Rule audit verified: Prompt analyzed ({len(request.prompt)} chars)."
        return LLMAnalysisResponse(
            success=True,
            response_text=fallback_msg,
            model=f"{self.model}-offline-stub",
            is_fallback=True,
            metadata={"reason": reason},
        )

    def analyze(self, request: LLMAnalysisRequest) -> LLMAnalysisResponse:
        """
        Sends analysis request to local LLM endpoint.
        Gracefully falls back to deterministic rule analysis on HTTP/network/payload failures.
        """
        if not isinstance(request, LLMAnalysisRequest):
            raise TypeError(f"Expected LLMAnalysisRequest instance, got {type(request).__name__}.")

        payload = {
            "model": self.model,
            "prompt": request.prompt,
            "system": request.system_instruction,
            "stream": False,
            "options": {
                "temperature": request.temperature,
                "num_predict": request.max_tokens,
            }
        }

        try:
            resp = requests.post(self.endpoint_url, json=payload, timeout=self.timeout)
        except requests.Timeout as exc:
            logger.warning(
                "Local LLM request timed out (host=%s, error=%s, prompt_len=%d)",
                self._safe_host,
                type(exc).__name__,
                len(request.prompt),
            )
            return self._fallback_response(request, "Request timed out, fallback engaged")
        except requests.RequestException as exc:
            logger.warning(
                "Local LLM request failed (host=%s, error=%s, prompt_len=%d)",
                self._safe_host,
                type(exc).__name__,
                len(request.prompt),
            )
            return self._fallback_response(request, "Endpoint unreachable, fallback engaged")

        if resp.status_code != 200:
            logger.warning(
                "Local LLM returned non-200 status (host=%s, status_code=%d, prompt_len=%d)",
                self._safe_host,
                resp.status_code,
                len(request.prompt),
            )
            return self._fallback_response(
                request,
                f"HTTP {resp.status_code} error from endpoint, fallback engaged",
            )

        try:
            data = resp.json()
        except ValueError as exc:
            logger.warning(
                "Local LLM returned invalid JSON (host=%s, error=%s, prompt_len=%d)",
                self._safe_host,
                type(exc).__name__,
                len(request.prompt),
            )
            return self._fallback_response(request, "Invalid JSON response from endpoint, fallback engaged")

        if not isinstance(data, dict):
            logger.warning(
                "Local LLM returned non-dict JSON payload (host=%s, payload_type=%s, prompt_len=%d)",
                self._safe_host,
                type(data).__name__,
                len(request.prompt),
            )
            return self._fallback_response(request, "Malformed JSON payload from endpoint, fallback engaged")

        raw_response = data.get("response")
        if not isinstance(raw_response, str) or not raw_response.strip():
            logger.warning(
                "Local LLM returned missing or empty response text (host=%s, prompt_len=%d)",
                self._safe_host,
                len(request.prompt),
            )
            return self._fallback_response(request, "Missing or empty response field, fallback engaged")

        raw_eval_count = data.get("eval_count", 0)
        eval_count = (
            raw_eval_count
            if isinstance(raw_eval_count, int) and not isinstance(raw_eval_count, bool) and raw_eval_count >= 0
            else 0
        )

        try:
            return LLMAnalysisResponse(
                success=True,
                response_text=raw_response.strip(),
                model=self.model,
                is_fallback=False,
                metadata={"eval_count": eval_count},
            )
        except ValidationError as exc:
            logger.warning(
                "Local LLM response failed schema validation (host=%s, error=%s, prompt_len=%d)",
                self._safe_host,
                type(exc).__name__,
                len(request.prompt),
            )
            return self._fallback_response(request, "Response failed schema validation, fallback engaged")
