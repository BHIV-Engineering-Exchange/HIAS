"""
Integration & hardening tests for backend/app/main.py:
- Strict whitespace and HH:MM settings validation
- Safe /events and /users/search and /alerts pagination bounds
- Duplicate user/ref_id/RFID checks & SQLite IntegrityError rollback handling
- Malformed review timestamp resilience in /review/action
- ErrorBoundaryMiddleware + CORSMiddleware headers on 200/422/404/500 responses
- Startup/shutdown settings loading, SSE event stream, gate/sync/report/export/camera routes
"""
from __future__ import annotations

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import main as backend_main
from app.database import Base, get_db
from app.engine import seed_db
from app.models import Event, Gate, GateSyncStatus, Setting, User
from app.schemas import ControllerEvent, Decision, Direction, Method, Reason


@pytest.fixture
def isolated_backend():
    """Provides a clean per-test SQLite DB, restores app state and overrides afterwards."""
    eng = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=eng)
    SessionCls = sessionmaker(autocommit=False, autoflush=False, bind=eng)
    sess = SessionCls()
    seed_db(sess)
    sess.close()

    def _override_db():
        db = SessionCls()
        try:
            yield db
        finally:
            db.close()

    prev_override = backend_main.app.dependency_overrides.get(get_db)
    prev_settings = dict(backend_main.SYSTEM_SETTINGS)
    prev_cache = dict(backend_main.DUPLICATE_CACHE)
    prev_queue = dict(backend_main.REVIEW_QUEUE)
    prev_sse = list(backend_main.SSE_CLIENTS)

    backend_main.app.dependency_overrides[get_db] = _override_db
    backend_main.DUPLICATE_CACHE.clear()
    backend_main.REVIEW_QUEUE.clear()
    backend_main.SSE_CLIENTS.clear()
    backend_main.SYSTEM_SETTINGS.update({
        "emergency_mode": False,
        "access_window_start": "00:00",
        "access_window_end": "23:59",
        "require_admin_approval": False,
    })

    try:
        with patch("app.main.open_gate"):
            with TestClient(backend_main.app, raise_server_exceptions=False) as client:
                yield client, SessionCls
    finally:
        if prev_override is not None:
            backend_main.app.dependency_overrides[get_db] = prev_override
        else:
            backend_main.app.dependency_overrides.pop(get_db, None)
        backend_main.SYSTEM_SETTINGS.clear()
        backend_main.SYSTEM_SETTINGS.update(prev_settings)
        backend_main.DUPLICATE_CACHE.clear()
        backend_main.DUPLICATE_CACHE.update(prev_cache)
        backend_main.REVIEW_QUEUE.clear()
        backend_main.REVIEW_QUEUE.update(prev_queue)
        backend_main.SSE_CLIENTS.clear()
        backend_main.SSE_CLIENTS.extend(prev_sse)


