"""
Unit tests for microservice core components (with third-party optional libraries
stubbed when absent from the locked venv):
- storage-service: HashChain, SchemaValidator, StorageWriter, database helpers, startup/shutdown
- intelligence-service: EntryExitEngine, StorageClient, ConfidenceRouter, IntelligenceService, errors
- ingestion-service & recognition-service: IngestionService, RecognitionService, SchemaRegistry, errors
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib
from pathlib import Path
import sys
from unittest.mock import MagicMock, patch

import pytest
import requests

from tests.integration.test_microservices_api import _install_third_party_stubs

REPO_ROOT = Path(__file__).resolve().parents[2]


def _import_service_package(service_dir: str):
    """Imports all submodules of `<service_dir>/app` cleanly and returns a dict."""
    service_path = str(REPO_ROOT / service_dir)
    saved = {k: v for k, v in sys.modules.items() if k == "app" or k.startswith("app.")}
    for k in list(saved):
        del sys.modules[k]

    stubs = _install_third_party_stubs()
    for k, v in stubs.items():
        sys.modules[k] = v

    sys.path.insert(0, service_path)
    try:
        modules = {}
        app_dir = REPO_ROOT / service_dir / "app"
        for py in sorted(app_dir.glob("*.py")):
            if py.name == "__init__.py":
                mod_name = "app"
            else:
                mod_name = f"app.{py.stem}"
            modules[py.stem] = importlib.import_module(mod_name)
        return modules
    finally:
        if service_path in sys.path:
            sys.path.remove(service_path)
        for k in list(sys.modules):
            if k == "app" or k.startswith("app."):
                del sys.modules[k]
        sys.modules.update(saved)


# ---------------------------------------------------------------------------
# 1. Storage Service Core Components
# ---------------------------------------------------------------------------

class TestStorageServiceComponents:
    def test_hash_chain_and_proof_and_demo(self):
        mods = _import_service_package("storage-service")
        hc_mod = mods["hash_chain"]
        hc = hc_mod.HashChain()

        e1 = {"trace_id": "t1", "student_id": "S1"}
        h1 = hc.generate_hash(hc.GENESIS_HASH, e1)
        assert hc.verify_chain_link(hc.GENESIS_HASH, h1, e1) == (True, None)
        assert hc.verify_chain_link(hc.GENESIS_HASH, "0" * 64, e1)[0] is False

        e2 = {"trace_id": "t2", "student_id": "S2"}
        h2 = hc.generate_hash(h1, e2)
        chain = [
            {**e1, "prev_hash": hc.GENESIS_HASH, "hash": h1},
            {**e2, "prev_hash": h1, "hash": h2},
        ]
        assert hc.verify_full_chain([]) == (True, None)
        assert hc.verify_full_chain(chain) == (True, None)
        assert hc.verify_full_chain([{**e1, "prev_hash": "bad", "hash": h1}])[0] is False
        assert hc.verify_full_chain([{**e1, "prev_hash": hc.GENESIS_HASH}])[0] is False
        assert hc.verify_full_chain([{**e1, "prev_hash": hc.GENESIS_HASH, "hash": "bad"}])[0] is False

        proof = hc.get_chain_proof(h1, chain)
        assert proof["verified"] is True and proof["next_hash"] == h2
        assert hc.get_chain_proof("missing", chain)["verified"] is False
        assert hc.get_chain_proof(h1, [{**e1, "prev_hash": "bad", "hash": h1}])["verified"] is False
        hc_mod.demo_hash_chain()

    def test_schema_validator_methods_and_demo(self):
        mods = _import_service_package("storage-service")
        sv_mod = mods["validator"]
        val = sv_mod.SchemaValidator()
        valid_ev = {
            "trace_id": "HIAS-20261207-a1b2c3d4-000001",
            "timestamp": "2026-12-07T08:00:00Z",
            "student_id": "STU001001",
            "event": "ENTRY",
            "confidence": 0.95,
            "status": "AUTO",
            "source_service": "confidence_service",
        }
        assert val.validate_storage_event(valid_ev)[0] is True
        assert val.validate_ingestion_event(valid_ev)[0] is True
        assert val.validate_recognition_event(valid_ev)[0] is True
        assert val.validate_intelligence_event(valid_ev)[0] is True
        assert val.validate_confidence_event(valid_ev)[0] is True
        assert val.validate_human_loop_event(valid_ev)[0] is True
        assert val.validate_trace_id("HIAS-20261207-a1b2c3d4-000001")[0] is True
        assert val.validate_trace_id("BAD")[0] is False
        assert val.validate_required_fields({"a": 1}, ["a", "b"])[0] is False
        assert val.validate_required_fields({"a": 1}, ["a"])[0] is True
        assert val.validate_no_mutation({"event_id": "1"}, {"event_id": "1"})[0] is False
        assert val.validate_no_mutation({"event_id": "1"}, {"event_id": "2"})[0] is True

        # Missing schema branch
        empty_val = sv_mod.SchemaValidator(schema_dir="/nonexistent-dir-xyz")
        assert empty_val.validate_storage_event(valid_ev)[0] is False
        assert empty_val.validate_ingestion_event(valid_ev)[0] is False
        assert empty_val.validate_recognition_event(valid_ev)[0] is False
        assert empty_val.validate_intelligence_event(valid_ev)[0] is False
        assert empty_val.validate_confidence_event(valid_ev)[0] is False
        assert empty_val.validate_human_loop_event(valid_ev)[0] is False

        # Exception handling in validate()
        with patch.object(sv_mod, "validate", side_effect=sv_mod.ValidationError("bad field")):
            assert val.validate_storage_event(valid_ev)[0] is False
            assert val.validate_ingestion_event(valid_ev)[0] is False
            assert val.validate_recognition_event(valid_ev)[0] is False
            assert val.validate_intelligence_event(valid_ev)[0] is False
            assert val.validate_confidence_event(valid_ev)[0] is False
            assert val.validate_human_loop_event(valid_ev)[0] is False
        with patch.object(sv_mod, "validate", side_effect=RuntimeError("err")):
            assert val.validate_storage_event(valid_ev)[0] is False
            assert val.validate_ingestion_event(valid_ev)[0] is False
            assert val.validate_recognition_event(valid_ev)[0] is False
            assert val.validate_intelligence_event(valid_ev)[0] is False
            assert val.validate_confidence_event(valid_ev)[0] is False
            assert val.validate_human_loop_event(valid_ev)[0] is False
        sv_mod.demo_validation()

    def test_storage_writer_and_database_helpers(self):
        mods = _import_service_package("storage-service")
        db_mod = mods["database"]
        wr_mod = mods["writer"]

        assert db_mod.get_events_collection() is db_mod.events_collection
        assert db_mod.get_chain_state_collection() is db_mod.chain_state_collection
        assert db_mod.get_db_session() is db_mod.client
        assert "database" in db_mod.get_engine()
        assert next(db_mod.get_db()) is db_mod.client

        db_mod.client.admin.command.return_value = {"ok": 1}
        db_mod.init_db()
        db_mod.drop_db()

        db_mod.client.admin.command.side_effect = RuntimeError("mongo down")
        with pytest.raises(RuntimeError):
            db_mod.init_db()
        db_mod.client.admin.command.side_effect = None

        writer = wr_mod.StorageWriter()
        now_dt = datetime(2026, 12, 7, 10, 0, 0, tzinfo=timezone.utc)
        assert writer._parse_timestamp(None).tzinfo == timezone.utc
        assert writer._parse_timestamp(now_dt) == now_dt
        assert writer._parse_timestamp("2026-12-07T10:00:00Z") == now_dt
        with pytest.raises(TypeError):
            writer._parse_timestamp(123)
        assert writer._format_timestamp_for_hash(None) is None
        assert writer._format_timestamp_for_hash("2026-12-07T10:00:00Z") == "2026-12-07T10:00:00Z"
        assert writer._format_timestamp_for_hash("bad+00:00") == "badZ"
        assert writer._format_timestamp_for_hash(now_dt.replace(microsecond=120000)).endswith(".120Z")
        assert writer._format_timestamp_for_hash(now_dt.replace(microsecond=123456)).endswith(".123456Z")
        assert writer._format_timestamp_for_hash(42) == "42"

        ev = {
            "trace_id": "HIAS-20261207-a1b2c3d4-000001",
            "timestamp": "2026-12-07T10:00:00Z",
            "student_id": "STU001001",
            "event": "ENTRY",
            "confidence": 0.95,
            "status": "AUTO",
            "source_service": "confidence_service",
            "camera_id": "GATE-MAIN",
            "zone": "GATE_MAIN",
            "anomaly_flags": [],
            "metadata": {},
        }
        wr_mod.events_collection.find_one.return_value = None
        wr_mod.chain_state_collection.find_one.return_value = {"last_hash": "0" * 64}
        sess_cm = MagicMock()
        sess_cm.__enter__ = MagicMock(return_value=sess_cm)
        sess_cm.__exit__ = MagicMock(return_value=False)
        tx_cm = MagicMock()
        tx_cm.__enter__ = MagicMock(return_value=tx_cm)
        tx_cm.__exit__ = MagicMock(return_value=False)
        sess_cm.start_transaction.return_value = tx_cm
        wr_mod.client.start_session.return_value = sess_cm

        res = writer.append_event(ev)
        assert res["success"] is True, res

        # Duplicate & PyMongoError branches — never expose raw exception details
        wr_mod.events_collection.find_one.return_value = {"_id": "1"}
        assert writer.append_event(ev)["success"] is False
        wr_mod.events_collection.find_one.return_value = None
        wr_mod.events_collection.insert_one.side_effect = wr_mod.DuplicateKeyError("dup")
        assert writer.append_event(ev)["success"] is False
        wr_mod.events_collection.insert_one.side_effect = wr_mod.PyMongoError("SECRET_MONGO_HOST:pwd123")
        r_pym = writer.append_event(ev)
        assert r_pym["success"] is False and "SECRET_MONGO_HOST" not in r_pym["error"] and "pwd123" not in r_pym["error"]
        wr_mod.events_collection.insert_one.side_effect = RuntimeError("SECRET_WRITE_TRACE")
        r_other = writer.append_event(ev)
        assert r_other["success"] is False and "SECRET_WRITE_TRACE" not in r_other["error"]
        wr_mod.events_collection.insert_one.side_effect = None

        # Fetch / verify_chain_integrity / get_stats
        wr_mod.events_collection.find.return_value.sort.return_value = []
        assert writer.fetch_by_trace("t1") == []
        assert writer.fetch_by_student("STU001001", date="2026-12-07", status="AUTO") == []
        assert writer.verify_chain_integrity()["valid"] is True

        h = writer.hash_chain.generate_hash("0" * 64, {**ev, "timestamp": "2026-12-07T10:00:00Z"})
        wr_mod.events_collection.find.return_value.sort.return_value = [{
            **ev,
            "timestamp": now_dt,
            "hash": h,
            "prev_hash": "0" * 64,
            "anomaly_flags": ["UNUSUAL_TIME"],
            "metadata": {"audit_only": True},
        }]
        wr_mod.events_collection.count_documents.return_value = 1
        wr_mod.events_collection.distinct.return_value = ["STU001001"]
        wr_mod.events_collection.find_one.return_value = {"timestamp": now_dt}
        stats = writer.get_stats()
        assert stats["total_events"] == 1

        wr_mod.events_collection.count_documents.side_effect = RuntimeError("SECRET_STATS_CRED")
        r_stats_err = writer.get_stats()
        assert r_stats_err["hash_chain_verified"] is False
        assert "SECRET_STATS_CRED" not in r_stats_err["verification_error"]

    def test_storage_settings_repr_redacts_secrets(self):
        mods = _import_service_package("storage-service")
        cfg_mod = mods["config"]

        settings_obj = cfg_mod.Settings()
        settings_obj.DATABASE_URL = "mongodb+srv://dbuser:TopSecretPass99@cluster0.mongodb.net/hias?token=secretTokenXYZ"
        rendered = repr(settings_obj)
        assert "TopSecretPass99" not in rendered
        assert "dbuser" not in rendered
        assert "secretTokenXYZ" not in rendered
        assert "mongodb+srv://***:***@cluster0.mongodb.net/hias" in rendered
        assert cfg_mod._redact_database_url("") == "[UNCONFIGURED]"
        assert cfg_mod._redact_database_url("not-a-url") == "[REDACTED]"


# ---------------------------------------------------------------------------
# 2. Intelligence Service Core Components
# ---------------------------------------------------------------------------

class TestIntelligenceServiceComponents:
    def test_entry_exit_engine_confidence_router_and_storage_client(self):
        mods = _import_service_package("intelligence-service")
        ee = mods["entry_exit_logic"].EntryExitEngine(duplicate_window_seconds=10, missing_exit_hours=12)

        assert ee.get_state("S1") is None
        ee.restore_state("S1", {
            "student_id": "S1",
            "status": "AUTO",
            "event": "ENTRY",
            "trace_id": "t1",
            "timestamp": "2026-12-07T10:00:00Z",
        })
        assert ee.get_state("S1").last_event == "ENTRY"

        # Duplicate within window, back-in-time transition, missing exit, unusual hour
        r_dup = ee.interpret(trace_id="t2", student_id="S1", timestamp="2026-12-07T10:00:05Z", commit=False)
        assert r_dup["is_duplicate"] is True
        r_past = ee.interpret(trace_id="t3", student_id="S1", timestamp="2026-12-07T09:00:00Z", commit=False)
        assert "IMPOSSIBLE_TRANSITION" in r_past["anomaly_flags"]
        r_long = ee.interpret(trace_id="t4", student_id="S1", timestamp="2026-12-08T01:00:00Z", commit=True)
        assert r_long["event"] == "EXIT"
        assert "IMPOSSIBLE_TRANSITION" in r_long["anomaly_flags"]
        assert "UNUSUAL_TIME" in r_long["anomaly_flags"]

        # commit_state branches & clear_state
        assert ee.commit_state("UNKNOWN") is None
        with pytest.raises(ValueError):
            ee.commit_state("S1")
        ee.commit_state("S2", interpretation={"event": "ENTRY", "timestamp": datetime.now(timezone.utc), "trace_id": "t5"})
        ee.clear_state("S2")
        ee.clear_state()

        # ConfidenceRouter
        cr = mods["confidence_router"].ConfidenceRouter()
        assert cr.route(confidence=0.9, requires_review=False, is_duplicate=False, student_id="UNKNOWN")["status"] == "REJECT"
        assert cr.route(confidence=0.9, requires_review=False, is_duplicate=True, student_id="S1")["status"] == "REJECT"
        assert cr.route(confidence=0.95, requires_review=False, is_duplicate=False, student_id="S1")["status"] == "AUTO"
        assert cr.route(confidence=0.75, requires_review=False, is_duplicate=False, student_id="S1")["status"] == "REVIEW"
        assert cr.route(confidence=0.5, requires_review=False, is_duplicate=False, student_id="S1")["status"] == "REJECT"

        # StorageClient
        sc = mods["storage_client"].StorageClient(base_url="http://127.0.0.1:8005/", timeout=2.0)
        assert sc.store_event({"trace_id": "t1", "student_id": "UNKNOWN", "status": "AUTO"})["status"] == "SKIPPED"
        assert sc.store_event({"trace_id": "t1", "student_id": "S1", "status": "REJECT"})["status"] == "SKIPPED"

        ev = {"trace_id": "t1", "student_id": "STU001001", "status": "AUTO"}
        sc.session = MagicMock()
        sc.session.post.return_value = MagicMock(status_code=200, json=lambda: {"status": "ACCEPTED", "event_id": "e1", "hash": "h", "prev_hash": "p"})
        assert sc.store_event(ev)["success"] is True
        sc.session.post.return_value = MagicMock(status_code=200, json=lambda: {"status": "REJECTED", "reason": "dup"})
        assert sc.store_event(ev)["status"] == "REJECTED"
        sc.session.post.return_value = MagicMock(status_code=500, text="SECRET_REMOTE_TRACEBACK")
        r_http = sc.store_event(ev)
        assert r_http["status"] == "HTTP_ERROR" and "SECRET_REMOTE_TRACEBACK" not in r_http["reason"]
        sc.session.post.side_effect = requests.exceptions.Timeout("SECRET_TIMEOUT_DETAIL")
        r_to = sc.store_event(ev)
        assert r_to["status"] == "TIMEOUT" and "SECRET_TIMEOUT_DETAIL" not in r_to["reason"]
        sc.session.post.side_effect = requests.exceptions.ConnectionError("SECRET_INTERNAL_NET")
        r_conn = sc.store_event(ev)
        assert r_conn["status"] == "UNREACHABLE" and "SECRET_INTERNAL_NET" not in r_conn["reason"]
        sc.session.post.side_effect = None

        assert sc.fetch_by_student("UNKNOWN")["ok"] is False
        sc.session.get.return_value = MagicMock(status_code=200, json=lambda: {"events": []})
        assert sc.fetch_by_student("STU001001")["ok"] is True
        sc.session.get.return_value = MagicMock(status_code=200, json=lambda: {"bad": 1})
        assert sc.fetch_by_student("STU001001")["ok"] is False
        sc.session.get.return_value = MagicMock(status_code=503, text="SECRET_BODY_DUMP")
        r_fhttp = sc.fetch_by_student("STU001001")
        assert r_fhttp["ok"] is False and "SECRET_BODY_DUMP" not in r_fhttp["error"]
        sc.session.get.side_effect = requests.exceptions.Timeout("SECRET_READ_TO")
        r_fto = sc.fetch_by_student("STU001001")
        assert r_fto["status"] == "TIMEOUT" and "SECRET_READ_TO" not in r_fto["error"]
        sc.session.get.side_effect = requests.exceptions.ConnectionError("SECRET_NET_URL")
        r_fconn = sc.fetch_by_student("STU001001")
        assert r_fconn["status"] == "UNREACHABLE" and "SECRET_NET_URL" not in r_fconn["error"]

        # Output contract & errors
        oc = mods["output_contract"]
        assert oc.validate_final_event({
            "trace_id": "HIAS-20261207-a1b2c3d4-000001",
            "student_id": "STU001001",
            "event": "ENTRY",
            "confidence": 0.9,
            "status": "AUTO",
            "timestamp": "2026-12-07T10:00:00Z",
        }) == (True, None)
        assert oc.validate_final_event({"trace_id": "bad"})[0] is False
        err = mods["errors"].build_error(error_code="E1", severity="MEDIUM", error_type="OTHER", error_message="msg")
        assert err["error_code"] == "E1"

        # IntelligenceService direct edge branches
        svc = mods["service"].IntelligenceService()
        assert svc.process("not-a-dict")["ok"] is False
        assert svc.process({
            "trace_id": "HIAS-20261207-a1b2c3d4-000001",
            "timestamp": "2026-12-07T10:00:00Z",
            "student_id": "STU001001",
            "confidence": 0.95,
            "face_detected": True,
        }, context={"camera_id": "G1", "zone": "GATE_MAIN"})["ok"] is True

        # Storage failure in process()
        bad_sc = MagicMock()
        bad_sc.fetch_by_student.return_value = {"ok": False, "status": "TIMEOUT", "http_status": 504, "error": "t"}
        svc_fail = mods["service"].IntelligenceService(storage_client=bad_sc)
        r_fail = svc_fail.process({
            "trace_id": "HIAS-20261207-a1b2c3d4-000001",
            "timestamp": "2026-12-07T10:00:00Z",
            "student_id": "STU001001",
            "confidence": 0.95,
            "face_detected": True,
        })
        assert r_fail["ok"] is False and r_fail["error"]["error_type"] == "TIMEOUT"

    def test_ingestion_and_recognition_direct_service_branches(self):
        ing_mods = _import_service_package("ingestion-service")
        ing_svc = ing_mods["service"].IngestionService()
        assert ing_svc.process("bad")["ok"] is False
        assert ing_svc.process({"timestamp": "2026-12-07T10:00:00Z"})["ok"] is False
        assert ing_svc.process({"timestamp": None, "camera_id": "G1", "image_data": {}})[
            "ok"
        ] is False
        assert ing_svc.process({"timestamp": "t", "camera_id": "G1", "image_data": "bad"})["ok"] is False
        assert ing_svc.process({"timestamp": "t", "camera_id": "G1", "image_data": {"format": "jpeg"}})["ok"] is False
        assert ing_mods["errors"].build_error(error_code="E1", severity="MEDIUM", error_type="OTHER", error_message="m")["error_code"] == "E1"

        rec_mods = _import_service_package("recognition-service")
        rec_svc = rec_mods["service"].RecognitionService()
        assert rec_svc.process("bad")["ok"] is False
        rec_svc.detector.detect = MagicMock(return_value={"signature": "abc", "face_detected": False, "face_bbox": None})
        r_no_face = rec_svc.process({
            "trace_id": "HIAS-20261207-a1b2c3d4-000001",
            "timestamp": "2026-12-07T10:00:00Z",
            "camera_id": "GATE-MAIN",
            "image_data": {"format": "jpeg", "size": 1000},
        })
        assert r_no_face["ok"] is True and r_no_face["event"]["student_id"] is None
        assert rec_mods["errors"].build_error(error_code="E1", severity="MEDIUM", error_type="OTHER", error_message="m")["error_code"] == "E1"
