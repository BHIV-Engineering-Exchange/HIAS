"""
Unit tests for security/middleware.py
Tests:
  - ErrorBoundaryMiddleware captures unhandled exceptions and prevents crashes
  - Security headers (X-Trace-ID, X-Content-Type-Options: nosniff, X-Frame-Options: DENY) across all responses
  - Trace ID resolution, validation, propagation, and body/header consistency
  - Standalone validation and HTTP exception handlers
"""
import json
import logging
import uuid
import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.testclient import TestClient
from pydantic import BaseModel, field_validator
from starlette.exceptions import HTTPException as StarletteHTTPException
from security.middleware import (
    _resolve_trace_id,
    http_exception_handler,
    install_security_middlewares,
    validation_exception_handler,
)


class CustomValidatedInput(BaseModel):
    code: str

    @field_validator("code")
    @classmethod
    def _reject_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("code must not be blank")
        return value


@pytest.fixture
def error_app():
    test_app = FastAPI()
    install_security_middlewares(test_app)

    @test_app.get("/trigger-crash")
    def trigger_crash():
        raise RuntimeError("Simulated unexpected server crash: secret_db_password=12345")

    @test_app.get("/normal")
    def normal():
        return {"ok": True}

    @test_app.post("/validate-custom")
    def validate_custom(payload: CustomValidatedInput):
        return {"code": payload.code}

    @test_app.get("/unauthorized")
    def unauthorized():
        raise HTTPException(
            status_code=401,
            detail="Authentication required",
            headers={"WWW-Authenticate": "Bearer"},
        )

    @test_app.get("/rate-limited")
    def rate_limited():
        raise HTTPException(
            status_code=429,
            detail="Too many requests",
            headers={"Retry-After": "30"},
        )

    @test_app.get("/not-found")
    def not_found():
        raise HTTPException(status_code=404, detail="Item missing")

    return test_app


def _make_request(headers: list[tuple[bytes, bytes]] | None = None) -> Request:
    scope = {
        "type": "http",
        "method": "GET",
        "path": "/unit-test",
        "headers": headers or [],
    }
    return Request(scope)


