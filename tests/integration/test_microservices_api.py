"""
Integration tests for the four HIAS microservices:
- ingestion-service/app/main.py & app/service.py
- intelligence-service/app/main.py
- recognition-service/app/main.py
- storage-service/app/main.py

Loads each microservice's `app` package in isolation and stubs third-party
microservice-only packages (jsonschema / pymongo) when absent from the locked venv.
"""
from __future__ import annotations

from datetime import datetime, timezone
import importlib
from pathlib import Path
import sys
from types import ModuleType
from unittest.mock import MagicMock

from fastapi.testclient import TestClient
import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]


def _install_third_party_stubs():
    """Creates lightweight stubs in sys.modules for optional container-only libs."""
    added = {}
    if "jsonschema" not in sys.modules:
        mod = ModuleType("jsonschema")

        class _ValidationError(Exception):
            def __init__(self, message="validation error", path=()):
                super().__init__(message)
                self.message = message
                self.path = path

        class _Draft7Validator:
            def __init__(self, schema=None, format_checker=None):
                self.schema = schema

            def iter_errors(self, payload):
                return []

        class _FormatChecker:
            pass

        mod.Draft7Validator = _Draft7Validator
        mod.FormatChecker = _FormatChecker
        mod.ValidationError = _ValidationError
        mod.validate = lambda instance=None, schema=None: None
        added["jsonschema"] = mod

    if "pymongo" not in sys.modules:
        pymongo_mod = ModuleType("pymongo")
        errors_mod = ModuleType("pymongo.errors")
        coll_mod = ModuleType("pymongo.collection")

        class _PyMongoError(Exception):
            pass

        class _DuplicateKeyError(_PyMongoError):
            pass

        class _ReturnDocument:
            AFTER = "after"

        class _Collection:
            pass

        class _MongoClient:
            def __init__(self, *args, **kwargs):
                self._dbs = {}
                self.admin = MagicMock()
                self.start_session = MagicMock()

            def __getitem__(self, name):
                if name not in self._dbs:
                    db_mock = MagicMock()
                    colls = {}
                    db_mock.__getitem__.side_effect = lambda coll_name: colls.setdefault(coll_name, MagicMock())
                    self._dbs[name] = db_mock
                return self._dbs[name]

        pymongo_mod.ASCENDING = 1
        pymongo_mod.DESCENDING = -1
        pymongo_mod.MongoClient = _MongoClient
        pymongo_mod.ReturnDocument = _ReturnDocument
        pymongo_mod.errors = errors_mod
        pymongo_mod.collection = coll_mod
        errors_mod.PyMongoError = _PyMongoError
        errors_mod.DuplicateKeyError = _DuplicateKeyError
        coll_mod.Collection = _Collection
        added["pymongo"] = pymongo_mod
        added["pymongo.errors"] = errors_mod
        added["pymongo.collection"] = coll_mod

    return added


def _load_service_module(service_dir: str):
    """Imports `<service_dir>/app/main.py` in isolation and restores `app` in sys.modules."""
    service_path = str(REPO_ROOT / service_dir)
    saved_app_modules = {
        k: v for k, v in sys.modules.items() if k == "app" or k.startswith("app.")
    }
    for k in list(saved_app_modules):
        del sys.modules[k]

    stubs = _install_third_party_stubs()
    for name, mod in stubs.items():
        sys.modules[name] = mod

    sys.path.insert(0, service_path)
    try:
        main_mod = importlib.import_module("app.main")
        service_mod = sys.modules.get("app.service")
        return main_mod, service_mod
    finally:
        if service_path in sys.path:
            sys.path.remove(service_path)
        for k in list(sys.modules):
            if k == "app" or k.startswith("app."):
                del sys.modules[k]
        sys.modules.update(saved_app_modules)


# ---------------------------------------------------------------------------
# 1. Ingestion Service
# ---------------------------------------------------------------------------

