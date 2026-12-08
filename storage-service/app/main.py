"""HIAS Storage Service - MongoDB Atlas append-only truth layer."""

from __future__ import annotations

from datetime import datetime
import logging
import math
import re
from typing import Any, List, Literal, Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.config import settings
from app.database import init_db
from app.hash_chain import HashChain
from app.validator import SchemaValidator
from app.writer import StorageWriter

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger(__name__)

app = FastAPI(
    title="HIAS Storage Service",
    description="Immutable append-only event storage with hash chain verification",
    version="1.0.0",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

validator = SchemaValidator()
hash_chain = HashChain()
writer: Optional[StorageWriter] = None


_TRACE_ID_PATTERN = re.compile(r"^HIAS-[0-9]{8}-[a-f0-9]{8}-[0-9]{6}\Z")
_STUDENT_ID_PATTERN = re.compile(r"^[A-Z0-9]{6,10}\Z")


def _strip_non_empty(value: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError("Field must be a non-empty, non-whitespace string.")
    return stripped


def _safe_trace_id(value: Any) -> str:
    if isinstance(value, str) and value.strip():
        return value.strip()
    return "UNKNOWN"


class StorageEventMetadata(BaseModel):
    """Strictly validated optional metadata for stored events."""
    model_config = ConfigDict(extra="forbid")

    correction_applied: Optional[bool] = None
    original_student_id: Optional[str] = None
    operator_id: Optional[str] = None
    correction_notes: Optional[str] = None
    mapped_hias_user_id: Optional[str] = None
    audit_only: Optional[bool] = None

    @field_validator("operator_id", "mapped_hias_user_id")
    @classmethod
    def _validate_optional_ids(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return _strip_non_empty(value)


class StorageEventRequest(BaseModel):
    """Strictly validated storage event payload matching storage.schema.json."""
    model_config = ConfigDict(extra="forbid")

    trace_id: str = Field(..., min_length=1)
    timestamp: str = Field(..., min_length=1)
    student_id: str = Field(..., min_length=1)
    event: Literal["ENTRY", "EXIT"]
    confidence: float = Field(..., ge=0.0, le=1.0)
    status: Literal["AUTO", "REVIEW", "REJECT", "CORRECTED"]
    source_service: Literal["confidence_service", "human_loop_service"]
    camera_id: Optional[str] = None
    zone: Optional[str] = None
    anomaly_flags: Optional[List[str]] = None
    metadata: Optional[StorageEventMetadata] = None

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
    def _validate_student_id(cls, value: str) -> str:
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

    @field_validator("camera_id", "zone")
    @classmethod
    def _validate_optional_strings(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return _strip_non_empty(value)


class StoreEventResponse(BaseModel):
    trace_id: str
    event_id: str
    hash: str
    prev_hash: Optional[str]
    status: str
    reason: Optional[str] = None


class FetchEventResponse(BaseModel):
    trace_id: str
    event_id: str
    student_id: str
    event: str
    confidence: float
    status: str
    timestamp: str
    hash: str
    prev_hash: Optional[str]


class EventListResponse(BaseModel):
    events: List[FetchEventResponse]
    total_count: int
    trace_count: Optional[int] = None


class HealthResponse(BaseModel):
    status: str
    service: str
    timestamp: str
    database: str



def _event_to_response(event: dict) -> FetchEventResponse:
    ts = event.get("timestamp")
    if isinstance(ts, datetime):
        ts_str = ts.isoformat()
    elif isinstance(ts, str):
        ts_str = ts
    else:
        ts_str = ""

    raw_conf = event.get("confidence", 0.0)
    try:
        conf_val = float(raw_conf) if raw_conf is not None else 0.0
    except (ValueError, TypeError):
        conf_val = 0.0

    return FetchEventResponse(
        trace_id=str(event.get("trace_id") or ""),
        event_id=str(event.get("event_id") or event.get("_id") or ""),
        student_id=str(event.get("student_id") or ""),
        event=str(event.get("event") or ""),
        confidence=conf_val,
        status=str(event.get("status") or ""),
        timestamp=ts_str,
        hash=str(event.get("hash") or ""),
        prev_hash=event.get("prev_hash") if isinstance(event.get("prev_hash"), str) else None,
    )


@app.on_event("startup")
async def startup_event():
    global writer
    logger.info("Initializing Storage Service...")
    init_db()
    writer = StorageWriter()
    logger.info("Storage Service initialized successfully")


@app.on_event("shutdown")
async def shutdown_event():
    logger.info("Storage Service shutting down...")


@app.exception_handler(Exception)
async def _unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.exception("Unhandled error in storage-service path=%s", request.url.path)
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal storage service error"},
    )


@app.post("/store-event", response_model=StoreEventResponse)
async def store_event(payload: StorageEventRequest):
    if writer is None:
        raise HTTPException(status_code=503, detail="Storage service not initialized")

    raw_payload = payload.model_dump(exclude_none=True)
    safe_trace = _safe_trace_id(raw_payload.get("trace_id"))
    try:
        logger.info("Validating event: %s", safe_trace)
        is_valid, validation_error = validator.validate_storage_event(raw_payload)

        if not is_valid:
            return StoreEventResponse(
                trace_id=safe_trace,
                event_id="",
                hash="",
                prev_hash=None,
                status="REJECTED",
                reason=f"Schema validation failed: {validation_error}",
            )

        result = writer.append_event(raw_payload)
        if result.get("success"):
            return StoreEventResponse(
                trace_id=_safe_trace_id(result.get("trace_id", safe_trace)),
                event_id=str(result.get("event_id") or ""),
                hash=str(result.get("hash") or ""),
                prev_hash=result.get("prev_hash"),
                status="ACCEPTED",
                reason=None,
            )

        return StoreEventResponse(
            trace_id=safe_trace,
            event_id="",
            hash="",
            prev_hash=None,
            status="REJECTED",
            reason=str(result.get("error") or "Event rejected"),
        )
    except HTTPException:
        raise
    except Exception:
        logger.exception("Store event failed for trace_id=%s", safe_trace)
        return StoreEventResponse(
            trace_id=safe_trace,
            event_id="",
            hash="",
            prev_hash=None,
            status="REJECTED",
            reason="Internal storage error",
        )


@app.get("/fetch-by-trace", response_model=EventListResponse)
async def fetch_by_trace(trace_id: str = Query(..., min_length=1, max_length=128, description="Trace ID to fetch")):
    clean_trace = trace_id.strip()
    if not clean_trace:
        raise HTTPException(status_code=422, detail="trace_id must not be blank")
    if writer is None:
        raise HTTPException(status_code=503, detail="Storage service not initialized")

    try:
        events = writer.fetch_by_trace(clean_trace)
        if not events:
            return EventListResponse(events=[], total_count=0, trace_count=0)

        return EventListResponse(
            events=[_event_to_response(event) for event in events],
            total_count=len(events),
            trace_count=1,
        )
    except HTTPException:
        raise
    except Exception:
        logger.exception("Fetch by trace failed")
        raise HTTPException(status_code=500, detail="Internal storage error")


@app.get("/fetch-by-student", response_model=EventListResponse)
async def fetch_by_student(
    student_id: str = Query(..., min_length=1, max_length=64, description="Student ID"),
    date: Optional[str] = Query(None, description="Date filter (YYYY-MM-DD)"),
    status: Optional[str] = Query(None, description="Event status filter"),
):
    clean_student = student_id.strip()
    if not clean_student:
        raise HTTPException(status_code=422, detail="student_id must not be blank")
    if writer is None:
        raise HTTPException(status_code=503, detail="Storage service not initialized")

    try:
        events = writer.fetch_by_student(clean_student, date, status)
        return EventListResponse(events=[_event_to_response(event) for event in events], total_count=len(events))
    except HTTPException:
        raise
    except Exception:
        logger.exception("Fetch by student failed")
        raise HTTPException(status_code=500, detail="Internal storage error")


@app.get("/health", response_model=HealthResponse)
async def health_check():
    return HealthResponse(
        status="healthy",
        service="storage-service",
        timestamp=datetime.utcnow().isoformat(),
        database=settings.MONGODB_DB_NAME,
    )


@app.get("/stats")
async def get_stats():
    if writer is None:
        raise HTTPException(status_code=503, detail="Storage service not initialized")
    try:
        return writer.get_stats()
    except HTTPException:
        raise
    except Exception:
        logger.exception("Stats fetch failed")
        raise HTTPException(status_code=500, detail="Internal storage error")


@app.get("/")
async def root():
    return {
        "service": "HIAS Storage Service",
        "version": "1.0.0",
        "description": "Append-only, hash-linked immutable event storage",
        "endpoints": {
            "store_event": {"method": "POST", "path": "/store-event"},
            "fetch_by_trace": {"method": "GET", "path": "/fetch-by-trace?trace_id=..."},
            "fetch_by_student": {"method": "GET", "path": "/fetch-by-student?student_id=..."},
            "health": {"method": "GET", "path": "/health"},
            "stats": {"method": "GET", "path": "/stats"},
        },
    }


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=settings.SERVICE_HOST, port=settings.SERVICE_PORT)
