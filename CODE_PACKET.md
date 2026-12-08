# CODE_PACKET.md — HIAS Software Audit Remediation & Hardening (`T-GOV-F01` & `T-GOV-F02`)

**Task Title:** HIAS Hostel Software Audit — Schema Hardening (`T-GOV-F01`) & Logic Remediation (`T-GOV-F02`)
**Assignee Candidate:** Shivam Pal
**Product Governance:** BHIV
**Authority:** PARIKSHAK Production Runtime Engine & NIYANTRAN Task Orchestration
**Updated At:** 2026-12-07

---

## 1. Repository Structure (Active Modules & Tests)

```text
HIAS/
├── api/
│   ├── __init__.py                               # Production API package init
│   └── production.py                             # ✅ MODIFIED (F01 + F02 Step 10) — Strict schemas, HH:MM settings, direction tokens, RLock, threadpool LLM, bounded retention, CORS order, S100 + operator_id audit
├── evaluation_engine/
│   ├── __init__.py                               # Evaluation engine package init
│   └── rule_engine.py                            # ✅ MODIFIED (F01 + F02 Step 2) — ConfigDict(extra="forbid"), strict HH:MM parsing, fail-closed settings, user validation, canonical SHA-256 hashing
├── task_selector/
│   ├── __init__.py                               # Task selector package init
│   └── review_orchestrator.py                   # ✅ MODIFIED (F01 + F02 Step 4) — ConfigDict(extra="forbid"), non-blank checks, duplicate/re-resolve rejection, RLock, deep copies
├── security/
│   ├── __init__.py                               # Security package init
│   └── middleware.py                             # ✅ MODIFIED (F02 Step 8) — _resolve_trace_id, consistent nosniff/DENY/X-Trace-ID headers, jsonable_encoder 422, preserved exc.headers, safe 500 logging
├── integrations/
│   ├── __init__.py                               # Integrations package init
│   └── local_llm_client.py                       # ✅ MODIFIED (F01 + F02 Step 6) — ConfigDict(extra="forbid"), URL/port/timeout validation, HTTP/JSON checks, accurate fallback metadata, safe warning logging
├── backend/
│   ├── app/
│   │   ├── adapters/cosec.py                     # ✅ MODIFIED (Steps 15 & 19) — Positive finite timeout check, removed hardcoded password123 fallback, fail-closed auth check, sanitized logging & __repr__
│   │   ├── background.py                         # ✅ MODIFIED (Steps 15 & 19) — Safe poll_interval, db_factory, SQLAlchemyError rollback, removed hardcoded password123 fallback & safe credential guard
│   │   ├── camera_intelligence.py                # ✅ MODIFIED (Step 15) — Non-blank timestamp check on CameraIntelligenceEvent
│   │   ├── engine.py                             # ✅ MODIFIED (Step 15) — Strict HH:MM time parsing & fail-closed evaluate() on invalid settings/IDs
│   │   ├── hardware.py                           # ✅ MODIFIED (Step 15) — Safe device_id guard & try/finally loop close in remote COSEC trigger
│   │   ├── main.py                               # ✅ MODIFIED (Step 15) — ErrorBoundaryMiddleware + CORS outermost, bounded /events /search /alerts, duplicate & IntegrityError -> 409 rollback, safe timestamp & timeout fallbacks
│   │   ├── schemas.py                            # ✅ MODIFIED (F01 Step 1 + Step 15) — ConfigDict(extra="forbid"), non-blank whitespace & HH:MM validators, device_port 1..65535
│   │   └── logger.py                             # Audit event logger
│   ├── logs/requirements.txt                     # ✅ MODIFIED (Steps 11 & 13) — 4 exact == pins (fastapi, uvicorn[standard]==0.34.0, sse-starlette, pydantic)
│   ├── requirements.txt                          # Backend pinned dependencies (13 == pins; retains pytest==8.3.4 due to pytest-asyncio==0.24.0 <9 constraint)
│   └── pytest.ini                                # Pytest runner config for backend/
├── ingestion-service/app/
│   ├── main.py                                   # ✅ MODIFIED (Step 15) — Strict IngestionRequest & ImageDataInput (extra="forbid") + sanitized 500 handler
│   └── service.py                                # ✅ MODIFIED (Step 15) — Rejects unexpected payload fields instead of silently stripping them
├── intelligence-service/
│   ├── app/
│   │   ├── main.py                               # ✅ MODIFIED (Step 15) — Strict IntelligenceRequest, RecognitionEventInput, FaceBBox, SimilarCandidate, IntelligenceContext (extra="forbid") + sanitized 500 handler
│   │   └── storage_client.py                     # ✅ MODIFIED (Step 19) — Stripped raw exception details, URLs & upstream bodies from logs and returned dicts
│   └── requirements.txt                          # ✅ MODIFIED (Step 11) — 7 exact == pins (pinned typing-extensions, requests)
├── recognition-service/app/main.py               # ✅ MODIFIED (Step 15) — Strict RecognitionIngestionInput & ImageDataInput (extra="forbid") + sanitized 500 handler
├── storage-service/app/
│   ├── config.py                                 # ✅ MODIFIED (Step 19) — _redact_database_url() in Settings.__repr__ and sanitized .env load warning
│   ├── main.py                                   # ✅ MODIFIED (Step 15) — Strict StorageEventRequest & StorageEventMetadata (extra="forbid"), _safe_trace_id, HTTPException 503 preserved, sanitized 500s & query checks
│   └── writer.py                                 # ✅ MODIFIED (Step 19) — Sanitized PyMongoError/Exception messages in error & stats dicts/logs while preserving trace_id
├── tests/
│   ├── __init__.py                               # Test root package init
│   ├── unit/
│   │   ├── __init__.py
│   │   ├── test_rule_engine.py                   # ✅ MODIFIED (F01 + F02 Step 2) — 67 unit tests
│   │   ├── test_review_orchestrator.py           # ✅ MODIFIED (F01 + F02 Step 4) — 32 unit tests
│   │   ├── test_security_middleware.py           # ✅ MODIFIED (F02 Step 8) — 20 unit tests
│   │   ├── test_local_llm_client.py              # ✅ MODIFIED (F01 + F02 Step 6) — 70 unit tests
│   │   ├── test_backend_components.py            # ✅ ADDED (Steps 15 & 19) — 18 unit tests (COSECAdapter, missing-cred fail-closed tests, CosecWorker, SyncWorker, hardware, database, logger, camera_intelligence)
│   │   ├── test_backend_engine.py                # ✅ MODIFIED (Step 15) — 26 unit tests (backend engine & fail-closed HH:MM checks)
│   │   ├── test_backend_schemas.py               # ✅ MODIFIED (F01 Step 1 + Step 15) — 49 unit tests
│   │   ├── test_backend_cosec.py                 # 12 unit tests (COSEC adapter parser)
│   │   └── test_microservices_components.py      # ✅ ADDED (Steps 15 & 19) — 6 unit suites (HashChain, SchemaValidator, StorageWriter, Settings repr redaction, StorageClient sanitization, EntryExitEngine, ConfidenceRouter, Ingestion/Recognition)
│   └── integration/
│       ├── __init__.py
│       ├── test_production_api.py                # ✅ MODIFIED (F01 + F02 Step 10) — 83 isolated integration/concurrency/schema tests
│       ├── test_backend_api.py                   # 23 integration tests (backend routes, 422 boundaries)
│       ├── test_backend_controller_hardening.py  # ✅ ADDED (Step 15) — 9 integration/hardening tests for backend/app/main.py
│       ├── test_backend_worker.py                # 2 integration tests (COSEC worker loop)
│       ├── test_convergence_mission.py           # 11 integration tests (scale, enrollment, multi-gate sync, SSE)
│       └── test_microservices_api.py             # ✅ ADDED (Steps 15 & 19) — 4 microservice FastAPI contract, error-sanitization & malformed-input suites
├── pytest.ini                                    # Pytest runner config (`pythonpath = . backend`)
├── requirements.txt                              # ✅ MODIFIED (F01 Step 6) — 14 exact == pins (includes pytest-cov==6.2.1; retains pytest==8.3.4 due to pytest-asyncio==0.24.0 <9 constraint)
├── FINAL_RELEASE_AUDIT.md                        # ✅ ADDED (Steps 18 & 20) — Independent release audit & PASS/FAIL/BLOCKED matrix
├── REVIEW_PACKET.md                              # ✅ MODIFIED — Complete F01 + F02 + Step 15 + Step 19 verification evidence & matrix
├── CODE_PACKET.md                                # ✅ MODIFIED — This deliverable
└── CODE_INDEX.md                                 # ✅ MODIFIED — Updated component & 432-test inventory
```

