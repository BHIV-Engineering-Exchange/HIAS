"""
API — Production Runtime Module
T-GOV-F02 Remediation & Hardening for HIAS Architecture
Exposes fully typed, Pydantic-validated REST endpoints with error boundary protection,
deterministic rule engine integration, and review orchestration.
"""
from __future__ import annotations

from collections import deque
import re
import threading
import time
import uuid
from datetime import datetime
from typing import Any, Deque, Dict, List, Literal, Optional
from fastapi import FastAPI, HTTPException, Query, status
from fastapi.concurrency import run_in_threadpool
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, ConfigDict, Field, field_validator

from evaluation_engine.rule_engine import Decision, Reason, RuleEngine
from task_selector.review_orchestrator import (
    ManualOverrideInput as _BaseManualOverrideInput,
    ReviewAction,
    ReviewOrchestrator,
)
from security.middleware import install_security_middlewares
from integrations.local_llm_client import LocalLLMClient, LLMAnalysisRequest

# ---------------------------------------------------------------------------
# Constants & Validation Helpers
# ---------------------------------------------------------------------------

MAX_EVENTS_RETENTION = 1000
_TIME_PATTERN = re.compile(r"^[0-9]{2}:[0-9]{2}\Z")
_ENTRY_DIRECTION_TOKENS = frozenset({"in", "entry", "enter", "entrance"})
_EXIT_DIRECTION_TOKENS = frozenset({"out", "exit"})


def _strip_non_empty(value: str) -> str:
    """Strips surrounding whitespace and rejects blank/whitespace-only strings."""
    stripped = value.strip()
    if not stripped:
        raise ValueError("Field must be a non-empty, non-whitespace string.")
    return stripped


def _infer_direction(device_id: str) -> Literal["IN", "OUT"]:
    """
    Infers turnstile direction ('IN' or 'OUT') using explicit alphabetic word tokens
    rather than arbitrary substring matching.
    Ambiguous identifiers (containing both entry and exit tokens) or unknown identifiers
    fall back deterministically to 'OUT' (preserving prior non-'in' default semantics
    without granting an unverified 'IN' classification).
    """
    tokens = re.findall(r"[a-z]+", device_id.lower())
    has_entry = any(token in _ENTRY_DIRECTION_TOKENS for token in tokens)
    has_exit = any(token in _EXIT_DIRECTION_TOKENS for token in tokens)

    if has_entry and not has_exit:
        return "IN"
    return "OUT"


# ---------------------------------------------------------------------------
# Strict Inbound & Outbound Schemas
# ---------------------------------------------------------------------------

class AccessInput(BaseModel):
    """Strictly validated access event payload."""
    model_config = ConfigDict(extra="forbid")

    user_id: str = Field(..., min_length=1, description="Card or resident ID")
    method: Literal["RFID", "FACE", "MANUAL", "PIN"] = Field(..., description="Access verification method")
    device_id: str = Field(..., min_length=1, description="Physical turnstile/gate identifier")

    @field_validator("method", mode="before")
    @classmethod
    def _strip_method(cls, value: Any) -> Any:
        if isinstance(value, str):
            return value.strip()
        return value

    @field_validator("user_id", "device_id")
    @classmethod
    def _validate_non_blank_fields(cls, value: str) -> str:
        return _strip_non_empty(value)


class UserEnrollInput(BaseModel):
    """Strictly validated user enrollment payload."""
    model_config = ConfigDict(extra="forbid")

    user_id: str = Field(..., min_length=1, description="Unique alphanumeric identifier")
    name: str = Field(..., min_length=1, description="Full name of resident or officer")
    role: str = Field(default="Resident", min_length=1)

    @field_validator("user_id", "name", "role")
    @classmethod
    def _validate_non_blank_fields(cls, value: str) -> str:
        return _strip_non_empty(value)


class ManualOverrideInput(_BaseManualOverrideInput):
    """Strictly validated manual override payload rejecting whitespace-only values."""

    @field_validator("reason", "operator_id")
    @classmethod
    def _validate_non_blank_fields(cls, value: str) -> str:
        return _strip_non_empty(value)


