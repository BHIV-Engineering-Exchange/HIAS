"""
Unit tests for evaluation_engine/rule_engine.py
Tests:
  - is_within_time_window across standard and midnight-crossing windows
  - RuleEngine evaluation logic (known, unknown, time-blocked, emergency bypass)
  - Quality Gate: Deterministic execution (50 consecutive runs produce identical SHA-256 state hashes)
"""
import pytest
from pydantic import ValidationError
from evaluation_engine.rule_engine import (
    RuleEngine,
    RuleEvaluationResult,
    Decision,
    Reason,
    _parse_time_to_minutes,
    is_within_time_window,
    compute_state_hash,
)


class TestIsWithinTimeWindow:
    def test_inside_normal_daytime_window(self):
        assert is_within_time_window("07:00", "21:00", current_time_str="12:00") is True

    def test_start_boundary(self):
        assert is_within_time_window("07:00", "21:00", current_time_str="07:00") is True

    def test_end_boundary(self):
        assert is_within_time_window("07:00", "21:00", current_time_str="21:00") is True

    def test_before_window(self):
        assert is_within_time_window("07:00", "21:00", current_time_str="06:59") is False

    def test_after_window(self):
        assert is_within_time_window("07:00", "21:00", current_time_str="21:01") is False

    def test_midnight_crossing_late_night(self):
        """23:00 is inside overnight window 22:00-06:00."""
        assert is_within_time_window("22:00", "06:00", current_time_str="23:00") is True

    def test_midnight_crossing_early_morning(self):
        """04:00 is inside overnight window 22:00-06:00."""
        assert is_within_time_window("22:00", "06:00", current_time_str="04:00") is True

    def test_midnight_crossing_daytime_blocked(self):
        """14:00 is outside overnight window 22:00-06:00."""
        assert is_within_time_window("22:00", "06:00", current_time_str="14:00") is False

    def test_malformed_time_strings_safe_false(self):
        assert is_within_time_window("invalid", "21:00") is False
        assert is_within_time_window("07:00", None) is False

    @pytest.mark.parametrize("bad_time", [
        "",
        "   ",
        "7:00",
        "07:0",
        "24:00",
        "25:00",
        "07:60",
        "99:99",
        "-01:00",
        "07:-5",
        "+07:00",
        "12:00:00",
        "07:00 ",
        " 07:00",
        None,
        123,
    ])
    def test_invalid_time_formats_and_ranges_rejected(self, bad_time):
        assert _parse_time_to_minutes(bad_time) is None
        assert is_within_time_window(bad_time, "21:00", current_time_str="12:00") is False
        assert is_within_time_window("07:00", bad_time, current_time_str="12:00") is False
        if bad_time is not None:
            assert is_within_time_window("07:00", "21:00", current_time_str=bad_time) is False

    def test_valid_extreme_boundaries(self):
        assert _parse_time_to_minutes("00:00") == 0
        assert _parse_time_to_minutes("23:59") == 1439
        assert is_within_time_window("00:00", "23:59", current_time_str="00:00") is True
        assert is_within_time_window("00:00", "23:59", current_time_str="23:59") is True
        assert is_within_time_window("23:59", "00:01", current_time_str="00:00") is True


class TestRuleEngine:
    @pytest.fixture
    def engine(self):
        return RuleEngine()

    def test_known_user_in_window_allowed(self, engine):
        res = engine.evaluate("S001", simulated_time="12:00")
        assert res.decision == Decision.ALLOW
        assert res.reason == Reason.VALID
        assert "Soham" in res.display_name
        assert len(res.state_hash) == 64

    def test_unknown_user_denied(self, engine):
        res = engine.evaluate("UNKNOWN_ID", simulated_time="12:00")
        assert res.decision == Decision.DENY
        assert res.reason == Reason.UNKNOWN
        assert res.display_name == "Unknown User"

    def test_known_user_outside_window_denied(self, engine):
        settings = {
            "emergency_mode": False,
            "access_window_start": "09:00",
            "access_window_end": "17:00",
        }
        res = engine.evaluate("S001", settings=settings, simulated_time="22:00")
        assert res.decision == Decision.DENY
        assert res.reason == Reason.TIME_BLOCK

    def test_emergency_mode_allows_known_user(self, engine):
        settings = {"emergency_mode": True}
        res = engine.evaluate("S001", settings=settings, simulated_time="03:00")
        assert res.decision == Decision.ALLOW
        assert res.reason == Reason.VALID
        assert "[EMERGENCY]" in res.display_name

    def test_emergency_mode_allows_unknown_user_without_crash(self, engine):
        """Bug remediation: Emergency mode must never crash on unknown user."""
        settings = {"emergency_mode": True}
        res = engine.evaluate("DOES_NOT_EXIST", settings=settings, simulated_time="03:00")
        assert res.decision == Decision.ALLOW
        assert res.reason == Reason.VALID
        assert res.display_name == "[EMERGENCY] Unknown User"

    def test_default_settings_used_when_none(self, engine):
        res = engine.evaluate("S001", settings=None, simulated_time="12:00")
        assert res.decision == Decision.ALLOW

    def test_empty_settings_dict_fails_closed(self, engine):
        res = engine.evaluate("S001", settings={}, simulated_time="12:00")
        assert res.decision == Decision.DENY
        assert res.reason == Reason.TIME_BLOCK

    @pytest.mark.parametrize("partial_settings", [
        {"emergency_mode": False},
        {"access_window_start": "07:00"},
        {"access_window_end": "21:00"},
    ])
    def test_partial_settings_missing_window_fails_closed(self, engine, partial_settings):
        res = engine.evaluate("S001", settings=partial_settings, simulated_time="12:00")
        assert res.decision == Decision.DENY
        assert res.reason == Reason.TIME_BLOCK

    @pytest.mark.parametrize("bad_settings", ["invalid", [], 123, True])
    def test_invalid_settings_type_fails_safely(self, engine, bad_settings):
        res = engine.evaluate("S001", settings=bad_settings, simulated_time="12:00")
        assert res.decision == Decision.DENY
        assert len(res.state_hash) == 64

    @pytest.mark.parametrize("bad_record", [
        {},
        {"role": "Resident"},
        {"name": None, "role": "Resident"},
        {"name": "", "role": "Resident"},
        {"name": "   ", "role": "Resident"},
        {"name": 123, "role": "Resident"},
        "malformed_string_record",
        None,
    ])
    def test_malformed_user_record_fails_safely(self, bad_record):
        eng = RuleEngine(user_registry={"BAD1": bad_record})
        res = eng.evaluate("BAD1", simulated_time="12:00")
        assert res.decision == Decision.DENY
        assert res.reason == Reason.UNKNOWN
        assert res.display_name == "Unknown User"

        emg = eng.evaluate("BAD1", settings={"emergency_mode": True}, simulated_time="03:00")
        assert emg.decision == Decision.ALLOW
        assert emg.display_name == "[EMERGENCY] Unknown User"

    @pytest.mark.parametrize("bad_user_id", [None, "", "   ", 123, ["S001"], {"id": "S001"}])
    def test_invalid_user_id_types_handled_safely(self, engine, bad_user_id):
        res = engine.evaluate(bad_user_id, simulated_time="12:00")
        assert res.decision == Decision.DENY
        assert res.reason == Reason.UNKNOWN
        assert res.display_name == "Unknown User"
        assert len(res.state_hash) == 64

    def test_deterministic_execution_50_runs(self, engine):
        """
        Quality Gate: Deterministic execution:
        50 consecutive runs must produce identical SHA-256 state hashes.
        """
        hashes = set()
        for _ in range(50):
            res = engine.evaluate("S001", simulated_time="14:30")
            hashes.add(res.state_hash)

        assert len(hashes) == 1, f"Expected 1 unique hash across 50 runs, got {len(hashes)}"