class TestBackendHardeningAndValidation:
    def test_security_headers_present_on_200_422_404(self, isolated_backend):
        client, _ = isolated_backend
        r_ok = client.get("/health", headers={"X-Trace-ID": "trace-backend-01"})
        assert r_ok.status_code == 200
        assert r_ok.headers["X-Trace-ID"] == "trace-backend-01"
        assert r_ok.headers["X-Content-Type-Options"] == "nosniff"
        assert r_ok.headers["X-Frame-Options"] == "DENY"

        r_422 = client.post("/access/event", json={"user_id": "   ", "method": "RFID", "device_id": "d1"})
        assert r_422.status_code == 422
        assert r_422.headers["X-Content-Type-Options"] == "nosniff"
        assert r_422.headers["X-Frame-Options"] == "DENY"

        r_404 = client.get("/users/NO_SUCH_USER/credentials")
        assert r_404.status_code == 404
        assert r_404.headers["X-Frame-Options"] == "DENY"

    def test_settings_invalid_hhmm_rejected_and_corrupt_settings_fail_closed(self, isolated_backend):
        client, _ = isolated_backend
        for bad_time in ("99:99", "24:00", "7:00", "bad"):
            resp = client.post("/settings", json={"access_window_start": bad_time})
            assert resp.status_code == 422

        # Even if runtime settings dict is corrupted externally, /access/event fails closed instead of 500
        backend_main.SYSTEM_SETTINGS["access_window_start"] = "99:99"
        resp_eval = client.post("/access/event", json={"user_id": "S001", "method": "RFID", "device_id": "GATE_GIRLS_IN"})
        assert resp_eval.status_code == 200
        assert resp_eval.json()["decision"] == "DENY"
        assert resp_eval.json()["reason"] == "TIME_BLOCK"

    def test_events_pagination_bounds_and_corrupt_enum_resilience(self, isolated_backend):
        client, SessionCls = isolated_backend
        assert client.get("/events?limit=0").status_code == 422
        assert client.get("/events?limit=-5").status_code == 422
        assert client.get("/events?limit=1001").status_code == 422
        assert client.get("/events?offset=-1").status_code == 422

        client.post("/access/event", json={"user_id": "S001", "method": "RFID", "device_id": "GATE_GIRLS_IN"})
        assert backend_main._safe_enum(Direction, "BAD_VAL", Direction.IN) == Direction.IN
        r_ok = client.get("/events?limit=1&offset=0")
        assert r_ok.status_code == 200
        assert len(r_ok.json()) == 1

    def test_enrollment_duplicates_and_integrity_error_safety(self, isolated_backend):
        client, SessionCls = isolated_backend
        # Whitespace rejected
        assert client.post("/users", json={"user_id": "   ", "name": "Valid"}).status_code == 422
        assert client.post("/users/enroll", json={"user_id": "U200", "name": "   "}).status_code == 422

        # Default placeholder credential collision avoidance & duplicate checks
        r1 = client.post("/users/enroll", json={"user_id": "U201", "name": "Resident One", "ref_user_id": 5001, "auto_sync": False})
        assert r1.status_code == 200
        assert client.post("/users/enroll", json={"user_id": "U202", "name": "Resident Two", "ref_user_id": 5001, "auto_sync": False}).status_code == 409
        assert client.post("/users", json={"user_id": "U203", "name": "Resident Three", "ref_user_id": 5001}).status_code == 409
        assert client.post("/users", json={"user_id": "U204", "name": "Resident Four", "rfid_card": "3280168263"}).status_code == 409

        # Direct IntegrityError & SQLAlchemyError simulation via _commit_with_boundary
        db = SessionCls()
        try:
            with patch.object(db, "commit", side_effect=IntegrityError("stmt", {}, Exception("dup"))):
                with pytest.raises(Exception) as exc_info:
                    backend_main._commit_with_boundary(db, "Conflict")
                assert exc_info.value.status_code == 409
            with patch.object(db, "commit", side_effect=SQLAlchemyError("db down")):
                with pytest.raises(Exception) as exc_info2:
                    backend_main._commit_with_boundary(db, "Conflict")
                assert exc_info2.value.status_code == 500
                assert "db down" not in exc_info2.value.detail
        finally:
            db.close()

    def test_error_boundary_sanitizes_unhandled_500(self, isolated_backend):
        client, _ = isolated_backend
        with patch("app.main.process_access_request", side_effect=RuntimeError("SECRET_SQL_PATH")):
            resp = client.post(
                "/access/event",
                json={"user_id": "S001", "method": "RFID", "device_id": "door_01"},
                headers={"Origin": "http://localhost:5173"},
            )
            assert resp.status_code == 500
            body = resp.json()
            assert "SECRET_SQL_PATH" not in str(body)
            assert resp.headers["X-Content-Type-Options"] == "nosniff"
            assert resp.headers["X-Frame-Options"] == "DENY"
            assert "access-control-allow-origin" in resp.headers

    def test_review_queue_action_and_malformed_timestamp_resilience(self, isolated_backend):
        client, SessionCls = isolated_backend
        assert client.post("/review/action", json={"trace_id": "missing", "action": "confirm"}).status_code == 404
        assert client.post("/review/action", json={"trace_id": "   ", "action": "confirm"}).status_code == 422

        r_sim = client.post("/simulate/review")
        assert r_sim.status_code == 200
        assert len(client.get("/review/queue").json()) == 1

        # Inject malformed timestamp into REVIEW_QUEUE event without an existing DB Event row
        bad_trace = "trace-malformed-ts-01"
        backend_main.REVIEW_QUEUE[bad_trace] = ControllerEvent(
            trace_id=bad_trace,
            user_id="S001",
            name="Soham Kotkar",
            direction=Direction.IN,
            method=Method.FACE,
            decision=Decision.REVIEW,
            reason=Reason.UNKNOWN,
            device_id="cam_01",
            timestamp="not-a-timestamp",
        )
        r_confirm = client.post("/review/action", json={"trace_id": bad_trace, "action": "confirm"})
        assert r_confirm.status_code == 200
        assert r_confirm.json()["decision"] == "ALLOW"

        # Reject path on simulated event
        sim_trace = r_sim.json()["trace_id"]
        r_reject = client.post("/review/action", json={"trace_id": sim_trace, "action": "reject"})
        assert r_reject.status_code == 200
        assert r_reject.json()["decision"] == "DENY"


