"""
Task Selector & Review Orchestrator Module
T-GOV-F02 Remediation & Hardening for HIAS Architecture
Provides queue orchestration, manual review decisioning, and manual override capabilities
with strict Pydantic model validation.
"""
from __future__ import annotations

import threading
import uuid
from datetime import datetime
from typing import Dict, List, Literal, Optional
from pydantic import BaseModel, ConfigDict, Field, field_validator


class ReviewAction(BaseModel):
    """Strictly validated review queue action — only 'confirm' or 'reject' are permitted."""
    model_config = ConfigDict(extra="forbid")

    trace_id: str = Field(..., min_length=1, description="Unique trace identifier of the event under review")
    action: Literal["confirm", "reject"] = Field(..., description="Decision resolution for the item")

    @field_validator("trace_id")
    @classmethod
    def _validate_non_blank_trace_id(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("trace_id must be a non-empty, non-whitespace string.")
        return value


class ManualOverrideInput(BaseModel):
    """Strictly validated manual override payload."""
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(default="No reason provided", min_length=1, description="Justification for manual override")
    operator_id: str = Field(default="admin", min_length=1, description="ID of staff member executing override")


class QueuedReviewItem(BaseModel):
    """Representation of an event awaiting manual security officer review."""
    model_config = ConfigDict(extra="forbid")

    trace_id: str = Field(..., min_length=1)
    user_id: str = Field(..., min_length=1)
    method: str = Field(..., min_length=1)
    device_id: str = Field(..., min_length=1)
    enqueued_at: str = Field(default_factory=lambda: datetime.utcnow().isoformat())
    status: Literal["pending", "confirmed", "rejected"] = "pending"
    resolution_notes: Optional[str] = None

    @field_validator("trace_id", "user_id", "method", "device_id")
    @classmethod
    def _validate_non_blank_fields(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("Field must be a non-empty, non-whitespace string.")
        return value


class ReviewOrchestrator:
    """
    Manages the review queue and orchestrates operator interventions.
    Guarantees thread-safe in-memory tracking and strict status transitions.
    """

    def __init__(self):
        self._lock = threading.RLock()
        self._queue: Dict[str, QueuedReviewItem] = {}

    def enqueue(self, trace_id: str, user_id: str, method: str, device_id: str) -> QueuedReviewItem:
        """Enqueue an access event requiring supervisor review."""
        item = QueuedReviewItem(
            trace_id=trace_id,
            user_id=user_id,
            method=method,
            device_id=device_id,
        )
        with self._lock:
            if item.trace_id in self._queue:
                raise ValueError(f"Review item with trace_id '{item.trace_id}' already exists.")
            self._queue[item.trace_id] = item
            return item.model_copy(deep=True)

    def get_pending(self) -> List[QueuedReviewItem]:
        """Returns copies of all items currently awaiting review."""
        with self._lock:
            return [
                item.model_copy(deep=True)
                for item in self._queue.values()
                if item.status == "pending"
            ]

    def resolve(self, action: ReviewAction) -> QueuedReviewItem:
        """
        Applies a review action ('confirm' or 'reject') to a pending queued item.
        Raises:
          - TypeError if action is not a ReviewAction instance
          - ValueError if action fields are invalid, action is unsupported, or item is already resolved
          - KeyError if the trace_id is not in the queue
        """
        if not isinstance(action, ReviewAction):
            raise TypeError(f"Expected ReviewAction instance, got {type(action).__name__}.")
        if not isinstance(action.trace_id, str) or not action.trace_id.strip():
            raise ValueError("trace_id must be a non-empty, non-whitespace string.")

        if action.action == "confirm":
            new_status: Literal["confirmed", "rejected"] = "confirmed"
            notes = "Supervisor confirmed access grant."
        elif action.action == "reject":
            new_status = "rejected"
            notes = "Supervisor rejected access grant."
        else:
            raise ValueError(f"Unsupported review action: {action.action!r}")

        with self._lock:
            if action.trace_id not in self._queue:
                raise KeyError(f"Review item with trace_id '{action.trace_id}' not found.")

            item = self._queue[action.trace_id]
            if item.status != "pending":
                raise ValueError(
                    f"Review item with trace_id '{action.trace_id}' is already resolved with status '{item.status}'."
                )

            item.status = new_status
            item.resolution_notes = notes
            return item.model_copy(deep=True)

    def clear(self):
        """Clears all review queue entries."""
        with self._lock:
            self._queue.clear()