---

## 2. Changed Files Summary (38 Modified/Added Files vs `HEAD`: 33 Modified, 5 Added)

### 2.0 Step 15 & Step 19 Repository-Wide Backend, Microservice & Security Remediations
- **`backend/app/schemas.py`**, **`engine.py`**, **`main.py`**, **`background.py`**, **`hardware.py`**, **`camera_intelligence.py`**, **`adapters/cosec.py`**: Added non-blank whitespace & `HH:MM` (`00–23`/`00–59`) & port `1–65535` validation, fail-closed `evaluate()`, `install_security_middlewares` + outermost `CORSMiddleware`, bounded query limits (`/events`, `/users/search`, `/alerts`), duplicate & `IntegrityError` rollback (`409`), safe timestamp parsing, and thread-safe remote gate loop cleanup. In Step 19, removed `"admin"` / `"password123"` hardcoded fallbacks from `cosec.py` and `background.py`, added fail-closed credential checks (`has_credentials=False`), sanitized adapter logs, and hid credentials in `COSECAdapter.__repr__`.
- **`ingestion-service/app/main.py` & `service.py`**, **`intelligence-service/app/main.py` & `storage_client.py`**, **`recognition-service/app/main.py`**, **`storage-service/app/main.py`, `config.py` & `writer.py`**: Replaced raw request dicts with strict nested Pydantic models (`ConfigDict(extra="forbid")`), stopped `IngestionService.process` from silently dropping extra fields, added `_safe_trace_id` and `except HTTPException: raise` (preserving `503`) in `storage-service`, and added sanitized 500 exception handlers. In Step 19, redacted `DATABASE_URL` userinfo/queries in `storage-service/app/config.py` (`Settings.__repr__`) and stripped raw `str(exc)` / URL / response text details from `StorageClient` and `StorageWriter` errors/logs while preserving `trace_id` and HTTP status codes.
- **Step 15 & Step 19 New/Expanded Tests:** Added `tests/unit/test_backend_components.py` (18), `tests/unit/test_microservices_components.py` (6), `tests/integration/test_backend_controller_hardening.py` (9), `tests/integration/test_microservices_api.py` (4), plus expanded `tests/unit/test_backend_schemas.py` (+11) and `tests/unit/test_backend_engine.py` (+11), bringing the suite from 373 to **432 passing tests** (`300` unit + `132` integration; `0` failed, `0` skipped, `0` errors).

