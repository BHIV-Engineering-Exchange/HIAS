# CODE_INDEX.md — Architectural Catalogue & Deliverable Index

**Task Title:** HIAS Hostel Software Audit — Schema Hardening (`T-GOV-F01`) & Logic Remediation (`T-GOV-F02`)
**Assignee Candidate:** Shivam Pal
**Product Governance:** BHIV
**Authority:** PARIKSHAK Production Runtime Engine & NIYANTRAN Task Orchestration
**Updated At:** 2026-12-07

---

## 1. Architectural Component Index

| Component | File Path | Role & Boundaries | Remediations & Verified Coverage |
|---|---|---|---|
| **Rule Engine** | `evaluation_engine/rule_engine.py` | Access evaluation, `HH:MM` curfew checking, emergency bypass, canonical SHA-256 hashing | `F01`: `RuleEvaluationResult` `ConfigDict(extra="forbid")`; `F02`: strict `00–23`/`00–59` time parsing, fail-closed `{}` settings, malformed record/ID safety, canonical hashing (`98%` line/branch) |
| **Review Orchestrator** | `task_selector/review_orchestrator.py` | Thread-safe manual review queue & transitions | `F01`: `extra="forbid"` on all 3 models; `F02`: duplicate `trace_id` & re-resolve `ValueError`, non-blank checks, explicit action validation, `RLock`, deep copies (`97%` line / `98%` branch) |
| **Local LLM Client** | `integrations/local_llm_client.py` | Local LLM HTTP integration & offline fallback | `F01`: `extra="forbid"` on request/response; `F02`: URL/port/timeout checks, HTTP/JSON/payload validation, safe warning logging, fallback metadata (`95%` line / `93%` branch) |
| **Security Middleware** | `security/middleware.py` | Error boundary, exception handlers, trace & security headers | `F02`: `_resolve_trace_id` (`request.state.trace_id`), consistent `X-Trace-ID`/`nosniff`/`DENY` on all paths & standalone handlers, `jsonable_encoder` 422s, sanitized 500 + `logger.exception` (`100%` line/branch) |
| **Production API** | `api/production.py` | Production FastAPI app *(AuthN/AuthZ out of scope)* | `F01` + `F02`: strict/non-blank schemas, `HH:MM` settings, `/events` `1..1000` limit, `409` review conflict, safe `/users`, `run_in_threadpool` LLM, token direction, TTL duplicate cache, bounded 1000-event `deque`, `RLock`, CORS outermost, `S100` + `operator_id` override (`99%` line / `97%` branch) |
| **Backend Schemas** | `backend/app/schemas.py` | Canonical backend controller schemas | `F01` + Step 15: all 9 models enforce `extra="forbid"`, strip/whitespace validators, `HH:MM` checks, `device_port` `1..65535` (`151` stmts, `2` miss, `12` branches, `2` partial -> `99%` line / `98%` combined) |
| **Backend Controller & Workers** | `backend/app/main.py`, `engine.py`, `database.py`, `background.py`, `camera_intelligence.py`, `adapters/cosec.py`, `hardware.py`, `logger.py` | SQLite/COSEC controller & workers | Steps 15 & 19: `install_security_middlewares` + CORS outermost, fail-closed `HH:MM` engine, bounded queries, `409` rollback, safe timestamp parsing, removed hardcoded `"password123"` fallback with fail-closed auth (`cosec.py` `100%`/`99%`, `background.py` `98%`/`95%`, `main.py` `95%`/`93%`, `engine.py` `100%`, `database.py` `100%`/`96%`) |
| **Microservices** | `ingestion-service/app/`, `intelligence-service/app/`, `recognition-service/app/`, `storage-service/app/` | Camera ingestion, recognition, intelligence & Mongo storage APIs | Steps 15 & 19: strict nested `extra="forbid"` schemas across all 4 services, `storage-service` `_safe_trace_id` + `503` preservation, `Settings.__repr__` DB URL redaction (`config.py` `78%`/`72%`), and sanitized `StorageClient` (`88%`/`87%`) & `StorageWriter` (`95%`/`89%`) exceptions |
| **Dependencies** | All 8 `requirements.txt` files | Root, backend, and service dependency pins | `61` total packages across all 8 `requirements.txt` files strictly pinned with `==` (`0` unpinned/`>=` entries; Step 13 updated `backend/logs/requirements.txt` to `uvicorn[standard]==0.34.0`; `pytest==8.3.4` + `pytest-asyncio==0.24.0` locked per Step 15 due to `<9` conflict with `pytest==9.0.3`) |

---

## 2. Test Suite Inventory (Current Repository State)

Verified via `.venv\Scripts\python.exe -m pytest --collect-only -q` and `.venv\Scripts\python.exe -m pytest -v`:

