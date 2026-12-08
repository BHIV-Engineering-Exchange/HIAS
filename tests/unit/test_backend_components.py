"""
Unit tests for backend/app supporting modules:
- app/adapters/cosec.py
- app/background.py
- app/camera_intelligence.py
- app/database.py
- app/hardware.py
- app/logger.py
"""
from __future__ import annotations

import builtins
import importlib
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
import uuid

import httpx
import pytest
from sqlalchemy import create_engine
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app import camera_intelligence, database, hardware, logger as app_logger
from app.adapters.cosec import COSECAdapter
from app.background import CosecWorker, SyncWorker, _safe_poll_interval, resolve_identity
from app.engine import seed_db
from app.models import Credential, Gate, GateSyncStatus, User
from app.schemas import Direction, Method


def _make_session():
    eng = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    database.Base.metadata.create_all(bind=eng)
    SessionCls = sessionmaker(autocommit=False, autoflush=False, bind=eng)
    sess = SessionCls()
    seed_db(sess)
    return sess, SessionCls


def _mock_async_client(response=None, side_effect=None):
    client = AsyncMock()
    if side_effect is not None:
        client.get.side_effect = side_effect
        client.post.side_effect = side_effect
    else:
        client.get.return_value = response
        client.post.return_value = response
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=client)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm, client


# ---------------------------------------------------------------------------
# COSECAdapter HTTP & Parser Tests
# ---------------------------------------------------------------------------