### 2.1 Step 10 Modified Files (`api/production.py` Scope)
1. **`api/production.py`**:
   - Added `_strip_non_empty()` and `_infer_direction()` (token-based `in`/`entry`/`enter`/`entrance` vs `out`/`exit`, deterministic `"OUT"` fallback on unknown/ambiguous IDs).
   - Added non-blank whitespace validators on `AccessInput`, `UserEnrollInput`, and local `ManualOverrideInput` subclass; added strict 24-hour `HH:MM` (`00–23`, `00–59`) validator on `SettingsUpdateInput` with `ConfigDict(extra="forbid")`.
   - Added optional `operator_id` on `ProductionEvent` while preserving `RuleEngine` evaluation and `ProductionEvent.user_id = "S100"` on `/manual/override`.
   - Registered `install_security_middlewares(app)` before `CORSMiddleware` so `CORSMiddleware` is outermost and 500 responses retain CORS headers.
   - Added `threading.RLock` (`state_lock`), consistent settings snapshots, atomic duplicate-check + post-success TTL-pruned `duplicate_cache`, bounded `events_log = deque(maxlen=MAX_EVENTS_RETENTION)` (`1000`), `Query(default=50, ge=1, le=1000)` on `GET /events`, `ValueError -> 409 Conflict` on `/review/action`, safe `.get(...)` defaults on `GET /users`, and `await run_in_threadpool(llm_client.analyze, req)` on `/audit/llm-analysis`.
2. **`tests/integration/test_production_api.py`**:
   - Replaced shared global `app` fixture with per-test isolated `create_production_app()` fixtures (`isolated_app`, `client`).
   - Expanded to 83 tests covering schema/whitespace validation, `HH:MM` settings bounds, direction inference, `/events` limits & 1000-event eviction, `/review/action` 404/409 lifecycle, safe `/users` listing, duplicate cache TTL/failure safety, threadpool LLM offloading, CORS + security headers on `200`/`404`/`422`/`500`, `S100` + `operator_id` override audit, and `ThreadPoolExecutor` + `Barrier` concurrency tests.

