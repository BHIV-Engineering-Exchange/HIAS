"""
Integration tests for api/production.py
Tests:
  - Isolated per-test FastAPI app instances via create_production_app()
  - Strict Pydantic schema validation & whitespace rejection (HTTP 422)
  - Settings time-window validation, events limit bounds, safe user listing
  - Review action 404/409 error boundaries, direction inference, duplicate cache TTL/failure safety
  - Bounded event retention, thread safety under concurrency, CORS + security headers on 200/404/422/500
  - Manual override S100 identity preservation with operator_id audit recording
"""
from concurrent.futures import ThreadPoolExecutor
import threading
from unittest.mock import patch
import pytest
from fastapi.concurrency import run_in_threadpool
from fastapi.testclient import TestClient
from pydantic import ValidationError
from api.production import (
    MAX_EVENTS_RETENTION,
    AccessInput,
    ManualOverrideInput,
    ProductionEvent,
    SettingsUpdateInput,
    UserEnrollInput,
    _infer_direction,
    create_production_app,
)
from evaluation_engine.rule_engine import Decision, Reason, RuleEngine
from integrations.local_llm_client import LLMAnalysisResponse, LocalLLMClient
from task_selector.review_orchestrator import ReviewOrchestrator


@pytest.fixture
def isolated_app():
    return create_production_app()


@pytest.fixture
def client(isolated_app):
    with TestClient(isolated_app, raise_server_exceptions=False) as c:
        yield c


class TestProductionAPIHealth:
    def test_health_endpoint(self, client):
        resp = client.get("/health")
        assert resp.status_code == 200
        assert resp.json()["status"] == "healthy"


