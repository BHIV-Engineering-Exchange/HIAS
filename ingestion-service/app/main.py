"""HTTP API for ingestion service."""

from __future__ import annotations

from datetime import datetime
import logging
import re
from typing import Any, Dict, List, Literal, Optional

from fastapi import FastAPI, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.camera_input import CameraEventSimulator
from app.service import IngestionService

logger = logging.getLogger(__name__)
_TRACE_ID_PATTERN = re.compile(r"^HIAS-[0-9]{8}-[a-f0-9]{8}-[0-9]{6}\Z")


def _strip_non_empty(value: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError("Field must be a non-empty, non-whitespace string.")
    return stripped


class ImageDataInput(BaseModel):
    """Strictly validated image metadata payload."""
    model_config = ConfigDict(extra="forbid")

    format: Literal["jpeg", "png", "base64"]
    size: int = Field(..., ge=0)
    url: Optional[str] = None

    @field_validator("url")
    @classmethod
    def _validate_optional_url(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return _strip_non_empty(value)


class IngestionRequest(BaseModel):
    """Strictly validated inbound camera ingestion payload."""
    model_config = ConfigDict(extra="forbid")

    trace_id: Optional[str] = None
    timestamp: str = Field(..., min_length=1)
    camera_id: str = Field(..., min_length=1)
    zone: Optional[Literal["GATE_MAIN", "GATE_BACK", "CORRIDOR", "STAIRCASE", "ENTRANCE"]] = None
    image_data: ImageDataInput
    sequence_num: Optional[int] = Field(default=None, ge=0)

    @field_validator("trace_id")
    @classmethod
    def _validate_optional_trace_id(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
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

    @field_validator("camera_id")
    @classmethod
    def _validate_camera_id(cls, value: str) -> str:
        return _strip_non_empty(value)

app = FastAPI(
    title="HIAS Ingestion Service",
    description="Deterministic camera-input normalization with strict schema enforcement",
    version="1.0.0",
)

ingestion_service = IngestionService()
simulator = CameraEventSimulator()


@app.exception_handler(Exception)
async def _unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.exception("Unhandled error in ingestion-service path=%s", request.url.path)
    return JSONResponse(
        status_code=500,
        content={"error": "INTERNAL_ERROR", "message": "Internal ingestion service error"},
    )


@app.post("/ingest")
async def ingest(payload: IngestionRequest):
    result = ingestion_service.process(payload.model_dump(exclude_none=True))
    if result["ok"]:
        return result["event"]
    return JSONResponse(status_code=400, content=result["error"])


@app.post("/simulate")
async def simulate(count: int = Query(20, ge=1, le=200)):
    raw_events = simulator.generate_events(count=count)
    accepted: List[Dict[str, Any]] = []
    rejected: List[Dict[str, Any]] = []

    for raw in raw_events:
        result = ingestion_service.process(raw)
        if result["ok"]:
            accepted.append(result["event"])
        else:
            rejected.append(result["error"])

    return {
        "requested": count,
        "accepted": len(accepted),
        "rejected": len(rejected),
        "events": accepted,
        "errors": rejected,
    }


@app.get("/health")
async def health():
    return {"status": "healthy", "service": "ingestion_service"}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8002)