class TestCOSECAdapter:
    def test_invalid_timeout_rejected(self):
        for bad in (0, -1, float("nan"), True, "fast"):
            with pytest.raises(ValueError):
                COSECAdapter("http://192.168.1.100", timeout_seconds=bad)

    @pytest.mark.asyncio
    async def test_cosec_missing_credentials_fails_safely_and_no_hardcoded_password(self, monkeypatch, caplog):
        monkeypatch.delenv("COSEC_USERNAME", raising=False)
        monkeypatch.delenv("COSEC_PASSWORD", raising=False)
        from app import background as bg_mod
        assert bg_mod.COSEC_CONFIG["password"] != "password123"

        adapter = COSECAdapter("http://192.168.1.100")
        assert adapter.has_credentials is False
        assert adapter.auth is None
        assert "password123" not in repr(adapter)

        with patch("app.adapters.cosec.httpx.AsyncClient") as mock_client:
            assert await adapter.check_device() is False
            assert await adapter.get_device_config() == {}
            assert await adapter.push_user("S001", 1001, "Soham") is False
            assert await adapter.push_credential("S001", "RFID", card_number="123") is False
            assert await adapter.delete_user("S001") is False
            assert await adapter.delete_credentials("S001") is False
            assert await adapter.open_door() is False
            assert await adapter.fetch_events() == []
            mock_client.assert_not_called()

        # Env-configured credentials work cleanly and are never logged on errors
        monkeypatch.setenv("COSEC_USERNAME", "cosec_svc_user")
        monkeypatch.setenv("COSEC_PASSWORD", "SuperSecretCosec99!")
        env_adapter = COSECAdapter("http://192.168.1.100")
        assert env_adapter.has_credentials is True
        assert env_adapter.auth == ("cosec_svc_user", "SuperSecretCosec99!")
        assert "SuperSecretCosec99!" not in repr(env_adapter)

        cm_err, _ = _mock_async_client(side_effect=RuntimeError("SuperSecretCosec99! auth failed"))
        with caplog.at_level("WARNING"), \
             patch("app.adapters.cosec.httpx.AsyncClient", return_value=cm_err):
            assert await env_adapter.push_user("S001", 1001, "Soham") is False
        assert "SuperSecretCosec99!" not in caplog.text
        assert "cosec_svc_user" not in caplog.text

    @pytest.mark.asyncio
    async def test_check_device_success_and_failure(self):
        adapter = COSECAdapter("http://192.168.1.100/", "test_user", "test_secret")
        ok_resp = MagicMock(status_code=200)
        cm, _ = _mock_async_client(response=ok_resp)
        with patch("app.adapters.cosec.httpx.AsyncClient", return_value=cm):
            assert await adapter.check_device() is True

        cm_err, _ = _mock_async_client(side_effect=httpx.ConnectError("down"))
        with patch("app.adapters.cosec.httpx.AsyncClient", return_value=cm_err):
            assert await adapter.check_device() is False

    @pytest.mark.asyncio
    async def test_get_device_config_success_and_error(self):
        adapter = COSECAdapter("http://192.168.1.100", "test_user", "test_secret")
        resp = MagicMock(status_code=200, text="device-name=GATE_A firmware=1.0 invalid_tok")
        cm, _ = _mock_async_client(response=resp)
        with patch("app.adapters.cosec.httpx.AsyncClient", return_value=cm):
            cfg = await adapter.get_device_config()
            assert cfg == {"device-name": "GATE_A", "firmware": "1.0"}

        cm_err, _ = _mock_async_client(side_effect=RuntimeError("boom"))
        with patch("app.adapters.cosec.httpx.AsyncClient", return_value=cm_err):
            assert await adapter.get_device_config() == {}

    @pytest.mark.asyncio
    async def test_push_user_and_credentials_and_deletes(self):
        adapter = COSECAdapter("http://192.168.1.100", "test_user", "test_secret")
        ok_resp = MagicMock(status_code=200, text="Response-Code=0")
        cm, client = _mock_async_client(response=ok_resp)
        with patch("app.adapters.cosec.httpx.AsyncClient", return_value=cm):
            assert await adapter.push_user("S001", 1001, "Soham Kotkar", card1="123456") is True
            assert await adapter.push_credential("S001", "RFID", card_number="123456") is True
            assert await adapter.push_credential("S001", "FACE", face_data=b"jpeg") is True
            assert await adapter.push_credential("S001", "UNKNOWN") is False
            assert await adapter.delete_user("S001") is True
            assert await adapter.delete_credentials("S001") is True
            assert client.get.call_count >= 4
            assert client.post.call_count == 1

        cm_err, _ = _mock_async_client(side_effect=httpx.TimeoutException("timeout"))
        with patch("app.adapters.cosec.httpx.AsyncClient", return_value=cm_err):
            assert await adapter.push_user("S001", 1001, "Soham") is False
            assert await adapter.push_credential("S001", "RFID", card_number="123456") is False
            assert await adapter.delete_user("S001") is False
            assert await adapter.delete_credentials("S001") is False

    @pytest.mark.asyncio
    async def test_open_door_official_legacy_and_error(self):
        adapter = COSECAdapter("http://192.168.1.100", "test_user", "test_secret")
        cm_ok, _ = _mock_async_client(response=MagicMock(status_code=200))
        with patch("app.adapters.cosec.httpx.AsyncClient", return_value=cm_ok):
            assert await adapter.open_door() is True

        client_fallback = AsyncMock()
        client_fallback.get.side_effect = [MagicMock(status_code=404), MagicMock(status_code=200)]
        cm_fb = MagicMock()
        cm_fb.__aenter__ = AsyncMock(return_value=client_fallback)
        cm_fb.__aexit__ = AsyncMock(return_value=False)
        with patch("app.adapters.cosec.httpx.AsyncClient", return_value=cm_fb):
            assert await adapter.open_door() is True

        cm_err, _ = _mock_async_client(side_effect=httpx.ConnectError("down"))
        with patch("app.adapters.cosec.httpx.AsyncClient", return_value=cm_err):
            assert await adapter.open_door() is False

    @pytest.mark.asyncio
    async def test_fetch_events_official_matrix_legacy_and_error(self):
        adapter = COSECAdapter("http://192.168.1.100", "test_user", "test_secret")
        matrix_xml = """
        <COSEC_API>
          <Events>
            <seq-No>105</seq-No>
            <detail-1>1001</detail-1>
            <detail-3>1025</detail-3>
            <date>2026-12-07</date>
            <time>10:00:00</time>
          </Events>
        </COSEC_API>
        """
        cm_ok, _ = _mock_async_client(response=MagicMock(status_code=200, text=matrix_xml))
        with patch("app.adapters.cosec.httpx.AsyncClient", return_value=cm_ok):
            evts = await adapter.fetch_events()
            assert len(evts) == 1
            assert evts[0]["index"] == 105
            assert evts[0]["method"] == Method.FACE
            assert evts[0]["direction"] == Direction.OUT

        client_leg = AsyncMock()
        client_leg.get.side_effect = [
            MagicMock(status_code=500, text=""),
            MagicMock(status_code=200, text="106,12,2026-12-07 10:01:00,card"),
        ]
        cm_leg = MagicMock()
        cm_leg.__aenter__ = AsyncMock(return_value=client_leg)
        cm_leg.__aexit__ = AsyncMock(return_value=False)
        with patch("app.adapters.cosec.httpx.AsyncClient", return_value=cm_leg):
            evts_leg = await adapter.fetch_events()
            assert len(evts_leg) == 1 and evts_leg[0]["method"] == Method.RFID

        cm_none, _ = _mock_async_client(response=MagicMock(status_code=404, text=""))
        with patch("app.adapters.cosec.httpx.AsyncClient", return_value=cm_none):
            assert await adapter.fetch_events() == []

        cm_err, _ = _mock_async_client(side_effect=RuntimeError("net"))
        with patch("app.adapters.cosec.httpx.AsyncClient", return_value=cm_err):
            assert await adapter.fetch_events() == []

    def test_decode_detail3_variants(self):
        adapter = COSECAdapter("http://192.168.1.100")
        assert adapter._decode_detail3(1 << 10) == (Method.FACE, Direction.IN)
        assert adapter._decode_detail3((1 << 5) | 1) == (Method.RFID, Direction.OUT)
        assert adapter._decode_detail3(1 << 6) == (Method.RFID, Direction.IN)
        assert adapter._decode_detail3(0) == (Method.RFID, Direction.IN)