class SettingsUpdateInput(BaseModel):
    """Strictly validated settings payload — forbidden from accepting arbitrary keys."""
    model_config = ConfigDict(extra="forbid")

    emergency_mode: Optional[bool] = None
    access_window_start: Optional[str] = None
    access_window_end: Optional[str] = None
    require_admin_approval: Optional[bool] = None

    @field_validator("access_window_start", "access_window_end")
    @classmethod
    def _validate_hhmm_window(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        if not _TIME_PATTERN.fullmatch(value):
            raise ValueError("Time window must match strict 24-hour 'HH:MM' format.")
        hour, minute = map(int, value.split(":"))
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            raise ValueError("Time window hour must be 00-23 and minute must be 00-59.")
        return value


class ProductionEvent(BaseModel):
    """Canonical event structure emitted by the production API."""
    model_config = ConfigDict(extra="forbid")

    trace_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    user_id: str
    operator_id: Optional[str] = None
    name: str
    direction: Literal["IN", "OUT"]
    method: str
    decision: Decision
    reason: Reason | str
    device_id: str
    state_hash: str
    timestamp: str = Field(default_factory=lambda: datetime.utcnow().isoformat())

    @field_validator("operator_id")
    @classmethod
    def _validate_operator_id(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        return _strip_non_empty(value)


# ---------------------------------------------------------------------------
# Application Factory
# ---------------------------------------------------------------------------

def create_production_app() -> FastAPI:
    """Builds and configures the production FastAPI application."""
    app = FastAPI(
        title="HIAS Production Core",
        version="1.0.0",
        description="Hardened, remediated production controller engine for HIAS."
    )

    # Error Boundary & Security Middlewares (inner so CORSMiddleware wraps 500 error responses)
    install_security_middlewares(app)

    # CORS Configuration (outermost middleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # State Repositories & Synchronization
    state_lock = threading.RLock()
    rule_engine = RuleEngine()
    review_orchestrator = ReviewOrchestrator()
    llm_client = LocalLLMClient()

    settings_store: Dict[str, Any] = {
        "emergency_mode": False,
        "access_window_start": "06:00",
        "access_window_end": "23:59",
        "require_admin_approval": False,
    }

    events_log: Deque[ProductionEvent] = deque(maxlen=MAX_EVENTS_RETENTION)
    duplicate_cache: Dict[tuple, float] = {}
    duplicate_threshold: float = 2.0  # Anti-passback duplicate suppression window

    # -----------------------------------------------------------------------
    # Endpoints
    # -----------------------------------------------------------------------

    @app.get("/health", status_code=status.HTTP_200_OK)
    async def health_check():
        """Health check probe."""
        return {
            "status": "healthy",
            "service": "hias-production-api",
            "timestamp": datetime.utcnow().isoformat()
        }

    @app.post("/access/event", response_model=ProductionEvent, status_code=status.HTTP_200_OK)
    async def access_event(payload: AccessInput):
        """Processes access attempts with duplicate suppression and rule evaluation."""
        dup_key = (payload.user_id, payload.device_id)
        direction = _infer_direction(payload.device_id)

        with state_lock:
            now = time.monotonic()

            # Prune expired duplicate suppression entries
            expired_keys = [
                key for key, seen_at in duplicate_cache.items()
                if now - seen_at >= duplicate_threshold
            ]
            for key in expired_keys:
                del duplicate_cache[key]

            # Duplicate scan suppression
            if dup_key in duplicate_cache:
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Duplicate scan ignored"
                )

            settings_snapshot = dict(settings_store)
            eval_result = rule_engine.evaluate(payload.user_id, settings_snapshot)

            event = ProductionEvent(
                user_id=payload.user_id,
                name=eval_result.display_name,
                direction=direction,
                method=payload.method,
                decision=eval_result.decision,
                reason=eval_result.reason,
                device_id=payload.device_id,
                state_hash=eval_result.state_hash
            )

            if settings_snapshot.get("require_admin_approval", False) and eval_result.decision == Decision.ALLOW:
                event.decision = Decision.REVIEW
                review_orchestrator.enqueue(event.trace_id, event.user_id, event.method, event.device_id)

            # Record duplicate entry and event only after evaluation/enqueue succeed
            duplicate_cache[dup_key] = now
            events_log.append(event)

        return event

    @app.post("/manual/override", response_model=ProductionEvent, status_code=status.HTTP_200_OK)
    async def manual_override(payload: ManualOverrideInput):
        """Security officer emergency / manual override endpoint."""
        with state_lock:
            settings_snapshot = dict(settings_store)
            eval_result = rule_engine.evaluate("S100", settings_snapshot)
            event = ProductionEvent(
                user_id="S100",
                operator_id=payload.operator_id,
                name=f"[OVERRIDE] {eval_result.display_name}",
                direction="IN",
                method="MANUAL",
                decision=Decision.ALLOW,
                reason=payload.reason,
                device_id="manual_console_01",
                state_hash=eval_result.state_hash
            )
            events_log.append(event)
        return event

    @app.post("/review/action", status_code=status.HTTP_200_OK)
    async def review_action(payload: ReviewAction):
        """Resolves an enqueued review item with confirm or reject."""
        try:
            resolved = review_orchestrator.resolve(payload)
            return {"status": "success", "item": resolved.model_dump()}
        except KeyError:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Review trace_id '{payload.trace_id}' not found"
            )
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=str(exc)
            )

    @app.get("/review/pending", status_code=status.HTTP_200_OK)
    async def get_pending_reviews():
        """Lists all items currently awaiting review."""
        return review_orchestrator.get_pending()

    @app.get("/settings", status_code=status.HTTP_200_OK)
    async def get_settings():
        """Retrieves active system configuration."""
        with state_lock:
            return dict(settings_store)

    @app.post("/settings", status_code=status.HTTP_200_OK)
    async def update_settings(payload: SettingsUpdateInput):
        """Updates system configuration with strict Pydantic model validation."""
        data = payload.model_dump(exclude_none=True)
        with state_lock:
            settings_store.update(data)
            return dict(settings_store)

    @app.get("/users", status_code=status.HTTP_200_OK)
    async def get_users():
        """Returns all enrolled users in the registry without mutating incomplete records."""
        with state_lock:
            registry_items = list(rule_engine.user_registry.items())

        users: List[Dict[str, str]] = []
        for uid, record in registry_items:
            if isinstance(record, dict):
                raw_name = record.get("name")
                raw_role = record.get("role")
                name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else "Unknown"
                role = raw_role.strip() if isinstance(raw_role, str) and raw_role.strip() else "Resident"
            else:
                name = "Unknown"
                role = "Resident"
            users.append({"user_id": uid, "name": name, "role": role})
        return users

    @app.post("/users", status_code=status.HTTP_200_OK)
    async def enroll_user(payload: UserEnrollInput):
        """Enrolls a new user into the registry."""
        with state_lock:
            if payload.user_id in rule_engine.user_registry:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="User ID already exists"
                )
            rule_engine.user_registry[payload.user_id] = {
                "name": payload.name,
                "role": payload.role
            }
        return {"status": "success", "user_id": payload.user_id}

    @app.get("/events", status_code=status.HTTP_200_OK)
    async def get_events(limit: int = Query(default=50, ge=1, le=MAX_EVENTS_RETENTION)):
        """Returns recorded access events."""
        with state_lock:
            snapshot = list(events_log)
        return [e.model_dump() for e in snapshot[-limit:]]

    @app.get("/stats/summary", status_code=status.HTTP_200_OK)
    async def get_stats_summary():
        """Returns total granted and denied metrics."""
        with state_lock:
            snapshot = list(events_log)
        total = len(snapshot)
        granted = sum(1 for e in snapshot if e.decision == Decision.ALLOW)
        denied = sum(1 for e in snapshot if e.decision == Decision.DENY)
        review = sum(1 for e in snapshot if e.decision == Decision.REVIEW)
        return {
            "total": total,
            "granted": granted,
            "denied": denied,
            "review": review
        }

    @app.post("/audit/llm-analysis", status_code=status.HTTP_200_OK)
    async def run_llm_analysis(req: LLMAnalysisRequest):
        """Requests policy audit or explanation from the local LLM integration."""
        return await run_in_threadpool(llm_client.analyze, req)

    return app


app = create_production_app()
