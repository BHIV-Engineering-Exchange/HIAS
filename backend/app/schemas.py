# Canonical event schema for all HIAS controller events
from datetime import datetime
from enum import Enum
import re
from typing import Any, Literal
import uuid
from pydantic import BaseModel, ConfigDict, Field, field_validator


_TIME_PATTERN = re.compile(r"^[0-9]{2}:[0-9]{2}\Z")


def _strip_non_empty(value: str) -> str:
    """Strips surrounding whitespace and rejects blank or whitespace-only strings."""
    stripped = value.strip()
    if not stripped:
        raise ValueError("Field must be a non-empty, non-whitespace string.")
    return stripped


def _strip_optional_non_empty(value: str | None) -> str | None:
    """Strips optional strings while rejecting whitespace-only values."""
    if value is None:
        return None
    return _strip_non_empty(value)


def _validate_hhmm_window(value: str | None) -> str | None:
    """Validates strict 24-hour HH:MM bounds (00-23, 00-59)."""
    if value is None:
        return None
    if not _TIME_PATTERN.fullmatch(value):
        raise ValueError("Time window must match strict 24-hour 'HH:MM' format.")
    hour, minute = map(int, value.split(":"))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("Time window hour must be 00-23 and minute must be 00-59.")
    return value


class Direction(str, Enum):
    IN = "IN"
    OUT = "OUT"


class Method(str, Enum):
    RFID = "RFID"
    FACE = "FACE"
    MANUAL = "MANUAL"


class Decision(str, Enum):
    ALLOW = "ALLOW"
    DENY = "DENY"
    REVIEW = "REVIEW"


class Reason(str, Enum):
    VALID = "VALID"
    UNKNOWN = "UNKNOWN"
    TIME_BLOCK = "TIME_BLOCK"


class CredentialType(str, Enum):
    RFID = "RFID"
    FACE = "FACE"
    PIN = "PIN"


class SyncStatus(str, Enum):
    PENDING = "PENDING"
    SYNCED = "SYNCED"
    RETRYING = "RETRYING"
    FAILED = "FAILED"
    REVOKED = "REVOKED"


# --- Inbound Payloads ---

class AccessInput(BaseModel):
    """Strictly validated inbound access event payload."""
    model_config = ConfigDict(extra="forbid")

    user_id: str = Field(..., min_length=1)
    method: Method
    device_id: str = Field(..., min_length=1)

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


class ReviewAction(BaseModel):
    """Strictly validated review queue action — only 'confirm' or 'reject' are legal."""
    model_config = ConfigDict(extra="forbid")

    trace_id: str = Field(..., min_length=1)
    action: Literal["confirm", "reject"]

    @field_validator("trace_id")
    @classmethod
    def _validate_trace_id(cls, value: str) -> str:
        return _strip_non_empty(value)


class ManualOverrideInput(BaseModel):
    """Strictly validated manual override payload."""
    model_config = ConfigDict(extra="forbid")

    reason: str = Field(default="No reason provided", min_length=1)

    @field_validator("reason")
    @classmethod
    def _validate_reason(cls, value: str) -> str:
        return _strip_non_empty(value)


class UserEnrollInput(BaseModel):
    """Strictly validated user enrolment payload."""
    model_config = ConfigDict(extra="forbid")

    user_id: str = Field(..., min_length=1)
    name: str = Field(..., min_length=1)
    role: str = Field(default="Resident", min_length=1)
    department: str | None = Field(default="Hostel Resident")
    ref_user_id: int | None = Field(default=None, ge=1)
    rfid_card: str | None = Field(default=None)
    face_data: str | None = Field(default=None)
    auto_sync: bool = Field(default=True)

    @field_validator("user_id", "name", "role")
    @classmethod
    def _validate_required_strings(cls, value: str) -> str:
        return _strip_non_empty(value)

    @field_validator("department", "rfid_card", "face_data")
    @classmethod
    def _validate_optional_strings(cls, value: str | None) -> str | None:
        return _strip_optional_non_empty(value)


class CredentialCreateInput(BaseModel):
    """Strictly validated credential attachment payload."""
    model_config = ConfigDict(extra="forbid")

    type: CredentialType
    card_number: str | None = None
    face_data: str | None = None

    @field_validator("card_number", "face_data")
    @classmethod
    def _validate_optional_strings(cls, value: str | None) -> str | None:
        return _strip_optional_non_empty(value)


class GateRegisterInput(BaseModel):
    """Strictly validated gate registry input."""
    model_config = ConfigDict(extra="forbid")

    gate_id: str = Field(..., min_length=1)
    name: str = Field(..., min_length=1)
    location: str = Field(default="Hostel Campus", min_length=1)
    direction: Direction = Field(default=Direction.IN)
    device_ip: str = Field(default="192.168.1.100", min_length=1)
    device_port: int = Field(default=80, ge=1, le=65535)
    device_model: str = Field(default="COSEC ARGO FACE", min_length=1)
    device_type: str = Field(default="COSEC", min_length=1)
    is_active: bool = Field(default=True)

    @field_validator("gate_id", "name", "location", "device_ip", "device_model", "device_type")
    @classmethod
    def _validate_non_blank_strings(cls, value: str) -> str:
        return _strip_non_empty(value)


class GateSyncTriggerInput(BaseModel):
    """Trigger manual or forced sync for specific gate or user."""
    model_config = ConfigDict(extra="forbid")

    gate_id: str | None = None
    user_id: str | None = None

    @field_validator("gate_id", "user_id")
    @classmethod
    def _validate_optional_strings(cls, value: str | None) -> str | None:
        return _strip_optional_non_empty(value)


class SettingsUpdateInput(BaseModel):
    """Strictly validated settings update payload."""
    model_config = ConfigDict(extra="forbid")

    emergency_mode: bool | None = None
    access_window_start: str | None = None
    access_window_end: str | None = None
    require_admin_approval: bool | None = None

    @field_validator("access_window_start", "access_window_end")
    @classmethod
    def _validate_time_windows(cls, value: str | None) -> str | None:
        return _validate_hhmm_window(value)


# --- Canonical Event ---

class ControllerEvent(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trace_id: str = Field(default_factory=lambda: str(uuid.uuid4()))
    user_id: str
    name: str
    direction: Direction
    method: Method
    decision: Decision
    reason: Reason | str
    device_id: str

    timestamp: str = Field(default_factory=lambda: datetime.now().isoformat())