# ---------------------------------------------------------------------------
# Background Identity Resolution, CosecWorker & SyncWorker Tests
# ---------------------------------------------------------------------------

class TestBackgroundWorkers:
    def test_safe_poll_interval(self):
        assert _safe_poll_interval("5.0") == 5.0
        assert _safe_poll_interval("-1") == 2.0
        assert _safe_poll_interval("bad") == 2.0

    def test_resolve_identity_priorities(self):
        db, _ = _make_session()
        try:
            assert resolve_identity(db, "") == (None, None, None)
            uid, _, meth = resolve_identity(db, "3280168263")
            assert uid == "S001" and meth == Method.RFID
            uid2, _, _ = resolve_identity(db, "1001")
            assert uid2 == "S001"
            uid3, _, _ = resolve_identity(db, "S002")
            assert uid3 == "S002"
            uid4, _, _ = resolve_identity(db, "101")
            assert uid4 == "S100"
            assert resolve_identity(db, "NO_MATCH_999") == (None, None, None)
        finally:
            db.close()

    @pytest.mark.asyncio
    async def test_cosec_worker_start_stop_and_exception(self):
        db, SessionCls = _make_session()
        db.close()

        worker = CosecWorker(MagicMock(), AsyncMock(), db_factory=lambda: iter([SessionCls()]))
        with patch.dict("app.background.COSEC_CONFIG", {"worker_enabled": False}):
            await worker.start()
            assert worker.running is False

        async def _cancel_soon():
            worker.running = False

        with patch.dict("app.background.COSEC_CONFIG", {"worker_enabled": True, "poll_interval": 0.01}), \
             patch.object(worker, "_loop_once", side_effect=_cancel_soon):
            await worker.start()
            assert worker._task is not None
            await worker.stop()

        worker.adapter.fetch_events = AsyncMock(side_effect=RuntimeError("boom"))
        await worker._loop_once()  # Handled cleanly without raising

    @pytest.mark.asyncio
    async def test_sync_worker_full_lifecycle(self):
        db, SessionCls = _make_session()
        try:
            mock_gate = Gate(
                gate_id="GATE_MOCK_01",
                name="Mock Gate",
                direction="IN",
                device_ip="127.0.0.1",
                device_port=80,
                device_type="MOCK",
                is_active=True,
            )
            inactive_gate = Gate(
                gate_id="GATE_INACTIVE",
                name="Inactive Gate",
                direction="OUT",
                device_ip="127.0.0.2",
                device_port=80,
                device_type="COSEC",
                is_active=False,
            )
            db.add_all([mock_gate, inactive_gate])

            face_user = User(user_id="U_FACE", name="Face User", ref_user_id=2222, role="Resident")
            db.add(face_user)
            db.flush()
            face_cred = Credential(
                credential_id=str(uuid.uuid4()),
                user_id="U_FACE",
                type="FACE",
                status="PENDING",
            )
            db.add(face_cred)
            db.commit()

            worker = SyncWorker(db_factory=lambda: iter([SessionCls()]))
            assert await worker.sync_credential_to_gate("missing", "GATE_MOCK_01") == (False, "Credential or Gate not found")
            assert await worker.sync_credential_to_gate(face_cred.credential_id, "GATE_INACTIVE") == (False, "Gate GATE_INACTIVE is inactive")
            assert await worker.sync_user_to_all_gates("NO_SUCH_USER") == {"error": "User not found"}

            # Configured credentials succeed cleanly
            with patch.dict("app.background.COSEC_CONFIG", {"username": "cosec_admin", "password": "secret_val"}), \
                 patch("app.background.COSECAdapter.push_user", new_callable=AsyncMock, return_value=True), \
                 patch("app.background.COSECAdapter.push_credential", new_callable=AsyncMock, return_value=True):
                res = await worker.sync_user_to_all_gates("U_FACE")
                assert "GATE_MOCK_01_FACE" in res
                assert res["GATE_MOCK_01_FACE"]["status"] == "SYNCED"

            # Trigger device rejection on FACE credential and test retry_failed_syncs
            with patch.dict("app.background.COSEC_CONFIG", {"username": "cosec_admin", "password": "secret_val"}), \
                 patch("app.background.COSECAdapter.push_user", new_callable=AsyncMock, return_value=True), \
                 patch("app.background.COSECAdapter.push_credential", new_callable=AsyncMock, return_value=False):
                rec = db.query(GateSyncStatus).filter(
                    GateSyncStatus.credential_id == face_cred.credential_id,
                    GateSyncStatus.gate_id == "GATE_GIRLS_IN",
                ).first()
                rec.status = "RETRYING"
                db.commit()
                retry_report = await worker.retry_failed_syncs()
                assert retry_report["retried_count"] >= 1
        finally:
            db.close()

    @pytest.mark.asyncio
    async def test_sync_worker_commit_error_rollback(self):
        mock_db = MagicMock()
        mock_db.__enter__ = MagicMock(return_value=mock_db)
        mock_db.__exit__ = MagicMock(return_value=False)
        cred = SimpleNamespace(user=SimpleNamespace(user_id="S001", ref_user_id=1, name="A"), card_number="1", type="RFID")
        gate = SimpleNamespace(gate_id="G1", is_active=True, device_type="COSEC", device_ip="1.2.3.4", device_port=80)
        sync_rec = SimpleNamespace(retry_count=0, status="PENDING", last_error=None)
        mock_db.query.return_value.filter.return_value.first.side_effect = [cred, gate, sync_rec]
        mock_db.commit.side_effect = SQLAlchemyError("disk full")

        worker = SyncWorker(db_factory=lambda: iter([mock_db]))
        with patch.dict("app.background.COSEC_CONFIG", {"username": "cosec_admin", "password": "secret_val"}), \
             patch("app.background.COSECAdapter.push_user", new_callable=AsyncMock, return_value=False):
            ok, err = await worker.sync_credential_to_gate("c1", "G1")
        assert ok is False
        assert "Device rejected user creation" in err
        mock_db.rollback.assert_called_once()


