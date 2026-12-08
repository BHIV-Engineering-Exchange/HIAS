"""
Unit tests for backend/app/schemas.py — Pydantic model validation.
"""
import pytest
from pydantic import ValidationError
from app.schemas import (
    AccessInput, ReviewAction, ManualOverrideInput,
    UserEnrollInput, CredentialCreateInput, GateRegisterInput,
    GateSyncTriggerInput, SettingsUpdateInput, ControllerEvent,
    Method, Decision, Reason, Direction, CredentialType
)


class TestBackendAccessInput:
    def test_valid_payload(self):
        obj = AccessInput(user_id="S001", method=Method.RFID, device_id="door_01")
        assert obj.method == Method.RFID

    def test_invalid_method_enum_raises(self):
        with pytest.raises(ValidationError):
            AccessInput(user_id="S001", method="FINGER", device_id="door_01")

    def test_empty_user_id_raises(self):
        with pytest.raises(ValidationError):
            AccessInput(user_id="", method=Method.RFID, device_id="door_01")

    def test_empty_device_id_raises(self):
        with pytest.raises(ValidationError):
            AccessInput(user_id="S001", method=Method.RFID, device_id="")

    def test_missing_field_raises(self):
        with pytest.raises(ValidationError):
            AccessInput(user_id="S001", method=Method.RFID)

    def test_extra_fields_forbidden(self):
        with pytest.raises(ValidationError):
            AccessInput(user_id="S001", method=Method.RFID, device_id="door_01", admin=True)


class TestBackendReviewAction:
    def test_confirm_action_valid(self):
        obj = ReviewAction(trace_id="abc-123", action="confirm")
        assert obj.action == "confirm"

    def test_reject_action_valid(self):
        obj = ReviewAction(trace_id="abc-123", action="reject")
        assert obj.action == "reject"

    def test_invalid_action_literal_raises(self):
        with pytest.raises(ValidationError):
            ReviewAction(trace_id="abc-123", action="approve")

    def test_empty_trace_id_raises(self):
        with pytest.raises(ValidationError):
            ReviewAction(trace_id="", action="confirm")

    def test_missing_required_field_raises(self):
        with pytest.raises(ValidationError):
            ReviewAction(trace_id="abc-123")

    def test_extra_fields_forbidden(self):
        with pytest.raises(ValidationError):
            ReviewAction(trace_id="abc-123", action="confirm", override=True)


class TestBackendManualOverrideInput:
    def test_valid_with_reason(self):
        obj = ManualOverrideInput(reason="Testing override")
        assert obj.reason == "Testing override"

    def test_default_reason_applied(self):
        obj = ManualOverrideInput()
        assert obj.reason == "No reason provided"

    def test_empty_reason_raises(self):
        with pytest.raises(ValidationError):
            ManualOverrideInput(reason="")

    def test_extra_fields_forbidden(self):
        with pytest.raises(ValidationError):
            ManualOverrideInput(reason="Testing override", role="Admin")


class TestBackendUserEnrollInput:
    def test_valid_user(self):
        obj = UserEnrollInput(user_id="U100", name="Test User")
        assert obj.role == "Resident"

    def test_custom_role(self):
        obj = UserEnrollInput(user_id="U100", name="Admin", role="Admin")
        assert obj.role == "Admin"

    def test_empty_user_id_raises(self):
        with pytest.raises(ValidationError):
            UserEnrollInput(user_id="", name="Valid Name")

    def test_empty_name_raises(self):
        with pytest.raises(ValidationError):
            UserEnrollInput(user_id="U100", name="")

    def test_missing_required_field_raises(self):
        with pytest.raises(ValidationError):
            UserEnrollInput(user_id="U100")

    def test_extra_fields_forbidden(self):
        with pytest.raises(ValidationError):
            UserEnrollInput(user_id="U100", name="Test User", is_superuser=True)


class TestBackendCredentialCreateInput:
    def test_valid_payload_and_defaults(self):
        obj = CredentialCreateInput(type=CredentialType.RFID, card_number="CARD-001")
        assert obj.type == CredentialType.RFID
        assert obj.card_number == "CARD-001"
        assert obj.face_data is None

    def test_missing_required_type_raises(self):
        with pytest.raises(ValidationError):
            CredentialCreateInput(card_number="CARD-001")

    def test_extra_fields_forbidden(self):
        with pytest.raises(ValidationError):
            CredentialCreateInput(type=CredentialType.RFID, extra_secret="xyz")


class TestBackendGateRegisterInput:
    def test_valid_payload_and_defaults(self):
        obj = GateRegisterInput(gate_id="gate_01", name="Main Gate")
        assert obj.location == "Hostel Campus"
        assert obj.direction == Direction.IN
        assert obj.device_port == 80
        assert obj.is_active is True

    def test_empty_gate_id_or_name_raises(self):
        with pytest.raises(ValidationError):
            GateRegisterInput(gate_id="", name="Main Gate")
        with pytest.raises(ValidationError):
            GateRegisterInput(gate_id="gate_01", name="")

    def test_missing_required_fields_raises(self):
        with pytest.raises(ValidationError):
            GateRegisterInput(gate_id="gate_01")

    def test_extra_fields_forbidden(self):
        with pytest.raises(ValidationError):
            GateRegisterInput(gate_id="gate_01", name="Main Gate", firmware="1.0")


