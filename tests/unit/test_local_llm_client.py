"""
Unit tests for integrations/local_llm_client.py
Tests:
  - LocalLLMClient offline fallback behavior
  - Typed input and response model boundaries
"""
import logging
from unittest.mock import MagicMock, patch
import pytest
import requests
from pydantic import ValidationError
from integrations.local_llm_client import (
    DEFAULT_ENDPOINT_URL,
    LocalLLMClient,
    LLMAnalysisRequest,
    LLMAnalysisResponse,
)


class TestLocalLLMClient:
    def test_offline_fallback_deterministic(self):
        client = LocalLLMClient(endpoint_url="http://127.0.0.1:59999/unreachable", timeout=0.1)
        req = LLMAnalysisRequest(prompt="Audit access request for S001")
        resp = client.analyze(req)

        assert isinstance(resp, LLMAnalysisResponse)
        assert resp.success is True
        assert resp.is_fallback is True
        assert "[OFFLINE_FALLBACK]" in resp.response_text

    def test_request_model_bounds(self):
        req = LLMAnalysisRequest(prompt="Test prompt", max_tokens=100, temperature=0.5)
        assert req.max_tokens == 100
        assert req.temperature == 0.5

    def test_request_defaults_and_constraints(self):
        req = LLMAnalysisRequest(prompt="Audit check")
        assert req.system_instruction == "You are a HIAS security policy audit assistant."
        assert req.max_tokens == 256
        assert req.temperature == 0.0

        with pytest.raises(ValidationError):
            LLMAnalysisRequest()
        with pytest.raises(ValidationError):
            LLMAnalysisRequest(prompt="")
        with pytest.raises(ValidationError):
            LLMAnalysisRequest(prompt="ok", max_tokens=0)
        with pytest.raises(ValidationError):
            LLMAnalysisRequest(prompt="ok", max_tokens=4097)
        with pytest.raises(ValidationError):
            LLMAnalysisRequest(prompt="ok", temperature=-0.1)
        with pytest.raises(ValidationError):
            LLMAnalysisRequest(prompt="ok", temperature=1.1)

    def test_request_extra_fields_forbidden(self):
        with pytest.raises(ValidationError):
            LLMAnalysisRequest(prompt="Audit check", unknown_flag=True)

    def test_response_valid_defaults_missing_and_extra_forbidden(self):
        resp = LLMAnalysisResponse(success=True, response_text="OK", model="llama3:8b")
        assert resp.is_fallback is False
        assert resp.metadata == {}

        with pytest.raises(ValidationError):
            LLMAnalysisResponse(success=True, response_text="OK")
        with pytest.raises(ValidationError):
            LLMAnalysisResponse(
                success=True,
                response_text="OK",
                model="llama3:8b",
                unexpected="bad",
            )

    def test_successful_http_200_and_outgoing_payload(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"response": "  Policy check passed.  ", "eval_count": 42}

        client = LocalLLMClient(endpoint_url="http://127.0.0.1:11434/api/generate", model="llama3:8b", timeout=3.5)
        req = LLMAnalysisRequest(
            prompt="Audit access for S001",
            system_instruction="Strict auditor",
            max_tokens=128,
            temperature=0.2,
        )

        with patch("integrations.local_llm_client.requests.post", return_value=mock_resp) as mock_post:
            resp = client.analyze(req)

        mock_post.assert_called_once_with(
            "http://127.0.0.1:11434/api/generate",
            json={
                "model": "llama3:8b",
                "prompt": "Audit access for S001",
                "system": "Strict auditor",
                "stream": False,
                "options": {
                    "temperature": 0.2,
                    "num_predict": 128,
                },
            },
            timeout=3.5,
        )
        assert resp.success is True
        assert resp.is_fallback is False
        assert resp.response_text == "Policy check passed."
        assert resp.model == "llama3:8b"
        assert resp.metadata == {"eval_count": 42}

    @pytest.mark.parametrize("status_code", [404, 500, 503])
    def test_http_error_statuses_trigger_fallback_with_status_reason(self, status_code):
        mock_resp = MagicMock()
        mock_resp.status_code = status_code

        client = LocalLLMClient(endpoint_url="http://127.0.0.1:11434/api/generate")
        req = LLMAnalysisRequest(prompt="Audit S001")

        with patch("integrations.local_llm_client.requests.post", return_value=mock_resp):
            resp = client.analyze(req)

        assert resp.success is True
        assert resp.is_fallback is True
        assert resp.model == "llama3:8b-offline-stub"
        assert "[OFFLINE_FALLBACK]" in resp.response_text
        assert f"({len(req.prompt)} chars)" in resp.response_text
        assert str(status_code) in resp.metadata["reason"]
        assert "Endpoint unreachable" not in resp.metadata["reason"]

    def test_timeout_and_connection_errors_trigger_fallback(self):
        client = LocalLLMClient(endpoint_url="http://127.0.0.1:11434/api/generate")
        req = LLMAnalysisRequest(prompt="Audit timeout test")

        with patch("integrations.local_llm_client.requests.post", side_effect=requests.Timeout("timed out")):
            timeout_resp = client.analyze(req)
        assert timeout_resp.success is True
        assert timeout_resp.is_fallback is True
        assert "[OFFLINE_FALLBACK]" in timeout_resp.response_text
        assert "timed out" in timeout_resp.metadata["reason"].lower()

        with patch("integrations.local_llm_client.requests.post", side_effect=requests.ConnectionError("refused")):
            conn_resp = client.analyze(req)
        assert conn_resp.success is True
        assert conn_resp.is_fallback is True
        assert "[OFFLINE_FALLBACK]" in conn_resp.response_text
        assert "unreachable" in conn_resp.metadata["reason"].lower()

    def test_invalid_json_and_empty_body_trigger_fallback(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.side_effect = ValueError("Expecting value: line 1 column 1 (char 0)")

        client = LocalLLMClient(endpoint_url="http://127.0.0.1:11434/api/generate")
        req = LLMAnalysisRequest(prompt="Audit invalid JSON")

        with patch("integrations.local_llm_client.requests.post", return_value=mock_resp):
            resp = client.analyze(req)

        assert resp.success is True
        assert resp.is_fallback is True
        assert "[OFFLINE_FALLBACK]" in resp.response_text
        assert "json" in resp.metadata["reason"].lower()

    @pytest.mark.parametrize("non_dict_payload", [[], ["a"], "plain-text", 123, None])
    def test_non_dict_json_payloads_trigger_fallback(self, non_dict_payload):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = non_dict_payload

        client = LocalLLMClient(endpoint_url="http://127.0.0.1:11434/api/generate")
        req = LLMAnalysisRequest(prompt="Audit non-dict")

        with patch("integrations.local_llm_client.requests.post", return_value=mock_resp):
            resp = client.analyze(req)

        assert resp.success is True
        assert resp.is_fallback is True
        assert "[OFFLINE_FALLBACK]" in resp.response_text

    @pytest.mark.parametrize("bad_payload", [
        {},
        {"response": ""},
        {"response": "   "},
        {"response": None},
        {"response": 123},
        {"response": ["text"]},
    ])
    def test_missing_blank_null_or_non_string_response_values_trigger_fallback(self, bad_payload):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = bad_payload

        client = LocalLLMClient(endpoint_url="http://127.0.0.1:11434/api/generate")
        req = LLMAnalysisRequest(prompt="Audit malformed response field")

        with patch("integrations.local_llm_client.requests.post", return_value=mock_resp):
            resp = client.analyze(req)

        assert resp.success is True
        assert resp.is_fallback is True
        assert resp.response_text.startswith("[OFFLINE_FALLBACK]")

    @pytest.mark.parametrize("bad_eval_count", [-1, "10", None, True, 3.14, []])
    def test_invalid_eval_count_defaults_to_zero(self, bad_eval_count):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"response": "Valid response", "eval_count": bad_eval_count}

        client = LocalLLMClient(endpoint_url="http://127.0.0.1:11434/api/generate")
        req = LLMAnalysisRequest(prompt="Audit eval_count")

        with patch("integrations.local_llm_client.requests.post", return_value=mock_resp):
            resp = client.analyze(req)

        assert resp.success is True
        assert resp.is_fallback is False
        assert resp.response_text == "Valid response"
        assert resp.metadata["eval_count"] == 0

    @pytest.mark.parametrize("bad_request", [None, {"prompt": "hi"}, "prompt", 123])
    def test_invalid_request_argument_raises_type_error_before_http(self, bad_request):
        client = LocalLLMClient(endpoint_url="http://127.0.0.1:11434/api/generate")
        with patch("integrations.local_llm_client.requests.post") as mock_post:
            with pytest.raises(TypeError):
                client.analyze(bad_request)  # type: ignore[arg-type]
        mock_post.assert_not_called()

    @pytest.mark.parametrize("blank_prompt", ["   ", "\t\n"])
    def test_whitespace_only_prompt_rejected(self, blank_prompt):
        with pytest.raises(ValidationError):
            LLMAnalysisRequest(prompt=blank_prompt)

    @pytest.mark.parametrize("bad_timeout", [0, 0.0, -1.5, float("nan"), float("inf"), True, "2.0"])
    def test_invalid_timeout_raises_value_error(self, bad_timeout):
        with pytest.raises(ValueError):
            LocalLLMClient(endpoint_url="http://127.0.0.1:11434/api/generate", timeout=bad_timeout)  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_url", [
        "",
        "   ",
        "ftp://localhost:11434/api",
        "not-a-url",
        "http://",
        "http:///api/generate",
        "http://:8080/api/generate",
        "http://user:pass@/api/generate",
        "http://local host:11434/api/generate",
        "http://localhost:invalid/api/generate",
        "http://localhost:/api/generate",
        "http://localhost:-1/api/generate",
        "http://localhost:80:80/api/generate",
        "http://localhost:0/api/generate",
        "http://localhost:65536/api/generate",
        "http://127.0.0.1:99999/unreachable",
        "http://[::1/api/generate",
        "http://[::1]:bad/api/generate",
    ])
    def test_invalid_endpoint_url_raises_value_error(self, bad_url):
        with pytest.raises(ValueError):
            LocalLLMClient(endpoint_url=bad_url)

    @pytest.mark.parametrize("valid_url,expected_host", [
        ("http://127.0.0.1:11434/api/generate", "127.0.0.1:11434"),
        ("https://llm.example.com/api/generate", "llm.example.com"),
        ("https://llm.example.com:8443/api/generate", "llm.example.com:8443"),
        ("http://localhost:1/api", "localhost:1"),
        ("http://localhost:65535/api", "localhost:65535"),
        ("http://[::1]:11434/api/generate", "[::1]:11434"),
        ("https://user:secret@localhost:443/api/generate", "localhost:443"),
    ])
    def test_valid_http_https_endpoint_urls_accepted_and_host_sanitized(self, valid_url, expected_host):
        client = LocalLLMClient(endpoint_url=valid_url)
        assert client.endpoint_url == valid_url
        assert client._safe_host == expected_host

    @pytest.mark.parametrize("empty_env_url", ["", "   "])
    def test_empty_local_llm_url_env_falls_back_to_default(self, monkeypatch, empty_env_url):
        monkeypatch.setenv("LOCAL_LLM_URL", empty_env_url)
        client = LocalLLMClient()
        assert client.endpoint_url == DEFAULT_ENDPOINT_URL

    def test_logging_warning_without_leaking_sensitive_prompt_or_credentials(self, caplog):
        secret_prompt = "TOP_SECRET_RESIDENT_INCIDENT_DATA_98765"
        secret_system = "CONFIDENTIAL_SYSTEM_INSTRUCTION_XYZ"
        client = LocalLLMClient(endpoint_url="http://user:secretpass@127.0.0.1:11434/api/generate")
        req = LLMAnalysisRequest(prompt=secret_prompt, system_instruction=secret_system)

        mock_resp = MagicMock()
        mock_resp.status_code = 502

        with caplog.at_level(logging.WARNING, logger="integrations.local_llm_client"):
            with patch("integrations.local_llm_client.requests.post", return_value=mock_resp):
                resp = client.analyze(req)

        assert resp.is_fallback is True
        assert len(caplog.records) == 1
        log_output = caplog.text
        assert "502" in log_output
        assert "127.0.0.1:11434" in log_output
        assert secret_prompt not in log_output
        assert secret_system not in log_output
        assert "secretpass" not in log_output

    def test_unexpected_programming_error_not_swallowed(self):
        client = LocalLLMClient(endpoint_url="http://127.0.0.1:11434/api/generate")
        req = LLMAnalysisRequest(prompt="Audit runtime error")

        with patch("integrations.local_llm_client.requests.post", side_effect=RuntimeError("unexpected bug")):
            with pytest.raises(RuntimeError, match="unexpected bug"):
                client.analyze(req)