class TestIngestionServiceAPI:
    def test_ingest_valid_extra_rejected_and_malformed_422(self):
        main_mod, _ = _load_service_module("ingestion-service")
        client = TestClient(main_mod.app, raise_server_exceptions=False)

        assert client.get("/health").json()["status"] == "healthy"
        assert client.post("/simulate?count=2").status_code == 200
        assert client.post("/simulate?count=0").status_code == 422
        assert client.post("/simulate?count=201").status_code == 422

        valid = {
            "trace_id": "HIAS-20261207-a1b2c3d4-000001",
            "timestamp": "2026-12-07T09:00:00Z",
            "camera_id": "GATE-MAIN",
            "zone": "GATE_MAIN",
            "image_data": {"format": "jpeg", "size": 1024},
            "sequence_num": 1,
        }
        r_ok = client.post("/ingest", json=valid)
        assert r_ok.status_code == 200
        assert r_ok.json()["trace_id"] == valid["trace_id"]

        # Without trace_id: service generates deterministic trace_id
        no_trace = {k: v for k, v in valid.items() if k != "trace_id"}
        assert client.post("/ingest", json=no_trace).status_code == 200

        # Strict extra="forbid" at top-level and nested image_data
        assert client.post("/ingest", json={**valid, "extra": 1}).status_code == 422
        assert client.post("/ingest", json={**valid, "image_data": {"format": "jpeg", "size": 10, "extra": 1}}).status_code == 422

        # Malformed fields -> 422
        assert client.post("/ingest", json={**valid, "trace_id": "bad"}).status_code == 422
        assert client.post("/ingest", json={**valid, "trace_id": "   "}).status_code == 422
        assert client.post("/ingest", json={**valid, "timestamp": "bad-ts"}).status_code == 422
        assert client.post("/ingest", json={**valid, "camera_id": "   "}).status_code == 422
        assert client.post("/ingest", json={**valid, "image_data": {"format": "jpeg", "size": -1}}).status_code == 422

        # Direct service.process() also rejects unexpected keys instead of stripping them
        direct = main_mod.ingestion_service.process({**valid, "unexpected": "x"})
        assert direct["ok"] is False
        assert direct["error"]["error_code"] == "ERR_INVALID_PAYLOAD"

        # Unhandled exception sanitized
        orig = main_mod.ingestion_service.process
        main_mod.ingestion_service.process = MagicMock(side_effect=RuntimeError("SECRET_STACK"))
        try:
            r_500 = client.post("/ingest", json=valid)
            assert r_500.status_code == 500
            assert "SECRET_STACK" not in str(r_500.json())
        finally:
            main_mod.ingestion_service.process = orig


# ---------------------------------------------------------------------------
# 2. Intelligence Service
# ---------------------------------------------------------------------------

class TestIntelligenceServiceAPI:
    def test_process_strict_schemas_and_error_handling(self):
        main_mod, _ = _load_service_module("intelligence-service")
        client = TestClient(main_mod.app, raise_server_exceptions=False)

        assert client.get("/health").json()["status"] == "healthy"

        valid_req = {
            "recognition_event": {
                "trace_id": "HIAS-20261207-a1b2c3d4-000001",
                "timestamp": "2026-12-07T09:00:00Z",
                "student_id": "STU001001",
                "confidence": 0.95,
                "face_detected": True,
                "face_bbox": {"x": 1, "y": 2, "width": 50, "height": 50},
                "similar_candidates": [{"student_id": "STU001002", "confidence": 0.6}],
            },
            "context": {"camera_id": "GATE-MAIN", "zone": "GATE_MAIN"},
        }

        main_mod.storage_client.fetch_by_student = MagicMock(return_value={"ok": True, "status": "OK", "events": []})
        main_mod.storage_client.store_event = MagicMock(return_value={"success": True, "status": "ACCEPTED", "event_id": "e1"})
        r_ok = client.post("/process", json=valid_req)
        assert r_ok.status_code == 200

        # Null student_id preserved cleanly
        null_student = {**valid_req, "recognition_event": {**valid_req["recognition_event"], "student_id": None, "confidence": 0.0, "face_detected": False}}
        main_mod.storage_client.store_event = MagicMock(return_value={"success": False, "status": "SKIPPED"})
        assert client.post("/process", json=null_student).status_code == 200

        # StorageClient / IntelligenceService 502/503 error response branches without exception leakage
        main_mod.storage_client.store_event = MagicMock(return_value={"success": False, "status": "REJECTED", "reason": "dup"})
        assert client.post("/process", json=valid_req).status_code == 502
        main_mod.storage_client.store_event = MagicMock(return_value={"success": False, "status": "UNREACHABLE", "reason": "Storage service unreachable"})
        r_unreach = client.post("/process", json=valid_req)
        assert r_unreach.status_code == 503
        assert r_unreach.json()["storage_result"]["reason"] == "Storage service unreachable"

        # Strict extra="forbid" at top-level and all nested objects
        assert client.post("/process", json={**valid_req, "extra": 1}).status_code == 422
        assert client.post("/process", json={**valid_req, "recognition_event": {**valid_req["recognition_event"], "extra": 1}}).status_code == 422
        assert client.post("/process", json={**valid_req, "recognition_event": {**valid_req["recognition_event"], "face_bbox": {"x": 1, "y": 2, "width": 5, "height": 5, "extra": 1}}}).status_code == 422
        assert client.post("/process", json={**valid_req, "context": {"camera_id": "G1", "extra": 1}}).status_code == 422
        assert client.post("/process", json={**valid_req, "recognition_event": {**valid_req["recognition_event"], "trace_id": "bad"}}).status_code == 422
        assert client.post("/process", json={**valid_req, "recognition_event": {**valid_req["recognition_event"], "student_id": "bad"}}).status_code == 422
        assert client.post("/process", json={**valid_req, "recognition_event": {**valid_req["recognition_event"], "confidence": 1.5}}).status_code == 422

        # StorageClient / IntelligenceService 502/503 error response branches without exception leakage
        main_mod.storage_client.store_event = MagicMock(return_value={"success": False, "status": "REJECTED", "reason": "dup"})
        assert client.post("/process", json=valid_req).status_code == 502
        main_mod.storage_client.store_event = MagicMock(return_value={"success": False, "status": "UNREACHABLE", "reason": "Storage service unreachable"})
        r_unreach = client.post("/process", json=valid_req)
        assert r_unreach.status_code == 503
        assert r_unreach.json()["storage_result"]["reason"] == "Storage service unreachable"

        # Unhandled exception sanitized
        orig = main_mod.intelligence_service.process
        main_mod.intelligence_service.process = MagicMock(side_effect=RuntimeError("SECRET_INT"))
        try:
            r_500 = client.post("/process", json=valid_req)
            assert r_500.status_code == 500
            assert "SECRET_INT" not in str(r_500.json())
        finally:
            main_mod.intelligence_service.process = orig