### 2.2 Earlier `T-GOV-F01` & `T-GOV-F02` (Steps 1–8) Modified Files
3. **`backend/app/schemas.py`** & **`tests/unit/test_backend_schemas.py`** (`38` historical Step 1 tests; expanded to `49` tests in Step 15) — `ConfigDict(extra="forbid")` across all 9 backend schemas (`151` stmts, `2` missed, `12` branches, `2` partial -> `99%` line / `98%` combined line+branch coverage).
4. **`evaluation_engine/rule_engine.py`** & **`tests/unit/test_rule_engine.py`** (67 tests) — `RuleEvaluationResult` `extra="forbid"`, strict `HH:MM` parsing, fail-closed `{}`/partial settings, safe user registry & `user_id` handling, deterministic canonical JSON hashing (`compute_state_hash`).
5. **`task_selector/review_orchestrator.py`** & **`tests/unit/test_review_orchestrator.py`** (32 tests) — `extra="forbid"`, non-blank field validation, duplicate `trace_id` & re-resolution rejection (`ValueError`), explicit action check, `threading.RLock`, `model_copy(deep=True)`.
6. **`integrations/local_llm_client.py`** & **`tests/unit/test_local_llm_client.py`** (70 tests) — `extra="forbid"`, non-blank prompt, timeout & HTTP/HTTPS URL/port validation, explicit HTTP/timeout/JSON/payload handling, accurate fallback metadata, safe warning logging without prompt/credential exposure.
7. **`security/middleware.py`** & **`tests/unit/test_security_middleware.py`** (20 tests) — `_resolve_trace_id` (`request.state.trace_id` + ASCII `^[A-Za-z0-9._:-]{1,128}\Z`), `_apply_security_headers` across all response paths & standalone handlers, `jsonable_encoder` on 422s, preserved `exc.headers`, sanitized 500 + `logger.exception`.
8. **`requirements.txt`**, **`backend/logs/requirements.txt`**, **`intelligence-service/requirements.txt`**, **`REVIEW_PACKET.md`**, **`CODE_PACKET.md`**, **`CODE_INDEX.md`** — All 61 dependencies across all 8 `requirements.txt` files strictly pinned with `==` (added `pytest-cov==6.2.1` to root; pinned `backend/logs/requirements.txt` with `uvicorn[standard]==0.34.0` in Step 13 and `intelligence-service/requirements.txt` in Step 11; retained `pytest==8.3.4` due to `pytest-asyncio==0.24.0` conflict with `pytest==9.0.3`), and updated verification documentation for `Shivam Pal`.

---

## 3. Scope & Remaining Gaps

- **Verified Baseline Summary (Steps 18 & 19):** `432` passing tests (`300` unit + `132` integration; `0` failed, `0` skipped, `0` errors); **95%** full active-repository line coverage / **92%** combined line+branch coverage (`3488` stmts, `185` missed, `874` branches, `133` partial); **98%** line / **97%** combined line+branch coverage across the 6 primary target modules (`713` stmts, `15` missed, `150` branches, `11` partial); Step 18 baseline 50 consecutive deterministic runs produced 1 unique SHA-256 hash (`3e84916a29863cc5ba69770a44462b584d5f7894c7335c2e4f40d225c56bfe29`; `rule_engine.py` unchanged in Step 19).
- **Mandatory `pytest==9.0.3` vs `pytest-asyncio==0.24.0` Conflict (Written Waiver Pending):** `pytest==8.3.4` + `pytest-asyncio==0.24.0` remain retained without modifying any dependency pin or `.venv`; the resolver conflict (`ResolutionImpossible` — `pytest-asyncio==0.24.0` requires `pytest<9,>=8.2`) awaits a written governance waiver. Standalone microservice container pins (`fastapi==0.104.1`, `pydantic==2.5.0`, `pytest==7.4.3`) are likewise unchanged.
- **Authentication / Authorization (Policy B):** Intentionally excluded from `T-GOV-F02`, Step 15, and Step 19; sensitive routes in `api/production.py`, `backend/app/main.py`, and microservices remain unauthenticated and tracked as a separate security task.
- **Parikshak DB & Governance Sign-Off:** Parikshak DB confirmation with **Ishan Shirode** is not confirmed, and no governance sign-off or external approval is claimed.

---

## 4. Verification Commands

```powershell
# 1. Run unit, integration, and full repository suites (300 unit + 132 integration = 432 tests)
.venv\Scripts\python.exe -m pytest tests/unit -v
.venv\Scripts\python.exe -m pytest tests/integration -v
.venv\Scripts\python.exe -m pytest -v

# 2. Check full active repository line coverage (95%) and line+branch coverage (92%)
.venv\Scripts\python.exe -m pytest -q --cov=api --cov=evaluation_engine --cov=task_selector --cov=integrations --cov=security --cov=app --cov-report=term
.venv\Scripts\python.exe -m pytest --cov=api --cov=evaluation_engine --cov=task_selector --cov=integrations --cov=security --cov=app --cov-branch --cov-report=term-missing

# 3. Verify dependency consistency & git patch hygiene
.venv\Scripts\python.exe -m pip check
git diff --check
```
