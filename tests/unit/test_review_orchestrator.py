"""
Unit tests for task_selector/review_orchestrator.py
Tests:
  - Enqueue and retrieval of review items
  - Strict confirm/reject actions
  - Schema validation error boundaries
"""
import threading
from concurrent.futures import ThreadPoolExecutor
import pytest
from pydantic import ValidationError
from task_selector.review_orchestrator import (
    ReviewOrchestrator,
    ReviewAction,
    ManualOverrideInput,
    QueuedReviewItem,
)


class TestReviewOrchestrator:
    @pytest.fixture
    def orchestrator(self):
        return ReviewOrchestrator()

    def test_enqueue_and_get_pending(self, orchestrator):
        item = orchestrator.enqueue("trace-001", "S001", "FACE", "turnstile_01")
        assert item.status == "pending"
        assert item.trace_id == "trace-001"

        pending = orchestrator.get_pending()
        assert len(pending) == 1
        assert pending[0].trace_id == "trace-001"

    def test_resolve_confirm(self, orchestrator):
        orchestrator.enqueue("trace-002", "S002", "RFID", "gate_in")
        action = ReviewAction(trace_id="trace-002", action="confirm")
        resolved = orchestrator.resolve(action)
        assert resolved.status == "confirmed"
        assert len(orchestrator.get_pending()) == 0

    def test_resolve_reject(self, orchestrator):
        orchestrator.enqueue("trace-003", "S003", "RFID", "gate_in")
        action = ReviewAction(trace_id="trace-003", action="reject")
        resolved = orchestrator.resolve(action)
        assert resolved.status == "rejected"
        assert len(orchestrator.get_pending()) == 0

    def test_resolve_nonexistent_trace_raises_key_error(self, orchestrator):
        action = ReviewAction(trace_id="missing-trace", action="confirm")
        with pytest.raises(KeyError):
            orchestrator.resolve(action)

    def test_review_action_invalid_action_literal_raises(self):
        with pytest.raises(ValidationError):
            ReviewAction(trace_id="trace-123", action="approve")  # Not confirm or reject

    def test_manual_override_input_defaults(self):
        obj = ManualOverrideInput()
        assert obj.reason == "No reason provided"
        assert obj.operator_id == "admin"

    def test_manual_override_input_empty_reason_raises(self):
        with pytest.raises(ValidationError):
            ManualOverrideInput(reason="")

    def test_manual_override_input_empty_operator_id_raises(self):
        with pytest.raises(ValidationError):
            ManualOverrideInput(operator_id="")

    def test_review_action_missing_required_fields_raises(self):
        with pytest.raises(ValidationError):
            ReviewAction(trace_id="trace-123")
        with pytest.raises(ValidationError):
            ReviewAction(action="confirm")
        with pytest.raises(ValidationError):
            ReviewAction(trace_id="", action="confirm")

    def test_review_action_extra_fields_forbidden(self):
        with pytest.raises(ValidationError):
            ReviewAction(trace_id="trace-123", action="confirm", admin=True)

    def test_manual_override_input_extra_fields_forbidden(self):
        with pytest.raises(ValidationError):
            ManualOverrideInput(reason="Emergency", extra_role="root")

    def test_queued_review_item_valid_defaults_and_missing_fields(self):
        item = QueuedReviewItem(
            trace_id="trace-999",
            user_id="S001",
            method="RFID",
            device_id="gate_01",
        )
        assert item.status == "pending"
        assert item.resolution_notes is None
        assert item.enqueued_at

        with pytest.raises(ValidationError):
            QueuedReviewItem(trace_id="trace-999", user_id="S001", method="RFID")

    def test_queued_review_item_extra_fields_forbidden(self):
        with pytest.raises(ValidationError):
            QueuedReviewItem(
                trace_id="trace-999",
                user_id="S001",
                method="RFID",
                device_id="gate_01",
                unexpected="bad",
            )

    def test_duplicate_trace_id_while_pending_raises_and_preserves_original(self, orchestrator):
        orchestrator.enqueue("trace-dup-1", "S001", "RFID", "gate_in")
        with pytest.raises(ValueError, match="already exists"):
            orchestrator.enqueue("trace-dup-1", "S002", "FACE", "gate_out")

        pending = orchestrator.get_pending()
        assert len(pending) == 1
        assert pending[0].user_id == "S001"
        assert pending[0].method == "RFID"
        assert pending[0].device_id == "gate_in"

    @pytest.mark.parametrize("action_name,expected_status", [
        ("confirm", "confirmed"),
        ("reject", "rejected"),
    ])
    def test_duplicate_trace_id_after_resolution_raises_and_preserves_item(
        self, orchestrator, action_name, expected_status
    ):
        orchestrator.enqueue("trace-dup-2", "S001", "RFID", "gate_in")
        resolved = orchestrator.resolve(ReviewAction(trace_id="trace-dup-2", action=action_name))
        assert resolved.status == expected_status

        with pytest.raises(ValueError, match="already exists"):
            orchestrator.enqueue("trace-dup-2", "S002", "FACE", "gate_out")

        assert len(orchestrator.get_pending()) == 0

    @pytest.mark.parametrize("second_action", ["confirm", "reject"])
    def test_confirmed_item_cannot_be_resolved_again(self, orchestrator, second_action):
        orchestrator.enqueue("trace-conf-1", "S001", "RFID", "gate_in")
        orchestrator.resolve(ReviewAction(trace_id="trace-conf-1", action="confirm"))

        with pytest.raises(ValueError, match="already resolved"):
            orchestrator.resolve(ReviewAction(trace_id="trace-conf-1", action=second_action))

    @pytest.mark.parametrize("second_action", ["confirm", "reject"])
    def test_rejected_item_cannot_be_resolved_again(self, orchestrator, second_action):
        orchestrator.enqueue("trace-rej-1", "S001", "RFID", "gate_in")
        orchestrator.resolve(ReviewAction(trace_id="trace-rej-1", action="reject"))

        with pytest.raises(ValueError, match="already resolved"):
            orchestrator.resolve(ReviewAction(trace_id="trace-rej-1", action=second_action))

    @pytest.mark.parametrize("bad_value", ["", "   ", "\t\n"])
    def test_blank_and_whitespace_fields_rejected(self, orchestrator, bad_value):
        with pytest.raises(ValidationError):
            orchestrator.enqueue(bad_value, "S001", "RFID", "gate_in")
        with pytest.raises(ValidationError):
            orchestrator.enqueue("trace-ok", bad_value, "RFID", "gate_in")
        with pytest.raises(ValidationError):
            orchestrator.enqueue("trace-ok", "S001", bad_value, "gate_in")
        with pytest.raises(ValidationError):
            orchestrator.enqueue("trace-ok", "S001", "RFID", bad_value)
        with pytest.raises(ValidationError):
            ReviewAction(trace_id=bad_value, action="confirm")

    @pytest.mark.parametrize("bad_action_arg", [
        None,
        {"trace_id": "trace-001", "action": "confirm"},
        "confirm",
        123,
    ])
    def test_invalid_resolve_argument_rejected_safely(self, orchestrator, bad_action_arg):
        orchestrator.enqueue("trace-001", "S001", "RFID", "gate_in")
        with pytest.raises(TypeError):
            orchestrator.resolve(bad_action_arg)  # type: ignore[arg-type]

        bypassed_blank = ReviewAction.model_construct(trace_id="   ", action="confirm")
        with pytest.raises(ValueError):
            orchestrator.resolve(bypassed_blank)

    def test_unsupported_action_via_validation_bypass_rejected_without_mutation(self, orchestrator):
        orchestrator.enqueue("trace-bypass", "S001", "RFID", "gate_in")
        bypassed = ReviewAction.model_construct(trace_id="trace-bypass", action="approve")

        with pytest.raises(ValueError, match="Unsupported review action"):
            orchestrator.resolve(bypassed)

        pending = orchestrator.get_pending()
        assert len(pending) == 1
        assert pending[0].status == "pending"

    def test_returned_object_mutation_does_not_affect_internal_state(self, orchestrator):
        enqueued = orchestrator.enqueue("trace-mut", "S001", "RFID", "gate_in")
        enqueued.status = "confirmed"
        enqueued.user_id = "HACKED"

        pending = orchestrator.get_pending()
        assert len(pending) == 1
        assert pending[0].status == "pending"
        assert pending[0].user_id == "S001"

        pending[0].status = "rejected"
        assert orchestrator.get_pending()[0].status == "pending"

        resolved = orchestrator.resolve(ReviewAction(trace_id="trace-mut", action="confirm"))
        resolved.status = "pending"
        assert len(orchestrator.get_pending()) == 0
        with pytest.raises(ValueError, match="already resolved"):
            orchestrator.resolve(ReviewAction(trace_id="trace-mut", action="reject"))

    def test_concurrent_duplicate_enqueue_allows_exactly_one(self, orchestrator):
        workers = 12
        barrier = threading.Barrier(workers)

        def worker(idx: int) -> str:
            barrier.wait()
            try:
                orchestrator.enqueue("race-trace", f"U{idx}", "RFID", "gate_in")
                return "ok"
            except ValueError:
                return "duplicate"

        with ThreadPoolExecutor(max_workers=workers) as pool:
            outcomes = list(pool.map(worker, range(workers)))

        assert outcomes.count("ok") == 1
        assert outcomes.count("duplicate") == workers - 1
        assert len(orchestrator.get_pending()) == 1

    def test_concurrent_resolve_allows_exactly_one(self, orchestrator):
        orchestrator.enqueue("race-resolve", "S001", "RFID", "gate_in")
        workers = 12
        barrier = threading.Barrier(workers)

        def worker(idx: int) -> str:
            barrier.wait()
            act = "confirm" if idx % 2 == 0 else "reject"
            try:
                orchestrator.resolve(ReviewAction(trace_id="race-resolve", action=act))
                return "resolved"
            except ValueError:
                return "already_resolved"

        with ThreadPoolExecutor(max_workers=workers) as pool:
            outcomes = list(pool.map(worker, range(workers)))

        assert outcomes.count("resolved") == 1
        assert outcomes.count("already_resolved") == workers - 1
        assert len(orchestrator.get_pending()) == 0

    def test_concurrent_mixed_queue_operations_deterministic(self, orchestrator):
        total = 40
        barrier = threading.Barrier(3)

        def enqueuer():
            barrier.wait()
            for i in range(total):
                orchestrator.enqueue(f"t-{i}", f"U{i}", "RFID", "gate_in")

        def reader():
            barrier.wait()
            for _ in range(total):
                pending = orchestrator.get_pending()
                assert all(item.status == "pending" for item in pending)

        def resolver():
            barrier.wait()
            resolved_count = 0
            while resolved_count < total // 2:
                for item in orchestrator.get_pending():
                    if resolved_count >= total // 2:
                        break
                    try:
                        orchestrator.resolve(ReviewAction(trace_id=item.trace_id, action="confirm"))
                        resolved_count += 1
                    except ValueError:
                        pass

        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(enqueuer), pool.submit(reader), pool.submit(resolver)]
            for f in futures:
                f.result()

        assert len(orchestrator.get_pending()) == total - (total // 2)
