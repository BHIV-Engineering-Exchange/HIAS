"""
Evaluation Engine — Rule Engine Module
T-GOV-F02 Remediation & Hardening for HIAS Architecture
Enforces access control rules, time-window constraints, emergency bypass,
and deterministic evaluation with SHA-256 state hashing.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import time
from collections.abc import Mapping
from datetime import datetime
from enum import Enum
from typing import Any, Dict, Optional
from pydantic import BaseModel, ConfigDict, Field


class Decision(str, Enum):
    ALLOW = "ALLOW"
    DENY = "DENY"
    REVIEW = "REVIEW"


class Reason(str, Enum):
    VALID = "VALID"
    UNKNOWN = "UNKNOWN"
    TIME_BLOCK = "TIME_BLOCK"
    EMERGENCY = "EMERGENCY"
    MANUAL_OVERRIDE = "MANUAL_OVERRIDE"


class RuleEvaluationResult(BaseModel):
    """Result of rule evaluation containing decision, reason, display name, and audit state."""
    model_config = ConfigDict(extra="forbid")

    decision: Decision
    reason: Reason
    display_name: str
    state_hash: str
    evaluated_at: str = Field(default_factory=lambda: datetime.utcnow().isoformat())


_TIME_PATTERN = re.compile(r"^[0-9]{2}:[0-9]{2}$")


def _parse_time_to_minutes(value: Any) -> Optional[int]:
    """
    Parses a strict 24-hour 'HH:MM' string into minutes since midnight.
    Returns None for non-strings, malformed formats, or out-of-range values.
    """
    if not isinstance(value, str) or not _TIME_PATTERN.fullmatch(value):
        return None

    hour_str, minute_str = value.split(":")
    hour = int(hour_str)
    minute = int(minute_str)

    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None

    return hour * 60 + minute


def is_within_time_window(start_str: str, end_str: str, current_time_str: Optional[str] = None) -> bool:
    """
    Evaluates whether the current time falls inside the [start, end] window.
    Uses minutes-since-midnight arithmetic to safely support:
      - Normal daytime windows (e.g., 07:00 to 21:00)
      - Overnight / midnight-crossing windows (e.g., 22:00 to 06:00)
    """
    if current_time_str is None:
        current_time_str = time.strftime("%H:%M")

    start_m = _parse_time_to_minutes(start_str)
    end_m = _parse_time_to_minutes(end_str)
    cur_m = _parse_time_to_minutes(current_time_str)

    if start_m is None or end_m is None or cur_m is None:
        return False

    if start_m <= end_m:
        # Standard window within the same calendar day
        return start_m <= cur_m <= end_m
    else:
        # Overnight window crossing midnight
        return cur_m >= start_m or cur_m <= end_m


def _canonicalize_hash_value(value: Any) -> Any:
    """
    Validates and converts supported state values into deterministic,
    collision-free JSON-compatible structures.
    """
    if value is None or isinstance(value, bool):
        return value
    if isinstance(value, Enum):
        return _canonicalize_hash_value(value.value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("Non-finite float values (NaN, Infinity) are not supported in state hashing.")
        return value
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return [_canonicalize_hash_value(item) for item in value]
    if isinstance(value, (set, frozenset)):
        canonical_items = [_canonicalize_hash_value(item) for item in value]
        canonical_items.sort(
            key=lambda item: (
                type(item).__name__,
                json.dumps(item, sort_keys=True, separators=(",", ":"), allow_nan=False),
            )
        )
        type_tag = "frozenset" if isinstance(value, frozenset) else "set"
        return {"__hias_type__": type_tag, "items": canonical_items}
    if isinstance(value, Mapping):
        normalized: Dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str) or isinstance(key, Enum):
                raise TypeError(f"State mapping keys must be plain strings, got {type(key).__name__}.")
            if key == "__hias_type__":
                raise ValueError("Reserved key '__hias_type__' is not allowed in state mappings.")
            normalized[key] = _canonicalize_hash_value(item)
        return normalized

    raise TypeError(f"Unsupported type for deterministic state hashing: {type(value).__name__}")


def compute_state_hash(state: Dict[str, Any]) -> str:
    """
    Produces a deterministic SHA-256 hash of the given state dictionary.
    Keys are strictly sorted and non-JSON/ambiguous objects are rejected.
    """
    if not isinstance(state, Mapping):
        raise TypeError(f"State must be a mapping, got {type(state).__name__}.")
    canonical_state = _canonicalize_hash_value(state)
    serialized = json.dumps(canonical_state, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


class RuleEngine:
    """
    HIAS Core Access Rule Engine
    Evaluates access requests against database state and system settings:
      Rule 0: Emergency Bypass (overrides all restrictions; safe against null users)
      Rule 1: Identity Lookup (blocks unknown credentials)
      Rule 2: Time Window Compliance (enforces curfew / access hours)
    """

    def __init__(self, user_registry: Optional[Dict[str, Dict[str, Any]]] = None):
        # In-memory user registry for standalone evaluation; fallback to defaults
        self.user_registry = user_registry if user_registry is not None else {
            "S001": {"name": "Soham (Resident)", "role": "Resident"},
            "S002": {"name": "Rohan (Resident)", "role": "Resident"},
            "S003": {"name": "Aarav (Resident)", "role": "Resident"},
            "S100": {"name": "Admin / Staff", "role": "Admin"},
        }

    @staticmethod
    def _extract_valid_name(user_record: Any) -> Optional[str]:
        """Returns the user's non-empty display name if the registry record is valid."""
        if not isinstance(user_record, dict):
            return None
        name = user_record.get("name")
        if not isinstance(name, str) or not name.strip():
            return None
        return name

    def evaluate(
        self,
        user_id: str,
        settings: Optional[Dict[str, Any]] = None,
        simulated_time: Optional[str] = None
    ) -> RuleEvaluationResult:
        """
        Executes access rules deterministically.
        Guarantees zero crashes on unknown users, malformed records, or invalid settings.
        """
        safe_user_id = user_id if isinstance(user_id, str) else f"<invalid:{type(user_id).__name__}>"

        # Safe identity resolution prior to rule checks
        user_record: Any = None
        if isinstance(user_id, str) and user_id.strip() and isinstance(self.user_registry, dict):
            user_record = self.user_registry.get(user_id)

        valid_name = self._extract_valid_name(user_record)
        raw_name = valid_name if valid_name is not None else "Unknown User"

        if settings is None:
            cfg: Dict[str, Any] = {
                "emergency_mode": False,
                "access_window_start": "07:00",
                "access_window_end": "21:00",
            }
        elif not isinstance(settings, dict):
            state = {
                "user_id": safe_user_id,
                "decision": Decision.DENY.value,
                "reason": Reason.TIME_BLOCK.value,
                "rule": "RULE_INVALID_SETTINGS",
            }
            return RuleEvaluationResult(
                decision=Decision.DENY,
                reason=Reason.TIME_BLOCK,
                display_name=raw_name,
                state_hash=compute_state_hash(state),
            )
        else:
            cfg = settings

        # Rule 0: Emergency Bypass (authorization policy preserved)
        if cfg.get("emergency_mode") is True:
            display_name = f"[EMERGENCY] {raw_name}"
            state = {
                "user_id": safe_user_id,
                "decision": Decision.ALLOW.value,
                "reason": Reason.VALID.value,
                "rule": "RULE_0_EMERGENCY",
                "emergency": True
            }
            return RuleEvaluationResult(
                decision=Decision.ALLOW,
                reason=Reason.VALID,
                display_name=display_name,
                state_hash=compute_state_hash(state)
            )

        # Rule 1: Unknown or Malformed User Check
        if valid_name is None:
            state = {
                "user_id": safe_user_id,
                "decision": Decision.DENY.value,
                "reason": Reason.UNKNOWN.value,
                "rule": "RULE_1_IDENTITY_LOOKUP"
            }
            return RuleEvaluationResult(
                decision=Decision.DENY,
                reason=Reason.UNKNOWN,
                display_name="Unknown User",
                state_hash=compute_state_hash(state)
            )

        # Rule 2: Access Window Verification (fail-closed if start/end missing)
        win_start = cfg.get("access_window_start")
        win_end = cfg.get("access_window_end")
        if not is_within_time_window(win_start, win_end, current_time_str=simulated_time):
            state = {
                "user_id": safe_user_id,
                "decision": Decision.DENY.value,
                "reason": Reason.TIME_BLOCK.value,
                "rule": "RULE_2_TIME_WINDOW",
                "window": f"{win_start}-{win_end}"
            }
            return RuleEvaluationResult(
                decision=Decision.DENY,
                reason=Reason.TIME_BLOCK,
                display_name=raw_name,
                state_hash=compute_state_hash(state)
            )

        # Rule 3: Valid Access Grant
        state = {
            "user_id": safe_user_id,
            "decision": Decision.ALLOW.value,
            "reason": Reason.VALID.value,
            "rule": "RULE_3_GRANT_ACCESS"
        }
        return RuleEvaluationResult(
            decision=Decision.ALLOW,
            reason=Reason.VALID,
            display_name=raw_name,
            state_hash=compute_state_hash(state)
        )