class TestProductionAPIAccessEvent:
    def test_valid_access_event(self, client):
        resp = client.post("/access/event", json={
            "user_id": "S001",
            "method": "RFID",
            "device_id": "main_turnstile_in"
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["decision"] == "ALLOW"
        assert data["direction"] == "IN"
        assert len(data["state_hash"]) == 64

    def test_duplicate_scan_suppressed(self, client):
        payload = {
            "user_id": "S002",
            "method": "RFID",
            "device_id": "gate_in_02"
        }
        resp1 = client.post("/access/event", json=payload)
        assert resp1.status_code == 200
        resp2 = client.post("/access/event", json=payload)
        assert resp2.status_code == 429

    def test_missing_required_field_returns_422(self, client):
        resp = client.post("/access/event", json={"user_id": "S001"})
        assert resp.status_code == 422

    def test_invalid_method_enum_returns_422(self, client):
        resp = client.post("/access/event", json={
            "user_id": "S001",
            "method": "INVALID_METHOD",
            "device_id": "gate_01"
        })
        assert resp.status_code == 422

    def test_empty_user_id_returns_422(self, client):
        resp = client.post("/access/event", json={
            "user_id": "",
            "method": "RFID",
            "device_id": "gate_01"
        })
        assert resp.status_code == 422

    def test_access_event_extra_field_returns_422(self, client):
        resp = client.post("/access/event", json={
            "user_id": "S001",
            "method": "RFID",
            "device_id": "gate_01",
            "admin": True
        })
        assert resp.status_code == 422

    @pytest.mark.parametrize("payload", [
        {"user_id": "   ", "method": "RFID", "device_id": "gate_in_01"},
        {"user_id": "S001", "method": "   ", "device_id": "gate_in_01"},
        {"user_id": "S001", "method": "RFID", "device_id": "   "},
    ])
    def test_whitespace_only_access_event_returns_422_and_no_state_mutation(self, client, payload):
        resp = client.post("/access/event", json=payload)
        assert resp.status_code == 422
        assert client.get("/events").json() == []

    def test_whitespace_stripped_on_valid_access_input(self, client):
        resp = client.post("/access/event", json={
            "user_id": "  S001  ",
            "method": "  RFID ",
            "device_id": "  gate_in_01  ",
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["user_id"] == "S001"
        assert data["method"] == "RFID"
        assert data["device_id"] == "gate_in_01"
        assert data["decision"] == "ALLOW"
        assert data["direction"] == "IN"


class TestDirectionInference:
    @pytest.mark.parametrize("device_id,expected", [
        ("main_exit_01", "OUT"),
        ("dining_gate_out", "OUT"),
        ("gate_in_01", "IN"),
        ("entry_gate_01", "IN"),
        ("GATE-ENTRY-02", "IN"),
        ("NORTH-EXIT-03", "OUT"),
        ("main_turnstile_in", "IN"),
        ("turnstile_dining", "OUT"),
        ("unknown_gate_01", "OUT"),
        ("entry_exit_ambiguous_01", "OUT"),
        ("in_out_gate", "OUT"),
    ])
    def test_infer_direction_helper_and_endpoint(self, client, device_id, expected):
        assert _infer_direction(device_id) == expected
        resp = client.post("/access/event", json={
            "user_id": "S001",
            "method": "RFID",
            "device_id": device_id,
        })
        assert resp.status_code == 200
        assert resp.json()["direction"] == expected


class TestProductionAPIManualOverride:
    def test_manual_override_valid(self, client):
        resp = client.post("/manual/override", json={"reason": "Fire drill bypass"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["user_id"] == "S100"
        assert data["operator_id"] == "admin"
        assert data["decision"] == "ALLOW"
        assert data["reason"] == "Fire drill bypass"
        assert "Admin / Staff" in data["name"]

    def test_manual_override_default_reason(self, client):
        resp = client.post("/manual/override", json={})
        assert resp.status_code == 200
        data = resp.json()
        assert data["user_id"] == "S100"
        assert data["operator_id"] == "admin"
        assert data["reason"] == "No reason provided"

    def test_manual_override_records_custom_operator_while_preserving_s100_identity(self, client):
        resp = client.post("/manual/override", json={
            "reason": "  Medical escort  ",
            "operator_id": "  warden_07  ",
        })
        assert resp.status_code == 200
        data = resp.json()
        assert data["user_id"] == "S100"
        assert data["operator_id"] == "warden_07"
        assert data["reason"] == "Medical escort"
        assert data["decision"] == "ALLOW"
        assert "[OVERRIDE] Admin / Staff" == data["name"]

    def test_manual_override_empty_reason_returns_422(self, client):
        resp = client.post("/manual/override", json={"reason": ""})
        assert resp.status_code == 422

    @pytest.mark.parametrize("payload", [
        {"reason": "   "},
        {"operator_id": ""},
        {"operator_id": "   "},
        {"reason": "Drill", "extra": "bad"},
    ])
    def test_manual_override_whitespace_and_extra_returns_422(self, client, payload):
        resp = client.post("/manual/override", json=payload)
        assert resp.status_code == 422
        assert client.get("/events").json() == []


class TestProductionAPISettings:
    def test_get_and_update_settings(self, client):
        resp = client.get("/settings")
        assert resp.status_code == 200
        assert "emergency_mode" in resp.json()

        update_resp = client.post("/settings", json={"emergency_mode": True})
        assert update_resp.status_code == 200
        assert update_resp.json()["emergency_mode"] is True

        # Reset
        client.post("/settings", json={"emergency_mode": False})

    def test_settings_forbidden_extra_fields_returns_422(self, client):
        resp = client.post("/settings", json={"unauthorized_key": "malicious"})
        assert resp.status_code == 422

    @pytest.mark.parametrize("start_val,end_val", [
        ("00:00", "23:59"),
        ("07:00", "21:00"),
        ("22:30", "06:15"),
        ("12:30", None),
        (None, "18:45"),
    ])
    def test_settings_valid_time_windows_accepted(self, client, start_val, end_val):
        payload = {}
        if start_val is not None:
            payload["access_window_start"] = start_val
        if end_val is not None:
            payload["access_window_end"] = end_val

        resp = client.post("/settings", json=payload)
        assert resp.status_code == 200
        if start_val is not None:
            assert resp.json()["access_window_start"] == start_val
        if end_val is not None:
            assert resp.json()["access_window_end"] == end_val

    @pytest.mark.parametrize("bad_time", [
        "99:99",
        "24:00",
        "12:60",
        "7:00",
        "07:0",
        "invalid",
        "",
        "   ",
        " 07:00",
    ])
    def test_settings_invalid_time_windows_rejected_without_mutating_state(self, client, bad_time):
        before = client.get("/settings").json()

        r1 = client.post("/settings", json={"access_window_start": bad_time})
        assert r1.status_code == 422
        assert client.get("/settings").json() == before

        r2 = client.post("/settings", json={"access_window_end": bad_time})
        assert r2.status_code == 422
        assert client.get("/settings").json() == before


class TestProductionAPIUsers:
    def test_enroll_user_valid(self, client):
        resp = client.post("/users", json={"user_id": "P500", "name": "Pritesh Patra", "role": "Candidate"})
        assert resp.status_code == 200
        assert resp.json()["user_id"] == "P500"

    def test_enroll_duplicate_user_returns_400(self, client):
        client.post("/users", json={"user_id": "P501", "name": "Resident A"})
        resp = client.post("/users", json={"user_id": "P501", "name": "Resident B"})
        assert resp.status_code == 400

    def test_enroll_user_missing_fields_returns_422(self, client):
        resp = client.post("/users", json={"user_id": "P502"})
        assert resp.status_code == 422

    def test_enroll_user_extra_field_returns_422(self, client):
        resp = client.post("/users", json={
            "user_id": "P503",
            "name": "Resident C",
            "is_superuser": True
        })
        assert resp.status_code == 422

    @pytest.mark.parametrize("payload", [
        {"user_id": "   ", "name": "Valid Name"},
        {"user_id": "P510", "name": "   "},
        {"user_id": "P510", "name": "Valid Name", "role": "   "},
    ])
    def test_enroll_user_whitespace_rejected_without_mutation(self, client, payload):
        before = client.get("/users").json()
        resp = client.post("/users", json=payload)
        assert resp.status_code == 422
        assert client.get("/users").json() == before

    def test_get_users_normal_and_incomplete_records_safe(self, client):
        resp = client.get("/users")
        assert resp.status_code == 200
        users = resp.json()
        assert any(u["user_id"] == "S001" and u["name"] == "Soham (Resident)" for u in users)

        incomplete_registry = {
            "S001": {"name": "Soham (Resident)", "role": "Resident"},
            "INC_NO_NAME": {"role": "Staff"},
            "INC_NO_ROLE": {"name": "Partial User"},
            "INC_BLANK": {"name": "   ", "role": ""},
            "INC_NON_DICT": "corrupt_entry",
        }
        with patch("api.production.RuleEngine", return_value=RuleEngine(user_registry=incomplete_registry)):
            app_with_incomplete = create_production_app()

        with TestClient(app_with_incomplete, raise_server_exceptions=False) as inc_client:
            inc_resp = inc_client.get("/users")
        assert inc_resp.status_code == 200
        by_id = {u["user_id"]: u for u in inc_resp.json()}
        assert by_id["S001"] == {"user_id": "S001", "name": "Soham (Resident)", "role": "Resident"}
        assert by_id["INC_NO_NAME"] == {"user_id": "INC_NO_NAME", "name": "Unknown", "role": "Staff"}
        assert by_id["INC_NO_ROLE"] == {"user_id": "INC_NO_ROLE", "name": "Partial User", "role": "Resident"}
        assert by_id["INC_BLANK"] == {"user_id": "INC_BLANK", "name": "Unknown", "role": "Resident"}
        assert by_id["INC_NON_DICT"] == {"user_id": "INC_NON_DICT", "name": "Unknown", "role": "Resident"}


class TestProductionAPIReview:
    def test_review_action_not_found_returns_404(self, client):
        resp = client.post("/review/action", json={"trace_id": "non-existent-trace", "action": "confirm"})
        assert resp.status_code == 404

    def test_review_action_invalid_action_returns_422(self, client):
        resp = client.post("/review/action", json={"trace_id": "trace-123", "action": "maybe"})
        assert resp.status_code == 422

    def test_review_action_whitespace_trace_id_returns_422(self, client):
        resp = client.post("/review/action", json={"trace_id": "   ", "action": "confirm"})
        assert resp.status_code == 422

    @pytest.mark.parametrize("first_action,second_action,expected_status", [
        ("confirm", "reject", "confirmed"),
        ("reject", "confirm", "rejected"),
    ])
    def test_review_lifecycle_and_duplicate_resolution_returns_409(
        self, client, first_action, second_action, expected_status
    ):
        s_resp = client.post("/settings", json={"require_admin_approval": True})
        assert s_resp.status_code == 200

        ev_resp = client.post("/access/event", json={
            "user_id": "S001",
            "method": "RFID",
            "device_id": "gate_in_01",
        })
        assert ev_resp.status_code == 200
        ev_data = ev_resp.json()
        assert ev_data["decision"] == "REVIEW"
        trace_id = ev_data["trace_id"]

        pending = client.get("/review/pending").json()
        assert len(pending) == 1
        assert pending[0]["trace_id"] == trace_id
        assert pending[0]["status"] == "pending"

        res1 = client.post("/review/action", json={"trace_id": trace_id, "action": first_action})
        assert res1.status_code == 200
        assert res1.json()["item"]["status"] == expected_status
        assert client.get("/review/pending").json() == []

        # Second resolution must return 409 Conflict (not 500) and keep original terminal state
        res2 = client.post("/review/action", json={"trace_id": trace_id, "action": second_action})
        assert res2.status_code == 409
        assert expected_status in res2.json()["detail"]


class TestProductionAPIEventsAndStats:
    def test_events_log(self, client):
        resp = client.get("/events")
        assert resp.status_code == 200
        assert isinstance(resp.json(), list)

    def test_stats_summary(self, client):
        resp = client.get("/stats/summary")
        assert resp.status_code == 200
        data = resp.json()
        assert "total" in data and "granted" in data and "denied" in data

    def test_events_limit_boundaries(self, client):
        for i in range(4):
            assert client.post("/manual/override", json={"reason": f"reason-{i}"}).status_code == 200

        r_default = client.get("/events")
        assert r_default.status_code == 200
        assert len(r_default.json()) == 4

        r_one = client.get("/events?limit=1")
        assert r_one.status_code == 200
        assert len(r_one.json()) == 1
        assert r_one.json()[0]["reason"] == "reason-3"

        r_two = client.get("/events?limit=2")
        assert r_two.status_code == 200
        assert [e["reason"] for e in r_two.json()] == ["reason-2", "reason-3"]

        for bad_limit in (0, -1, 1001):
            r_bad = client.get(f"/events?limit={bad_limit}")
            assert r_bad.status_code == 422

    def test_bounded_event_retention_evicts_oldest_and_updates_stats(self, client):
        total_sent = MAX_EVENTS_RETENTION + 5
        for i in range(total_sent):
            resp = client.post("/manual/override", json={"reason": f"ev-{i}"})
            assert resp.status_code == 200

        events = client.get(f"/events?limit={MAX_EVENTS_RETENTION}").json()
        assert len(events) == MAX_EVENTS_RETENTION
        assert events[0]["reason"] == "ev-5"
        assert events[-1]["reason"] == f"ev-{total_sent - 1}"

        stats = client.get("/stats/summary").json()
        assert stats["total"] == MAX_EVENTS_RETENTION
        assert stats["granted"] == MAX_EVENTS_RETENTION


class TestDuplicateCacheBehaviour:
    def test_duplicate_cache_ttl_expiry_and_pruning(self):
        clock = {"now": 100.0}
        with patch("api.production.time.monotonic", side_effect=lambda: clock["now"]):
            local_app = create_production_app()
            with TestClient(local_app, raise_server_exceptions=False) as c:
                p1 = {"user_id": "S001", "method": "RFID", "device_id": "gate_in_01"}
                p2 = {"user_id": "S002", "method": "RFID", "device_id": "gate_in_02"}

                assert c.post("/access/event", json=p1).status_code == 200
                clock["now"] = 100.5
                assert c.post("/access/event", json=p2).status_code == 200
                assert c.post("/access/event", json=p1).status_code == 429

                # Advance past 2.0s TTL for p1 (102.1 - 100.0 >= 2.0) while p2 is still active
                clock["now"] = 102.1
                assert c.post("/access/event", json=p1).status_code == 200
                assert c.post("/access/event", json=p2).status_code == 429

                # Advance past TTL for both p1 and p2 and verify expired entries are pruned
                clock["now"] = 105.0
                assert c.post("/access/event", json=p2).status_code == 200

                access_route = next(r for r in local_app.routes if getattr(r, "path", None) == "/access/event")
                cache_cells = [
                    cell.cell_contents
                    for cell in access_route.endpoint.__closure__
                    if isinstance(cell.cell_contents, dict) and ("S002", "gate_in_02") in cell.cell_contents
                ]
                assert len(cache_cells) == 1
                assert list(cache_cells[0].keys()) == [("S002", "gate_in_02")]

    def test_failed_evaluation_or_enqueue_does_not_poison_duplicate_cache(self):
        clock = {"now": 50.0}
        with patch("api.production.time.monotonic", side_effect=lambda: clock["now"]):
            local_app = create_production_app()
            with TestClient(local_app, raise_server_exceptions=False) as c:
                payload = {"user_id": "S001", "method": "RFID", "device_id": "gate_in_01"}

                with patch.object(RuleEngine, "evaluate", side_effect=RuntimeError("eval boom")):
                    r_err = c.post("/access/event", json=payload)
                    assert r_err.status_code == 500

                # Retry at exact same timestamp must succeed (not 429)
                r_ok = c.post("/access/event", json=payload)
                assert r_ok.status_code == 200

                # Also verify enqueue failure does not poison cache
                assert c.post("/settings", json={"require_admin_approval": True}).status_code == 200
                payload2 = {"user_id": "S002", "method": "RFID", "device_id": "gate_in_02"}
                with patch.object(ReviewOrchestrator, "enqueue", side_effect=RuntimeError("queue boom")):
                    r_err2 = c.post("/access/event", json=payload2)
                    assert r_err2.status_code == 500

                r_ok2 = c.post("/access/event", json=payload2)
                assert r_ok2.status_code == 200
                assert r_ok2.json()["decision"] == "REVIEW"


class TestProductionAPILLMAnalysis:
    def test_llm_analysis_fallback_endpoint(self, client):
        resp = client.post("/audit/llm-analysis", json={"prompt": "Verify audit convergence"})
        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is True
        assert data["is_fallback"] is True

    def test_llm_analysis_mocked_live_response_and_threadpool_offload(self):
        main_thread = threading.current_thread()
        caller_threads = []

        def fake_analyze(self, req):
            caller_threads.append(threading.current_thread())
            return LLMAnalysisResponse(
                success=True,
                response_text="Live audit passed.",
                model="llama3:8b",
                is_fallback=False,
                metadata={"eval_count": 12},
            )

        with patch.object(LocalLLMClient, "analyze", fake_analyze):
            with patch("api.production.run_in_threadpool", wraps=run_in_threadpool) as mock_pool:
                local_app = create_production_app()
                with TestClient(local_app, raise_server_exceptions=False) as c:
                    resp = c.post("/audit/llm-analysis", json={"prompt": "Audit access"})

        assert resp.status_code == 200
        data = resp.json()
        assert data["success"] is True
        assert data["is_fallback"] is False
        assert data["response_text"] == "Live audit passed."
        assert mock_pool.call_count == 1
        assert len(caller_threads) == 1
        assert caller_threads[0] is not main_thread

    @pytest.mark.parametrize("bad_payload", [
        {},
        {"prompt": ""},
        {"prompt": "   "},
        {"prompt": "Valid", "extra_key": "forbidden"},
    ])
    def test_llm_analysis_invalid_request_returns_422(self, client, bad_payload):
        resp = client.post("/audit/llm-analysis", json=bad_payload)
        assert resp.status_code == 422

    def test_llm_analysis_unexpected_error_not_swallowed(self):
        with patch.object(LocalLLMClient, "analyze", side_effect=RuntimeError("unexpected llm bug")):
            local_app = create_production_app()
            with TestClient(local_app, raise_server_exceptions=False) as c:
                resp = c.post("/audit/llm-analysis", json={"prompt": "Audit crash check"})
        assert resp.status_code == 500
        assert resp.json()["error"] == "InternalServerError"
        assert "unexpected llm bug" not in resp.text


class TestProductionMiddlewareAndCORS:
    def test_cors_and_security_headers_on_200_404_422_and_500(self):
        local_app = create_production_app()

        @local_app.get("/test-crash")
        def trigger_crash():
            raise RuntimeError("Simulated unhandled failure")

        origin = "http://localhost:3000"
        with TestClient(local_app, raise_server_exceptions=False) as c:
            r200 = c.get("/health", headers={"Origin": origin})
            assert r200.status_code == 200
            assert r200.headers.get("access-control-allow-origin") == "*"
            assert r200.headers.get("x-content-type-options") == "nosniff"
            assert r200.headers.get("x-frame-options") == "DENY"
            assert r200.headers.get("x-trace-id")

            r422 = c.post("/access/event", json={}, headers={"Origin": origin})
            assert r422.status_code == 422
            assert r422.headers.get("access-control-allow-origin") == "*"
            assert r422.headers.get("x-content-type-options") == "nosniff"
            assert r422.headers.get("x-frame-options") == "DENY"
            assert r422.headers.get("x-trace-id") == r422.json()["trace_id"]

            r404 = c.post("/review/action", json={"trace_id": "missing", "action": "confirm"}, headers={"Origin": origin})
            assert r404.status_code == 404
            assert r404.headers.get("access-control-allow-origin") == "*"
            assert r404.headers.get("x-content-type-options") == "nosniff"
            assert r404.headers.get("x-frame-options") == "DENY"
            assert r404.headers.get("x-trace-id") == r404.json()["trace_id"]

            r500 = c.get("/test-crash", headers={"Origin": origin})
            assert r500.status_code == 500
            assert r500.headers.get("access-control-allow-origin") == "*"
            assert r500.headers.get("x-content-type-options") == "nosniff"
            assert r500.headers.get("x-frame-options") == "DENY"
            assert r500.headers.get("x-trace-id") == r500.json()["trace_id"]
            assert "error_type" not in r500.json()
            assert "Simulated unhandled failure" not in r500.text


class TestProductionConcurrencyAndIsolation:
    def test_isolated_apps_do_not_share_state(self, client):
        assert client.post("/users", json={"user_id": "ISO_1", "name": "Isolated"}).status_code == 200
        other_app = create_production_app()
        with TestClient(other_app, raise_server_exceptions=False) as other_client:
            uids = {u["user_id"] for u in other_client.get("/users").json()}
            assert "ISO_1" not in uids

    def test_concurrent_duplicate_user_enrollment_allows_exactly_one(self, isolated_app):
        workers = 10
        barrier = threading.Barrier(workers)

        def enroll_worker(idx: int) -> int:
            with TestClient(isolated_app, raise_server_exceptions=False) as c:
                barrier.wait()
                resp = c.post("/users", json={"user_id": "RACE_U1", "name": f"User {idx}"})
                return resp.status_code

        with ThreadPoolExecutor(max_workers=workers) as pool:
            statuses = list(pool.map(enroll_worker, range(workers)))

        assert statuses.count(200) == 1
        assert statuses.count(400) == workers - 1

    def test_concurrent_duplicate_access_events_allow_exactly_one(self):
        with patch("api.production.time.monotonic", return_value=100.0):
            local_app = create_production_app()
            workers = 10
            barrier = threading.Barrier(workers)

            def access_worker(_: int) -> int:
                with TestClient(local_app, raise_server_exceptions=False) as c:
                    barrier.wait()
                    resp = c.post("/access/event", json={
                        "user_id": "S001",
                        "method": "RFID",
                        "device_id": "gate_in_01",
                    })
                    return resp.status_code

            with ThreadPoolExecutor(max_workers=workers) as pool:
                statuses = list(pool.map(access_worker, range(workers)))

        assert statuses.count(200) == 1
        assert statuses.count(429) == workers - 1

    def test_concurrent_event_appends_and_reads(self, isolated_app):
        writers = 6
        per_writer = 10
        barrier = threading.Barrier(writers + 2)

        def write_worker(wid: int) -> None:
            with TestClient(isolated_app, raise_server_exceptions=False) as c:
                barrier.wait()
                for i in range(per_writer):
                    r = c.post("/manual/override", json={"reason": f"w-{wid}-{i}"})
                    assert r.status_code == 200

        def read_worker(_: int) -> None:
            with TestClient(isolated_app, raise_server_exceptions=False) as c:
                barrier.wait()
                for _ in range(15):
                    assert c.get("/events?limit=20").status_code == 200
                    assert c.get("/stats/summary").status_code == 200

        with ThreadPoolExecutor(max_workers=writers + 2) as pool:
            futures = [pool.submit(write_worker, w) for w in range(writers)]
            futures.extend(pool.submit(read_worker, r) for r in range(2))
            for f in futures:
                f.result()

        with TestClient(isolated_app, raise_server_exceptions=False) as c:
            assert c.get("/stats/summary").json()["total"] == writers * per_writer

    def test_concurrent_settings_updates_and_access_evaluations(self, isolated_app):
        barrier = threading.Barrier(4)

        def updater() -> None:
            with TestClient(isolated_app, raise_server_exceptions=False) as c:
                barrier.wait()
                for i in range(10):
                    r = c.post("/settings", json={
                        "emergency_mode": (i % 2 == 0),
                        "access_window_start": "00:00",
                        "access_window_end": "23:59",
                    })
                    assert r.status_code == 200

        def evaluator(idx: int) -> None:
            with TestClient(isolated_app, raise_server_exceptions=False) as c:
                barrier.wait()
                for j in range(10):
                    r = c.post("/access/event", json={
                        "user_id": "S001",
                        "method": "RFID",
                        "device_id": f"gate_in_{idx}_{j}",
                    })
                    assert r.status_code == 200
                    assert r.json()["decision"] == "ALLOW"

        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(updater), *[pool.submit(evaluator, k) for k in range(3)]]
            for f in futures:
                f.result()


class TestProductionSchemasStrictValidation:
    def test_access_input_rejects_extra_fields(self):
        with pytest.raises(ValidationError):
            AccessInput(user_id="S001", method="RFID", device_id="gate_01", admin=True)

    def test_user_enroll_input_rejects_extra_fields(self):
        with pytest.raises(ValidationError):
            UserEnrollInput(user_id="P504", name="Test", extra_role="root")

    def test_manual_override_input_rejects_whitespace_and_extra_fields(self):
        with pytest.raises(ValidationError):
            ManualOverrideInput(reason="   ")
        with pytest.raises(ValidationError):
            ManualOverrideInput(operator_id="   ")
        with pytest.raises(ValidationError):
            ManualOverrideInput(reason="Ok", extra="bad")

    def test_settings_update_input_rejects_extra_fields(self):
        with pytest.raises(ValidationError):
            SettingsUpdateInput(unauthorized="x")

    def test_production_event_valid_and_rejects_extra_fields(self):
        ev = ProductionEvent(
            user_id="S001",
            operator_id="warden_01",
            name="Soham",
            direction="IN",
            method="RFID",
            decision=Decision.ALLOW,
            reason=Reason.VALID,
            device_id="gate_in_01",
            state_hash="a" * 64,
        )
        assert ev.user_id == "S001"
        assert ev.operator_id == "warden_01"
        with pytest.raises(ValidationError):
            ProductionEvent(
                user_id="S001",
                name="Soham",
                direction="IN",
                method="RFID",
                decision=Decision.ALLOW,
                reason=Reason.VALID,
                device_id="gate_in_01",
                state_hash="a" * 64,
                extra_meta="bad",
            )