class TestBackendGateSyncTriggerInput:
    def test_valid_defaults_and_fields(self):
        obj = GateSyncTriggerInput()
        assert obj.gate_id is None
        assert obj.user_id is None
        obj2 = GateSyncTriggerInput(gate_id="gate_01", user_id="S001")
        assert obj2.gate_id == "gate_01"

    def test_extra_fields_forbidden(self):
        with pytest.raises(ValidationError):
            GateSyncTriggerInput(gate_id="gate_01", force_reset=True)


class TestBackendSettingsUpdateInput:
    def test_valid_partial_update(self):
        obj = SettingsUpdateInput(emergency_mode=True)
        assert obj.emergency_mode is True
        assert obj.access_window_start is None

    def test_all_fields(self):
        obj = SettingsUpdateInput(
            emergency_mode=False,
            access_window_start="06:00",
            access_window_end="22:00",
            require_admin_approval=True
        )
        assert obj.access_window_start == "06:00"

    def test_extra_fields_forbidden(self):
        with pytest.raises(ValidationError):
            SettingsUpdateInput(unrecognized_key="bad")

    def test_none_values_excluded_on_dump(self):
        obj = SettingsUpdateInput(emergency_mode=True)
        dumped = obj.model_dump(exclude_none=True)
        assert "access_window_start" not in dumped
        assert dumped["emergency_mode"] is True


class TestBackendControllerEvent:
    def test_defaults_generated(self):
        event = ControllerEvent(
            user_id="S001",
            name="Soham",
            direction=Direction.IN,
            method=Method.RFID,
            decision=Decision.ALLOW,
            reason=Reason.VALID,
            device_id="door_01"
        )
        assert len(event.trace_id) == 36
        assert event.timestamp is not None


class TestBackendWhitespaceAndTimeValidation:
    @pytest.mark.parametrize("bad_ws", ["   ", "\t\n"])
    def test_whitespace_rejected_across_models(self, bad_ws):
        with pytest.raises(ValidationError):
            AccessInput(user_id=bad_ws, method=Method.RFID, device_id="door_01")
        with pytest.raises(ValidationError):
            AccessInput(user_id="S001", method=Method.RFID, device_id=bad_ws)
        with pytest.raises(ValidationError):
            ReviewAction(trace_id=bad_ws, action="confirm")
        with pytest.raises(ValidationError):
            ManualOverrideInput(reason=bad_ws)
        with pytest.raises(ValidationError):
            UserEnrollInput(user_id=bad_ws, name="Valid")
        with pytest.raises(ValidationError):
            UserEnrollInput(user_id="U101", name=bad_ws)
        with pytest.raises(ValidationError):
            UserEnrollInput(user_id="U101", name="Valid", rfid_card=bad_ws)
        with pytest.raises(ValidationError):
            CredentialCreateInput(type=CredentialType.RFID, card_number=bad_ws)
        with pytest.raises(ValidationError):
            GateRegisterInput(gate_id=bad_ws, name="Gate")
        with pytest.raises(ValidationError):
            GateRegisterInput(gate_id="G1", name=bad_ws)
        with pytest.raises(ValidationError):
            GateSyncTriggerInput(gate_id=bad_ws)

    def test_gate_port_bounds(self):
        with pytest.raises(ValidationError):
            GateRegisterInput(gate_id="G1", name="Gate", device_port=0)
        with pytest.raises(ValidationError):
            GateRegisterInput(gate_id="G1", name="Gate", device_port=65536)

    @pytest.mark.parametrize("bad_time", ["99:99", "24:00", "12:60", "7:00", "bad", "", "   "])
    def test_settings_rejects_invalid_hhmm(self, bad_time):
        with pytest.raises(ValidationError):
            SettingsUpdateInput(access_window_start=bad_time)
        with pytest.raises(ValidationError):
            SettingsUpdateInput(access_window_end=bad_time)

    def test_optional_none_and_whitespace_validators(self):
        enroll = UserEnrollInput(
            user_id=" U300 ",
            name=" Alice ",
            role=" Resident ",
            department=None,
            rfid_card=None,
            face_data=None,
        )
        assert enroll.user_id == "U300"
        assert enroll.department is None

        cred = CredentialCreateInput(type=CredentialType.PIN, card_number=None, face_data=None)
        assert cred.card_number is None

        with pytest.raises(ValidationError):
            UserEnrollInput(user_id="U300", name="Alice", role="   ")
        acc = AccessInput(user_id="S001", method="  RFID  ", device_id="d1")
        assert acc.method == Method.RFID
        sync_in = GateSyncTriggerInput(gate_id=None, user_id=" S001 ")
        assert sync_in.gate_id is None and sync_in.user_id == "S001"

    def test_missing_required_field_raises(self):
        with pytest.raises(ValidationError):
            ControllerEvent(
                user_id="S001",
                name="Soham",
                direction=Direction.IN,
                method=Method.RFID,
                decision=Decision.ALLOW,
                reason=Reason.VALID,
            )

    def test_extra_fields_forbidden(self):
        with pytest.raises(ValidationError):
            ControllerEvent(
                user_id="S001",
                name="Soham",
                direction=Direction.IN,
                method=Method.RFID,
                decision=Decision.ALLOW,
                reason=Reason.VALID,
                device_id="door_01",
                unexpected_field="bad"
            )