class TestSecurityMiddleware:
    def test_error_boundary_catches_unhandled_crash(self, error_app, caplog):
        client = TestClient(error_app, raise_server_exceptions=False)
        with caplog.at_level(logging.ERROR, logger="security.middleware"):
            resp = client.get("/trigger-crash")

        assert resp.status_code == 500
        data = resp.json()
        assert data["error"] == "InternalServerError"
        assert data["detail"] == "An internal error occurred, captured by the error boundary."
        assert "trace_id" in data
        assert "error_type" not in data
        assert "RuntimeError" not in resp.text
        assert "secret_db_password" not in resp.text
        assert "Traceback" not in resp.text

        assert resp.headers.get("x-content-type-options") == "nosniff"
        assert resp.headers.get("x-frame-options") == "DENY"
        assert resp.headers.get("x-trace-id") == data["trace_id"]
        assert uuid.UUID(data["trace_id"]).version == 4

        assert len(caplog.records) == 1
        assert data["trace_id"] in caplog.text

    def test_normal_response_includes_security_headers(self, error_app):
        client = TestClient(error_app)
        resp = client.get("/normal")
        assert resp.status_code == 200
        assert resp.headers.get("x-content-type-options") == "nosniff"
        assert resp.headers.get("x-frame-options") == "DENY"
        trace_id = resp.headers.get("x-trace-id")
        assert trace_id is not None
        assert uuid.UUID(trace_id).version == 4

    def test_valid_incoming_trace_id_propagated(self, error_app):
        client = TestClient(error_app)
        incoming = "trace_abc-123.v1:01"
        resp = client.get("/normal", headers={"X-Trace-ID": incoming})
        assert resp.status_code == 200
        assert resp.headers.get("x-trace-id") == incoming
        assert resp.headers.get("x-content-type-options") == "nosniff"
        assert resp.headers.get("x-frame-options") == "DENY"

    def test_422_validation_error_headers_and_trace_consistency(self, error_app):
        client = TestClient(error_app, raise_server_exceptions=False)
        resp = client.post("/validate-custom", json={})
        assert resp.status_code == 422
        data = resp.json()
        assert data["error"] == "ValidationError"
        assert resp.headers.get("x-content-type-options") == "nosniff"
        assert resp.headers.get("x-frame-options") == "DENY"
        assert resp.headers.get("x-trace-id") == data["trace_id"]
        assert uuid.UUID(data["trace_id"]).version == 4

    def test_custom_pydantic_validator_value_error_serializes_as_422(self, error_app):
        client = TestClient(error_app, raise_server_exceptions=False)
        resp = client.post("/validate-custom", json={"code": "   "})
        assert resp.status_code == 422
        data = resp.json()
        assert data["error"] == "ValidationError"
        assert isinstance(data["detail"], list)
        assert resp.headers.get("x-content-type-options") == "nosniff"
        assert resp.headers.get("x-frame-options") == "DENY"
        assert resp.headers.get("x-trace-id") == data["trace_id"]

    def test_http_404_and_401_and_429_preserve_headers_and_trace(self, error_app):
        client = TestClient(error_app, raise_server_exceptions=False)

        r404 = client.get("/not-found")
        assert r404.status_code == 404
        d404 = r404.json()
        assert d404["error"] == "HTTPException"
        assert r404.headers.get("x-content-type-options") == "nosniff"
        assert r404.headers.get("x-frame-options") == "DENY"
        assert r404.headers.get("x-trace-id") == d404["trace_id"]

        r401 = client.get("/unauthorized", headers={"X-Trace-ID": "auth-trace-01"})
        assert r401.status_code == 401
        d401 = r401.json()
        assert r401.headers.get("www-authenticate") == "Bearer"
        assert r401.headers.get("x-content-type-options") == "nosniff"
        assert r401.headers.get("x-frame-options") == "DENY"
        assert r401.headers.get("x-trace-id") == "auth-trace-01"
        assert d401["trace_id"] == "auth-trace-01"

        r429 = client.get("/rate-limited")
        assert r429.status_code == 429
        assert r429.headers.get("retry-after") == "30"
        assert r429.headers.get("x-content-type-options") == "nosniff"
        assert r429.headers.get("x-frame-options") == "DENY"
        assert r429.headers.get("x-trace-id") == r429.json()["trace_id"]

    def test_standalone_exception_handlers_apply_headers_without_middleware(self):
        req_val = _make_request()
        exc_val = RequestValidationError(
            errors=[{"loc": ("body", "x"), "msg": "bad", "type": "value_error", "ctx": {"error": ValueError("bad")}}]
        )
        resp_val = validation_exception_handler(req_val, exc_val)
        body_val = json.loads(resp_val.body)
        assert resp_val.status_code == 422
        assert resp_val.headers.get("x-content-type-options") == "nosniff"
        assert resp_val.headers.get("x-frame-options") == "DENY"
        assert resp_val.headers.get("x-trace-id") == body_val["trace_id"]
        assert uuid.UUID(body_val["trace_id"]).version == 4

        req_http = _make_request([(b"x-trace-id", b"standalone-trace-9")])
        exc_http = StarletteHTTPException(
            status_code=401,
            detail="Unauthorized",
            headers={"WWW-Authenticate": "Bearer", "Retry-After": "15"},
        )
        resp_http = http_exception_handler(req_http, exc_http)
        body_http = json.loads(resp_http.body)
        assert resp_http.status_code == 401
        assert resp_http.headers.get("www-authenticate") == "Bearer"
        assert resp_http.headers.get("retry-after") == "15"
        assert resp_http.headers.get("x-content-type-options") == "nosniff"
        assert resp_http.headers.get("x-frame-options") == "DENY"
        assert resp_http.headers.get("x-trace-id") == "standalone-trace-9"
        assert body_http["trace_id"] == "standalone-trace-9"

    @pytest.mark.parametrize("bad_trace_id", [
        "",
        "   ",
        "a" * 129,
        "<script>alert(1)</script>",
        "bad trace id",
        "bad/trace",
        "bad;trace",
    ])
    def test_invalid_trace_ids_rejected_and_replaced_with_uuid_via_http(self, error_app, bad_trace_id):
        client = TestClient(error_app)
        resp = client.get("/normal", headers={"X-Trace-ID": bad_trace_id})
        assert resp.status_code == 200
        resolved = resp.headers.get("x-trace-id")
        assert resolved is not None
        assert resolved != bad_trace_id
        assert uuid.UUID(resolved).version == 4

    @pytest.mark.parametrize("crlf_or_control_id", [
        "bad\r\nid",
        "bad\nid",
        "bad\rid",
        "abc\n",
        "bad\x00id",
    ])
    def test_crlf_and_control_char_trace_ids_replaced_with_uuid(self, crlf_or_control_id):
        req = _make_request([(b"x-trace-id", crlf_or_control_id.encode("utf-8"))])
        resolved = _resolve_trace_id(req)
        assert resolved != crlf_or_control_id
        assert uuid.UUID(resolved).version == 4
        assert req.state.trace_id == resolved

    def test_server_side_crash_does_not_log_sensitive_headers_or_payload(self, error_app, caplog):
        client = TestClient(error_app, raise_server_exceptions=False)
        with caplog.at_level(logging.ERROR, logger="security.middleware"):
            resp = client.get(
                "/trigger-crash",
                headers={
                    "Authorization": "Bearer TOP_SECRET_TOKEN_XYZ",
                    "X-Trace-ID": "safe-trace-99",
                },
            )
        assert resp.status_code == 500
        assert resp.headers.get("x-trace-id") == "safe-trace-99"
        assert "safe-trace-99" in caplog.text
        assert "TOP_SECRET_TOKEN_XYZ" not in caplog.text
