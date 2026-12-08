"""
Security & Middleware Module
T-GOV-F02 Remediation & Hardening for HIAS Architecture
Implements comprehensive error boundary protection, standardized exception handlers,
and security headers to guarantee zero unhandled 500 exceptions on malformed inputs.
"""
from __future__ import annotations

import logging
import re
import uuid
from typing import Callable
from fastapi import FastAPI, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import Response

logger = logging.getLogger(__name__)

_TRACE_ID_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{1,128}\Z")


def _resolve_trace_id(request: Request) -> str:
    """
    Resolves and validates a safe request trace ID.
    Reuses request.state.trace_id when already set; otherwise validates the incoming
    X-Trace-ID header or generates a fresh UUID4, storing it on request.state.trace_id.
    """
    existing = getattr(request.state, "trace_id", None)
    if isinstance(existing, str) and _TRACE_ID_PATTERN.fullmatch(existing):
        return existing

    incoming = request.headers.get("X-Trace-ID")
    if isinstance(incoming, str) and _TRACE_ID_PATTERN.fullmatch(incoming):
        resolved = incoming
    else:
        resolved = str(uuid.uuid4())

    request.state.trace_id = resolved
    return resolved


def _apply_security_headers(response: Response, trace_id: str) -> Response:
    """Applies standard trace and security headers consistently to any response."""
    response.headers["X-Trace-ID"] = trace_id
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    return response


class ErrorBoundaryMiddleware(BaseHTTPMiddleware):
    """
    Middleware that captures all uncaught exceptions in the request pipeline.
    Prevents crash dumps or raw tracebacks from escaping, ensuring strict error boundary protection.
    """

    async def dispatch(self, request: Request, call_next: Callable):
        trace_id = _resolve_trace_id(request)
        try:
            response = await call_next(request)
            return _apply_security_headers(response, trace_id)
        except Exception:
            logger.exception(
                "Unhandled exception captured by error boundary (trace_id=%s, method=%s, path=%s)",
                trace_id,
                request.method,
                request.url.path,
            )
            response = JSONResponse(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                content={
                    "error": "InternalServerError",
                    "detail": "An internal error occurred, captured by the error boundary.",
                    "trace_id": trace_id,
                },
            )
            return _apply_security_headers(response, trace_id)


def validation_exception_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    """
    Standardized handler for Pydantic RequestValidationErrors.
    Returns HTTP 422 Unprocessable Entity with normalized detail list.
    """
    trace_id = _resolve_trace_id(request)
    response = JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content={
            "error": "ValidationError",
            "detail": jsonable_encoder(exc.errors()),
            "trace_id": trace_id,
        },
    )
    return _apply_security_headers(response, trace_id)


def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    """
    Standardized handler for HTTPExceptions.
    """
    trace_id = _resolve_trace_id(request)
    extra_headers = dict(exc.headers) if exc.headers else None
    response = JSONResponse(
        status_code=exc.status_code,
        content={
            "error": "HTTPException",
            "detail": exc.detail,
            "trace_id": trace_id,
        },
        headers=extra_headers,
    )
    return _apply_security_headers(response, trace_id)


def install_security_middlewares(app: FastAPI) -> None:
    """
    Installs error boundary protection, exception handlers, and security headers on the FastAPI app.
    """
    app.add_middleware(ErrorBoundaryMiddleware)
    app.add_exception_handler(RequestValidationError, validation_exception_handler)
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)