# ---------------------------------------------------------------------------
# 3. Recognition Service
# ---------------------------------------------------------------------------

class TestRecognitionServiceAPI:
    def test_recognize_strict_schemas_and_error_handling(self):
        main_mod, _ = _load_service_module("recognition-service")
        client = TestClient(main_mod.app, raise_server_exceptions=False)

        assert client.get("/health").json()["status"] == "healthy"

        valid = {
            "trace_id": "HIAS-20261207-a1b2c3d4-000001",
            "timestamp": "2026-12-07T09:00:00Z",
            "camera_id": "GATE-MAIN",
            "zone": "GATE_MAIN",
            "image_data": {"format": "jpeg", "size": 12000},
            "sequence_num": 1,
        }
        r_ok = client.post("/recognize", json=valid)
        assert r_ok.status_code == 200
        assert r_ok.json()["trace_id"] == valid["trace_id"]

        # Extra fields and malformed inputs rejected with 422
        assert client.post("/recognize", json={**valid, "extra": 1}).status_code == 422
        assert client.post("/recognize", json={**valid, "image_data": {"format": "jpeg", "size": 10, "extra": 1}}).status_code == 422
        assert client.post("/recognize", json={**valid, "trace_id": "bad"}).status_code == 422
        assert client.post("/recognize", json={**valid, "timestamp": "bad"}).status_code == 422
        assert client.post("/recognize", json={**valid, "camera_id": "   "}).status_code == 422

        orig = main_mod.recognition_service.process
        main_mod.recognition_service.process = MagicMock(side_effect=RuntimeError("SECRET_REC"))
        try:
            r_500 = client.post("/recognize", json=valid)
            assert r_500.status_code == 500
            assert "SECRET_REC" not in str(r_500.json())
        finally:
            main_mod.recognition_service.process = orig


# ---------------------------------------------------------------------------
# 4. Storage Service
# ---------------------------------------------------------------------------