class TestComputeStateHash:
    def test_json_compatible_hash_matches_canonical_sha256(self):
        import hashlib
        import json

        state = {
            "user_id": "S001",
            "decision": "ALLOW",
            "active": True,
            "count": 3,
            "score": 1.5,
            "tags": ["a", "b"],
            "meta": None,
        }
        expected = hashlib.sha256(
            json.dumps(state, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
        ).hexdigest()
        assert compute_state_hash(state) == expected

    def test_key_order_invariance_and_50_run_stability(self):
        s1 = {"b": 2, "a": {"y": 1, "x": 0}}
        s2 = {"a": {"x": 0, "y": 1}, "b": 2}
        hashes = {compute_state_hash(s1) for _ in range(50)}
        assert len(hashes) == 1
        assert compute_state_hash(s1) == compute_state_hash(s2)

    def test_sets_deterministic_and_collision_free(self):
        h1 = compute_state_hash({"roles": {"admin", "resident", 1}})
        h2 = compute_state_hash({"roles": {1, "resident", "admin"}})
        assert h1 == h2

        h_list = compute_state_hash({"roles": [1, "admin", "resident"]})
        assert h1 != h_list

        h_frozen = compute_state_hash({"roles": frozenset({1, "admin", "resident"})})
        assert h1 != h_frozen

    def test_rejects_unsupported_objects(self):
        class CustomObject:
            pass

        with pytest.raises(TypeError):
            compute_state_hash({"obj": CustomObject()})
        with pytest.raises(TypeError):
            compute_state_hash({"raw": b"bytes"})
        with pytest.raises(TypeError):
            compute_state_hash("not_a_mapping")  # type: ignore[arg-type]

    @pytest.mark.parametrize("bad_float", [float("nan"), float("inf"), float("-inf")])
    def test_rejects_non_finite_floats(self, bad_float):
        with pytest.raises(ValueError):
            compute_state_hash({"val": bad_float})

    def test_rejects_ambiguous_non_string_mapping_keys(self):
        with pytest.raises(TypeError):
            compute_state_hash({1: "int_key", "1": "str_key"})  # type: ignore[dict-item]


class TestRuleEvaluationResultSchema:
    def test_valid_payload_and_defaults(self):
        res = RuleEvaluationResult(
            decision=Decision.ALLOW,
            reason=Reason.VALID,
            display_name="Soham (Resident)",
            state_hash="a" * 64,
        )
        assert res.decision == Decision.ALLOW
        assert res.reason == Reason.VALID
        assert isinstance(res.evaluated_at, str)
        assert len(res.evaluated_at) > 0

    def test_extra_fields_forbidden(self):
        with pytest.raises(ValidationError):
            RuleEvaluationResult(
                decision=Decision.ALLOW,
                reason=Reason.VALID,
                display_name="Soham (Resident)",
                state_hash="a" * 64,
                unexpected_field="bad",
            )

    def test_missing_required_fields_rejected(self):
        with pytest.raises(ValidationError):
            RuleEvaluationResult(
                decision=Decision.ALLOW,
                reason=Reason.VALID,
                display_name="Soham (Resident)",
            )

    def test_invalid_enum_rejected(self):
        with pytest.raises(ValidationError):
            RuleEvaluationResult(
                decision="INVALID_DECISION",
                reason=Reason.VALID,
                display_name="Soham (Resident)",
                state_hash="a" * 64,
            )