class TestBackendRoutesAndCoverage:
    def test_users_search_credentials_gates_sync_reports_alerts(self, isolated_backend):
        client, SessionCls = isolated_backend

        # /users/search & /{user_id}/credentials
        assert len(client.get("/users/search?q=Soham&limit=5").json()) >= 1
        assert len(client.get("/users/S001/credentials").json()) >= 1
        r_cred = client.post("/users/S001/credentials", json={"type": "RFID", "card_number": "9900112233"})
        assert r_cred.status_code == 200
        assert client.post("/users/S001/credentials", json={"type": "RFID", "card_number": "9900112233"}).status_code == 409
        assert client.post("/users/NO_USER/credentials", json={"type": "RFID", "card_number": "111"}).status_code == 404

        # /gates & /sync
        assert len(client.get("/gates").json()) >= 1
        assert client.post("/gates", json={"gate_id": "GATE_TEST_01", "name": "Test Gate", "device_type": "MOCK"}).status_code == 200
        assert client.post("/gates", json={"gate_id": "GATE_TEST_01", "name": "Dup Gate"}).status_code == 400
        assert client.post("/gates/MISSING/sync").status_code == 404
        with patch("app.main.SyncWorker.retry_failed_syncs", new_callable=AsyncMock, return_value={"retried_count": 0, "details": []}):
            assert client.post("/gates/GATE_TEST_01/sync").status_code == 200
            assert client.post("/sync/retry").status_code == 200
        assert "summary" in client.get("/sync/status").json()

        # Generate DENY and MANUAL events so /reports/stats, /reports/export, /alerts exercise all branches
        client.post("/access/event", json={"user_id": "UNKNOWN_USER_X", "method": "RFID", "device_id": "GATE_GIRLS_IN"})
        client.post("/manual/override", json={"reason": "Fire drill"})
        assert "hourly_distribution" in client.get("/reports/stats").json()
        r_csv = client.get("/reports/export")
        assert r_csv.status_code == 200
        assert "text/csv" in r_csv.headers["content-type"]
        alerts = client.get("/alerts?limit=10").json()
        assert any(a["type"] == "Security" for a in alerts)
        assert any(a["type"] == "System" for a in alerts)
        assert client.post("/alerts/clear").status_code == 200

    def test_camera_intelligence_integration_paths(self, isolated_backend, monkeypatch):
        client, _ = isolated_backend
        url = "/integrations/camera-intelligence/event"
        payload = {
            "trace_id": "HIAS-20261207-abcdef12-000001",
            "timestamp": "2026-12-07T10:00:00Z",
            "student_id": "STU0000001",
            "event": "ENTRY",
            "confidence": 0.95,
            "status": "AUTO",
            "source_service": "confidence_service",
        }

        assert client.post(url, json=payload).status_code == 403

        monkeypatch.setenv("STORAGE_REQUEST_TIMEOUT", "not-a-float")
        with patch("app.camera_intelligence.CAMERA_INTELLIGENCE_ENABLED", True), \
             patch("app.camera_intelligence.STUDENT_USER_MAPPING", {"STU0000001": "S001", "MISSING9": "S999"}):
            assert client.post(url, json={**payload, "student_id": "UNMAPPED1"}).status_code == 422
            assert client.post(url, json={**payload, "student_id": "MISSING9"}).status_code == 422

            ok_resp = MagicMock(status_code=200)
            ok_resp.json.return_value = {"status": "ACCEPTED", "event_id": "e1"}
            with patch("app.main.httpx.AsyncClient.post", new_callable=AsyncMock, return_value=ok_resp):
                r_ok = client.post(url, json=payload)
                assert r_ok.status_code == 200
                assert r_ok.json()["status"] == "AUDIT_RECORDED"

            dup_resp = MagicMock(status_code=200)
            dup_resp.json.return_value = {"status": "REJECTED", "reason": "duplicate trace_id"}
            with patch("app.main.httpx.AsyncClient.post", new_callable=AsyncMock, return_value=dup_resp):
                assert client.post(url, json=payload).status_code == 409

            rej_resp = MagicMock(status_code=200)
            rej_resp.json.return_value = {"status": "REJECTED", "reason": "schema error"}
            with patch("app.main.httpx.AsyncClient.post", new_callable=AsyncMock, return_value=rej_resp):
                assert client.post(url, json=payload).status_code == 502

            bad_json_resp = MagicMock(status_code=200)
            bad_json_resp.json.side_effect = ValueError("bad json")
            with patch("app.main.httpx.AsyncClient.post", new_callable=AsyncMock, return_value=bad_json_resp):
                assert client.post(url, json=payload).status_code == 502

            err_resp = MagicMock(status_code=500)
            with patch("app.main.httpx.AsyncClient.post", new_callable=AsyncMock, return_value=err_resp):
                assert client.post(url, json=payload).status_code == 502

            with patch("app.main.httpx.AsyncClient.post", new_callable=AsyncMock, side_effect=httpx.TimeoutException("t")):
                assert client.post(url, json=payload).status_code == 503

            with patch("app.main.httpx.AsyncClient.post", new_callable=AsyncMock, side_effect=httpx.ConnectError("internal-host-secret")):
                r_conn = client.post(url, json=payload)
                assert r_conn.status_code == 503
                assert "internal-host-secret" not in str(r_conn.json())

    @pytest.mark.asyncio
    async def test_startup_shutdown_and_sse_broadcast(self, isolated_backend):
        _, SessionCls = isolated_backend
        db = SessionCls()
        try:
            db.add(Setting(key="emergency_mode", value="False"))
            db.add(Setting(key="access_window_start", value="99:99"))  # Ignored safely
            db.add(Setting(key="access_window_end", value="22:00"))
            db.commit()
        finally:
            db.close()

        with patch("app.main.get_db", side_effect=lambda: iter([SessionCls()])), \
             patch("app.main.CosecWorker.start", new_callable=AsyncMock), \
             patch("app.main.CosecWorker.stop", new_callable=AsyncMock):
            await backend_main.startup_event()
            assert backend_main.SYSTEM_SETTINGS["access_window_end"] == "22:00"
            assert backend_main.SYSTEM_SETTINGS["access_window_start"] != "99:99"
            await backend_main.shutdown_event()

        # SSE broadcast handles dead queues without failing
        q_good = asyncio.Queue()
        q_bad = MagicMock()
        q_bad.put = AsyncMock(side_effect=RuntimeError("closed"))
        backend_main.SSE_CLIENTS.extend([q_good, q_bad])
        evt = ControllerEvent(
            user_id="S001",
            name="Soham",
            direction=Direction.IN,
            method=Method.RFID,
            decision=Decision.ALLOW,
            reason=Reason.VALID,
            device_id="door_in_01",
        )
        await backend_main.broadcast_event(evt)
        assert not q_good.empty()

        # Exercise /events/stream StreamingResponse body iterator cleanly
        mock_req = MagicMock()
        mock_req.is_disconnected = AsyncMock(side_effect=[False, True])
        stream_resp = await backend_main.event_stream(mock_req)
        gen = stream_resp.body_iterator
        first_chunk = await gen.__anext__()
        assert "event: ping" in first_chunk
        with patch("app.main.asyncio.wait_for", new_callable=AsyncMock, return_value='{"ok":true}'):
            data_chunk = await gen.__anext__()
            assert "data:" in data_chunk
        await gen.aclose()