# ---------------------------------------------------------------------------
# Hardware, Database, Logger & Camera Intelligence Helpers
# ---------------------------------------------------------------------------

class TestSupportingModules:
    def test_hardware_open_close_and_trigger(self):
        with patch("app.hardware.time.sleep") as mock_sleep, \
             patch("app.hardware.log_relay") as mock_log:
            hardware._trigger_logic()
            mock_sleep.assert_called_once()
            hardware.close_gate("t1", "S001")

            mock_gpio = MagicMock()
            with patch.object(hardware, "GPIO_ENABLED", True), \
                 patch.object(hardware, "GPIO", mock_gpio, create=True):
                hardware._trigger_logic()
                mock_gpio.output.assert_called()
                mock_gpio.output.side_effect = RuntimeError("gpio err")
                hardware._trigger_logic()

            with patch("app.hardware.threading.Thread") as mock_thread:
                hardware.open_gate("t1", "S001", "local_door")
                hardware.open_gate("t2", "S001", "cosec_gate_01")
                assert mock_thread.call_count == 2
                mock_log.assert_called()

    def test_hardware_remote_trigger_handles_adapter_error(self):
        with patch("app.hardware.log_relay"), \
             patch("app.adapters.cosec.COSECAdapter.open_door", new_callable=AsyncMock, side_effect=RuntimeError("err")):
            threads = []
            orig_thread = hardware.threading.Thread

            def _capture_thread(*args, **kwargs):
                t = orig_thread(*args, **kwargs)
                threads.append(t)
                return t

            with patch("app.hardware.threading.Thread", side_effect=_capture_thread):
                hardware.open_gate("t3", "S001", "cosec_main")
            for t in threads:
                t.join(timeout=2)

    def test_database_get_db_and_postgres_url(self, monkeypatch):
        gen = database.get_db()
        session = next(gen)
        assert session is not None
        gen.close()

        monkeypatch.setenv("DATABASE_URL", "postgres://user:pass@localhost:5432/hias")
        with patch("sqlalchemy.create_engine") as mock_engine:
            reloaded = importlib.reload(database)
            assert reloaded.DATABASE_URL.startswith("postgresql://")
            mock_engine.assert_called_once()
        monkeypatch.setenv("DATABASE_URL", "sqlite:///./hias.db")
        importlib.reload(database)

    def test_logger_helpers(self):
        with patch("app.logger.requests.post") as mock_post, \
             patch("app.logger.threading.Thread") as mock_thread:
            def _run_inline(target=None, daemon=None):
                target()
                return MagicMock()

            mock_thread.side_effect = _run_inline
            app_logger.log_event({"trace_id": "t1", "decision": "ALLOW", "user_id": "S001"})
            app_logger.log_relay("t1", "S001")
            assert mock_post.call_count == 2

            mock_post.side_effect = RuntimeError("offline")
            app_logger.log_event({"trace_id": "t2", "decision": "DENY", "user_id": "S002"})

    def test_camera_intelligence_edge_cases(self, monkeypatch):
        monkeypatch.setenv("CAMERA_STUDENT_MAP", "CAM01:S001")
        assert camera_intelligence.load_student_user_mapping() == {"CAM01": "S001"}
        with pytest.raises(ValueError, match="empty entry"):
            camera_intelligence.parse_student_user_mapping("CAM01:S001, ,")
        with pytest.raises(ValueError, match="expected 'student_id:user_id'"):
            camera_intelligence.parse_student_user_mapping("BADENTRY")
        with pytest.raises(ValueError, match="cannot be empty"):
            camera_intelligence.parse_student_user_mapping("CAM01:")
        with pytest.raises(ValueError, match="Duplicate source student_id"):
            camera_intelligence.parse_student_user_mapping("CAM01:S001, CAM01:S002")
        with pytest.raises(ValueError, match="Invalid ISO-8601"):
            camera_intelligence.CameraIntelligenceEvent.validate_timestamp_format("   ")
        with pytest.raises(ValueError, match="trace_id must match"):
            camera_intelligence.CameraIntelligenceEvent.validate_trace_id_format("BAD")
        with pytest.raises(ValueError, match="student_id must match"):
            camera_intelligence.CameraIntelligenceEvent.validate_student_id_format("bad")
        with pytest.raises(ValueError, match="UNKNOWN"):
            camera_intelligence.CameraIntelligenceEvent.validate_student_id_format("UNKNOWN")
        assert camera_intelligence.validate_and_map_event(
            camera_intelligence.CameraIntelligenceEvent(
                trace_id="HIAS-20261207-abcdef12-000001",
                timestamp="2026-12-07T10:00:00Z",
                student_id="STU000001",
                event="ENTRY",
                confidence=0.95,
                status="AUTO",
                source_service="confidence_service",
            ),
            mapping={"STU000001": "S001"},
        ) == (True, "S001", None)
