"""HTTP API for intelligence service."""

from __future__ import annotations

from datetime import datetime
import logging
import math
import re
from typing import Any, Dict, List, Literal, Optional

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.service import IntelligenceService
from app.storage_client import StorageClient

logger = logging.getLogger(__name__)
_TRACE_ID_PATTERN = re.compile(r"^HIAS-[0-9]{8}-[a-f0-9]{8}-[0-9]{6}\Z")
_STUDENT_ID_PATTERN = re.compile(r"^[A-Z0-9]{6,10}\Z")


def _strip_non_empty(value: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError("Field must be a non-empty, non-whitespace string.")
    return stripped


class FaceBBox(BaseModel):
    """Strictly validated detected face bounding box."""
    model_config = ConfigDict(extra="forbid")

    x: int
    y: int
    width: int = Field(..., ge=0)
    height: int = Field(..., ge=0)


class SimilarCandidate(BaseModel):
    """Strictly validated candidate match."""
    model_config = ConfigDict(extra="forbid")

    student_id: str = Field(..., min_length=1)
    confidence: float = Field(..., ge=0.0, le=1.0)

    @field_validator("student_id")
    @classmethod
    def _validate_student_id(cls, value: str) -> str:
        return _strip_non_empty(value)

    @field_validator("confidence")
    @classmethod
    def _validate_finite_confidence(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("confidence must be finite")
        return value


class RecognitionEventInput(BaseModel):
    """Strictly validated recognition event payload."""
    model_config = ConfigDict(extra="forbid")

    trace_id: str = Field(..., min_length=1)
    timestamp: str = Field(..., min_length=1)
    student_id: Optional[str] = None
    confidence: float = Field(..., ge=0.0, le=1.0)
    face_detected: bool
    face_bbox: Optional[FaceBBox] = None
    similar_candidates: Optional[List[SimilarCandidate]] = Field(default=None, max_length=3)

    @field_validator("trace_id")
    @classmethod
    def _validate_trace_id(cls, value: str) -> str:
        stripped = _strip_non_empty(value)
        if not _TRACE_ID_PATTERN.fullmatch(stripped):
            raise ValueError("trace_id must match '^HIAS-[0-9]{8}-[a-f0-9]{8}-[0-9]{6}$'")
        return stripped

    @field_validator("timestamp")
    @classmethod
    def _validate_timestamp(cls, value: str) -> str:
        stripped = _strip_non_empty(value)
        try:
            datetime.fromisoformat(stripped.replace("Z", "+00:00"))
        except (ValueError, TypeError) as exc:
            raise ValueError("timestamp must be valid ISO-8601") from exc
        return stripped

    @field_validator("student_id")
    @classmethod
    def _validate_student_id(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        stripped = _strip_non_empty(value)
        if not _STUDENT_ID_PATTERN.fullmatch(stripped):
            raise ValueError("student_id must match '^[A-Z0-9]{6,10}$'")
        return stripped

    @field_validator("confidence")
    @classmethod
    def _validate_finite_confidence(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("confidence must be finite")
        return value


class IntelligenceContext(BaseModel):
    """Strictly validated optional camera/zone context."""
    model_config = ConfigDict(extra="forbid")

    camera_id: Optional[str] = None
    zone: Optional[Literal["GATE_MAIN", "GATE_BACK", "CORRIDOR", "STAIRCASE", "ENTRANCE"]] = None

    @field_validator("camera_id")
    @classmethod
    def _validate_camera_id(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return _strip_non_empty(value)


class IntelligenceRequest(BaseModel):
    """Strictly validated intelligence request envelope."""
    model_config = ConfigDict(extra="forbid")

    recognition_event: RecognitionEventInput
    context: Optional[IntelligenceContext] = None

app = FastAPI(
    title="HIAS Intelligence Service",
    description="Deterministic event interpretation and confidence routing",
    version="1.0.0",
)

storage_client = StorageClient()
intelligence_service = IntelligenceService(storage_client=storage_client)


@app.exception_handler(Exception)
async def _unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.exception("Unhandled error in intelligence-service path=%s", request.url.path)
    return JSONResponse(
        status_code=500,
        content={"error": "INTERNAL_ERROR", "message": "Internal intelligence service error"},
    )


@app.post("/process")
async def process(request: IntelligenceRequest):
    recognition_payload = request.recognition_event.model_dump(exclude_none=True)
    recognition_payload["student_id"] = request.recognition_event.student_id
    context_payload = request.context.model_dump(exclude_none=True) if request.context is not None else None

    result = intelligence_service.process(
        recognition_event=recognition_payload,
        context=context_payload,
    )
    if not result["ok"]:
        status_code = (
            503
            if result["error"].get("error_type")
            in ("SERVICE_UNAVAILABLE", "TIMEOUT")
            else 400
        )
        return JSONResponse(
            status_code=status_code,
            content=result["error"],
        )

    storage_result = storage_client.store_event(result["storage_event"])
    response_data = {
        "intelligence_event": result["intelligence_event"],
        "confidence_event": result["confidence_event"],
        "storage_event": result["storage_event"],
        "final_event": result["final_event"],
        "status": result["status"],
        "storage_result": storage_result,
    }

    if storage_result.get("success"):
        return response_data

    storage_status = storage_result.get("status", "UNKNOWN")

    # Unknown/rejected identities are intentionally not persisted.
    if storage_status == "SKIPPED":
        return response_data

    # Do not report successful processing when persistence failed.
    status_code = (
        503
        if storage_status in ("UNREACHABLE", "TIMEOUT")
        else 502
    )
    return JSONResponse(
        status_code=status_code,
        content={
            "error": "STORAGE_PERSISTENCE_FAILED",
            "message": "Intelligence event could not be persisted.",
            **response_data,
        },
    )


@app.get("/health")
async def health():
    return {"status": "healthy", "service": "intelligence_service"}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8004)