| Test File | Type | Cases | Purpose / Coverage Area |
|---|:---:|:---:|---|
| `tests/unit/test_rule_engine.py` | Unit | 67 | Strict `HH:MM` & midnight windows, `{}`/partial/invalid settings, malformed user records/IDs, 50-run determinism, `compute_state_hash`, `RuleEvaluationResult` schema |
| `tests/unit/test_review_orchestrator.py` | Unit | 32 | Enqueue/resolve lifecycle, duplicate/re-resolve rejection, blank checks, unsupported action bypass, copy isolation, concurrent queue ops, strict schemas |
| `tests/unit/test_security_middleware.py` | Unit | 20 | Security headers (`200`, `401`, `404`, `422`, `429`, `500`), trace ID validation/propagation/consistency, standalone handlers, `ValueError` 422 serialization, sanitized crash logging |
| `tests/unit/test_local_llm_client.py` | Unit | 70 | HTTP 200 payload/response, 404/500/503/timeout/connection fallback, malformed JSON/response, URL/port/timeout validation, safe logging without prompt/secret leaks |
| `tests/unit/test_backend_engine.py` | Unit | 26 | Backend `evaluate()`, `is_within_time_window()`, fail-closed invalid `HH:MM`/identifier checks, 50-run determinism |
| `tests/unit/test_backend_schemas.py` | Unit | 49 | All 9 backend Pydantic models (`extra="forbid"`, whitespace, port bounds, `HH:MM`, defaults) |
| `tests/unit/test_backend_cosec.py` | Unit | 12 | XML/CSV event parser, method mappings, edge cases |
| `tests/unit/test_backend_components.py` | Unit | 18 | Mocked `COSECAdapter` HTTP/XML, fail-closed missing-cred guard, zero secret logging, `CosecWorker`, `SyncWorker`, `resolve_identity`, `hardware`, `database`, `logger`, `camera_intelligence` |
| `tests/unit/test_microservices_components.py` | Unit | 6 | `HashChain`, `SchemaValidator`, sanitized `StorageWriter`, `Settings.__repr__` redaction, sanitized `StorageClient`, `EntryExitEngine`, `ConfidenceRouter`, `IngestionService`, `RecognitionService` |
| `tests/integration/test_production_api.py` | Integration | 83 | Isolated per-test `create_production_app()`, schema/whitespace/`HH:MM` checks, `/events` bounds & eviction, `409` review conflict, direction inference, TTL cache, threadpool LLM, CORS/security headers, `S100` + `operator_id`, concurrency |
| `tests/integration/test_backend_api.py` | Integration | 23 | Backend controller API routes, in-memory SQLite, 422 boundaries |
| `tests/integration/test_backend_controller_hardening.py` | Integration | 9 | Backend controller error boundary, security headers, `HH:MM` fail-closed settings, pagination bounds, duplicates/`IntegrityError` `409`, malformed review timestamps, SSE, camera intelligence |
| `tests/integration/test_backend_worker.py` | Integration | 2 | Asynchronous background polling worker loop |
| `tests/integration/test_convergence_mission.py` | Integration | 11 | 2500-user scale lookup, one-click enrollment, multi-gate sync retry, access verification, CORS/metrics |
| `tests/integration/test_microservices_api.py` | Integration | 4 | Strict `extra="forbid"` schemas, nested validation, malformed inputs (`422`), sanitized `500`s/`503`/`502`, and `503` preservation across all 4 microservices |
| **TOTAL** | — | **432** | **432 passed (`300` unit + `132` integration), 0 failed, 0 skipped, 0 errors** |

---

## 3. Deliverables Status

- [x] `T-GOV-F01` Strict Schema Implementation: `extra="forbid"` and nested validation enforced across target modules, `backend/app/schemas.py`, `backend/app/camera_intelligence.py`, and all 4 microservices
- [x] `T-GOV-F02` & Step 19 Repository-Wide Reliability, Error-Boundary & Security Remediation: Completed across root modules, `backend/app/`, and all 4 microservices (`cosec.py`/`background.py` fallback removal, `config.py` repr redaction, `storage_client.py`/`writer.py` exception sanitization)
- [x] Automated Test Suite: **432 passed** (`300` unit + `132` integration), `0` failed, `0` skipped, `0` errors (`pytest==8.3.4`)
- [x] Deterministic SHA-256 Verification (Step 18 Baseline): 50 consecutive independent runs produce 1 identical hash (`3e84916a29863cc5ba69770a44462b584d5f7894c7335c2e4f40d225c56bfe29`; `rule_engine.py` unchanged in Step 19)
- [x] Full Active-Repository Coverage (`>90%`): **95% line / 92% combined line+branch** across `3488` statements (`185` missed, `874` branches, `133` partial); **98% line / 97% combined line+branch** across the 6 original target modules (`713` statements, `15` missed, `150` branches, `11` partial)
- [x] Repository-Wide `==` Pinning & `uvicorn[standard]==0.34.0`: `61/61` exact `==` pins across all 8 `requirements.txt` files (`backend/logs/requirements.txt` updated to `uvicorn[standard]==0.34.0` in Step 13)
- [ ] Mandatory `pytest==9.0.3` Version Match: Blocked by mandatory `pytest-asyncio==0.24.0` (`pytest<9,>=8.2` -> `ResolutionImpossible`); `.venv`, `requirements.txt`, and `backend/requirements.txt` retain `pytest==8.3.4` + `pytest-asyncio==0.24.0`, written waiver pending
- [ ] Authentication / Authorization (`Policy B`): Excluded across `api/production.py`, `backend/app/main.py`, and microservices as a separate future security task
- [ ] Parikshak DB Confirmation (Ishan Shirode) & Governance Sign-Off: Pending; no external confirmation or approval claimed
- [x] `FINAL_RELEASE_AUDIT.md`, `REVIEW_PACKET.md`, `CODE_PACKET.md`, `CODE_INDEX.md`: Synchronized (`Assignee Candidate: Shivam Pal`) with verified Step 19 results