class TestStorageServiceAPI:
    def test_store_and_fetch_strict_validation_and_503_preservation(self):
        main_mod, _ = _load_service_module("storage-service")
        client = TestClient(main_mod.app, raise_server_exceptions=False)

        assert client.get("/").status_code == 200
        assert client.get("/health").json()["status"] == "healthy"

        valid_event = {
            "trace_id": "HIAS-20261207-a1b2c3d4-000001",
            "timestamp": "2026-12-07T09:00:00Z",
            "student_id": "STU001001",
            "event": "ENTRY",
            "confidence": 0.95,
            "status": "AUTO",
            "source_service": "confidence_service",
            "camera_id": "GATE-MAIN",
            "zone": "GATE_MAIN",
            "metadata": {
                "correction_applied": False,
                "original_student_id": "STU001001",
                "operator_id": None,
                "correction_notes": "",
            },
        }

        # 503 preserved when writer is None (never converted to 500 or 200)
        main_mod.writer = None
        assert client.post("/store-event", json=valid_event).status_code == 503
        assert client.get("/fetch-by-trace?trace_id=HIAS-20261207-a1b2c3d4-000001").status_code == 503
        assert client.get("/fetch-by-student?student_id=STU001001").status_code == 503
        assert client.get("/stats").status_code == 503

        # Malformed inputs (extra fields, nested extra, bad trace_id type/pattern, blank query) -> 422
        mock_writer = MagicMock()
        main_mod.writer = mock_writer
        assert client.post("/store-event", json={**valid_event, "extra": 1}).status_code == 422
        assert client.post("/store-event", json={**valid_event, "metadata": {"audit_only": True, "extra": 1}}).status_code == 422
        assert client.post("/store-event", json={**valid_event, "trace_id": 123}).status_code == 422
        assert client.post("/store-event", json={**valid_event, "trace_id": None}).status_code == 422
        assert client.post("/store-event", json={**valid_event, "trace_id": "bad-trace"}).status_code == 422
        assert client.post("/store-event", json={**valid_event, "student_id": "bad"}).status_code == 422
        assert client.post("/store-event", json={**valid_event, "confidence": 2.0}).status_code == 422
        assert client.get("/fetch-by-trace?trace_id=%20%20%20").status_code == 422
        assert client.get("/fetch-by-student?student_id=%20%20%20").status_code == 422

        # _safe_trace_id prevents secondary Pydantic ValidationError on non-string values
        assert main_mod._safe_trace_id(123) == "UNKNOWN"
        assert main_mod._safe_trace_id(None) == "UNKNOWN"
        assert main_mod._safe_trace_id("  HIAS-1  ") == "HIAS-1"

        # Valid store + camera_intelligence metadata accepted
        mock_writer.append_event.return_value = {
            "success": True,
            "trace_id": valid_event["trace_id"],
            "event_id": "evt-1",
            "hash": "a" * 64,
            "prev_hash": "0" * 64,
        }
        r_ok = client.post("/store-event", json=valid_event)
        assert r_ok.status_code == 200 and r_ok.json()["status"] == "ACCEPTED"

        cam_event = {**valid_event, "metadata": {"mapped_hias_user_id": "S001", "audit_only": True}}
        assert client.post("/store-event", json=cam_event).status_code == 200

        # Validator failure and writer exception handled safely without secondary errors or detail leak
        main_mod.validator.validate_storage_event = MagicMock(return_value=(False, "bad schema"))
        r_val_fail = client.post("/store-event", json=valid_event)
        assert r_val_fail.status_code == 200 and r_val_fail.json()["status"] == "REJECTED"

        main_mod.validator.validate_storage_event = MagicMock(return_value=(True, None))
        mock_writer.append_event.side_effect = RuntimeError("SECRET_MONGO_URI")
        r_exc = client.post("/store-event", json=valid_event)
        assert r_exc.status_code == 200
        assert r_exc.json()["status"] == "REJECTED"
        assert "SECRET_MONGO_URI" not in r_exc.json()["reason"]

        # Fetch routes + sanitized 500 on driver exception
        mock_writer.fetch_by_trace.return_value = [{
            "trace_id": valid_event["trace_id"],
            "_id": "evt-1",
            "student_id": "STU001001",
            "event": "ENTRY",
            "confidence": 0.95,
            "status": "AUTO",
            "timestamp": datetime.now(timezone.utc),
            "hash": "a" * 64,
            "prev_hash": None,
        }]
        assert client.get(f"/fetch-by-trace?trace_id={valid_event['trace_id']}").json()["total_count"] == 1
        mock_writer.fetch_by_student.return_value = []
        assert client.get("/fetch-by-student?student_id=STU001001").json()["total_count"] == 0
        mock_writer.get_stats.return_value = {"total": 1}
        assert client.get("/stats").json()["total"] == 1

        mock_writer.fetch_by_trace.side_effect = RuntimeError("SECRET_DB_PWD")
        r_trace_500 = client.get(f"/fetch-by-trace?trace_id={valid_event['trace_id']}")
        assert r_trace_500.status_code == 500
        assert "SECRET_DB_PWD" not in str(r_trace_500.json())
