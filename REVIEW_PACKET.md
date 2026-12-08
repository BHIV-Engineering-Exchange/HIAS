# REVIEW_PACKET.md — HIAS Software Audit Remediation & Verification (`T-GOV-F01` & `T-GOV-F02`)

**Task Title:** HIAS Hostel Software Audit — Schema Hardening (`T-GOV-F01`) & Logic/Reliability Remediation (`T-GOV-F02`)
**Assignee Candidate:** Shivam Pal
**Product Governance:** BHIV
**Authority:** PARIKSHAK Production Runtime Engine & NIYANTRAN Task Orchestration
**Final Verification Date:** 2026-12-07
**Current Status:** Repository-Wide `T-GOV-F01`, `T-GOV-F02` & Step 19 Security Hardening Verified (`432 passed`, `95%` line / `92%` combined line+branch coverage) — `pytest==9.0.3` Waiver Pending, Policy B `AuthN/AuthZ` Separate, Parikshak DB (Ishan Shirode) & Governance Sign-Off Pending

---

## 1. Executive Summary

This packet records the complete verification evidence for `T-GOV-F01` (strict Pydantic schema enforcement) and `T-GOV-F02` (incorrect-logic, error-boundary, concurrency, and test-isolation remediation) across the six primary target modules **and** Step 15 repository-wide controller/microservice remediations:

1. `evaluation_engine/rule_engine.py`
2. `task_selector/review_orchestrator.py`
3. `integrations/local_llm_client.py`
4. `security/middleware.py`
5. `api/production.py`
6. `backend/app/schemas.py` (`T-GOV-F01` strict schema scope + Step 15 whitespace & `HH:MM` validators)
7. `backend/app/main.py`, `engine.py`, `hardware.py`, `background.py`, `camera_intelligence.py`, `adapters/cosec.py` (Step 15 controller hardening + Step 19 COSEC credential fallback removal & safe failure)
8. `ingestion-service`, `intelligence-service` (`storage_client.py` exception sanitization), `recognition-service`, `storage-service` (`config.py` `Settings.__repr__` redaction & `writer.py` exception sanitization)

All **432** tests (`300` unit + `132` integration) in the repository pass (`0` failures, `0` skipped, `0` errors) under the locked environment (`pytest==8.3.4` + `pytest-asyncio==0.24.0`). Combined coverage across the six original target modules remains **98% line coverage** (`713` stmts, `15` missed) and **97% line+branch coverage** (`150` branches, `11` partial). Full active-repository coverage across root target modules, `backend/app/`, and all four microservices is **95% line coverage** (`3488` stmts, `185` missed) and **92% combined line+branch coverage** (`874` branches, `133` partial). Mandatory `pytest==9.0.3` vs `pytest-asyncio==0.24.0` waiver remains pending, authentication/authorization remain **excluded** under Policy B as a separate security task, Parikshak DB update with **Ishan Shirode** is unconfirmed, and no governance sign-off is claimed.

---

## 2. Original Audit Findings & Implemented Remediations

| Module | Original Findings (`F01` / `F02`) | Implemented Remediation | Status |
|---|---|---|---|
| `backend/app/schemas.py` | 8 of 9 Pydantic models lacked `extra="forbid"`. | Applied `ConfigDict(extra="forbid")` to all 9 models (`AccessInput`, `ReviewAction`, `ManualOverrideInput`, `UserEnrollInput`, `CredentialCreateInput`, `GateRegisterInput`, `GateSyncTriggerInput`, `SettingsUpdateInput`, `ControllerEvent`). | **VERIFIED** |
| `evaluation_engine/rule_engine.py` | `RuleEvaluationResult` lacked `extra="forbid"`; `is_within_time_window` accepted invalid hours/minutes (`99:99`); `settings={}` got defaults; missing `"name"` raised `KeyError`; `default=str` allowed unstable state hashing. | Added `ConfigDict(extra="forbid")`; added strict `_parse_time_to_minutes` (`HH:MM`, `00–23`, `00–59`); fail-closed `DENY` on `{}` / partial / invalid settings; safe user record & `user_id` validation; canonical deterministic JSON hashing rejecting `NaN`, `Infinity`, arbitrary objects, and non-string keys while canonically sorting sets. Emergency-mode policy preserved. | **VERIFIED** |
| `task_selector/review_orchestrator.py` | Models lacked `extra="forbid"`; duplicate `trace_id` overwrote items; resolved items could be re-resolved; blank fields accepted; no `RLock` despite docstring claim; mutable internal references returned; silent `else:` treated unknown actions as reject. | Added `ConfigDict(extra="forbid")` and non-blank validators; duplicate `trace_id` raises `ValueError`; terminal status guard rejects re-resolution with `ValueError`; explicit `TypeError`/`ValueError` for invalid `resolve()` input or unsupported actions; `threading.RLock` on queue ops; returns `model_copy(deep=True)`. | **VERIFIED** |
| `integrations/local_llm_client.py` | Models lacked `extra="forbid"`; unvalidated `timeout`/`endpoint_url`; empty `LOCAL_LLM_URL` broke fallback; blanket `except Exception: pass` swallowed errors with misleading reason; empty/malformed JSON `response` returned `success=True, is_fallback=False`. | Added `ConfigDict(extra="forbid")` & non-blank `prompt`; validated positive finite `timeout` and HTTP/HTTPS `endpoint_url` with TCP port `1–65535`; safe `LOCAL_LLM_URL` fallback; explicit `Timeout`/`RequestException`/HTTP-status/JSON-payload validation; non-negative `eval_count`; safe `WARNING` logging without leaking prompts/credentials; `[OFFLINE_FALLBACK]` contract preserved. | **VERIFIED** |
| `security/middleware.py` | Missing `X-Frame-Options: DENY` on 500; missing `nosniff`/`DENY` in standalone handlers; `X-Trace-ID` mismatch between body and header on 422/4xx; unvalidated `X-Trace-ID` header; `error_type` exposed on 500; Pydantic `ValueError` in `ctx` risked 422 serialization crash; `exc.headers` dropped. | Added `_resolve_trace_id` (`request.state.trace_id`, ASCII `^[A-Za-z0-9._:-]{1,128}\Z`, UUID4 fallback); `_apply_security_headers` sets `X-Trace-ID`, `nosniff`, `DENY` on all paths (`200`, `422`, `HTTPException`, `500`); removed `error_type` & added `logger.exception`; used `jsonable_encoder(exc.errors())`; preserved `exc.headers` (`WWW-Authenticate`, `Retry-After`). | **VERIFIED** |
| `api/production.py` | Missing `extra="forbid"`, whitespace/limits/`409`/`RLock`/CORS order/threadpool LLM issues. | Applied `ConfigDict(extra="forbid")`, strip validators, strict `HH:MM` checks, `Query(ge=1, le=1000)`, `409` on `/review/action`, `RLock`, bounded `events_log`, `CORSMiddleware` outermost, `S100` + `operator_id`. | **VERIFIED** |
| `backend/app/` (`main.py`, `schemas.py`, `engine.py`, `background.py`, `hardware.py`, `camera_intelligence.py`, `adapters/cosec.py`) | Parallel controller lacked error-boundary middleware, whitespace/port/`HH:MM` checks, pagination bounds, `IntegrityError` handling, malformed timestamp guard, and retained hardcoded COSEC fallback `password123`. | Step 15 added strip/`HH:MM`/port validators, fail-closed engine, error boundaries, `409` rollback, and safe timestamp parsing; Step 19 removed `"admin"`/`"password123"` fallbacks, enforced fail-closed auth checks (`has_credentials=False`), sanitized adapter logs, and hid credentials in `COSECAdapter.__repr__`. | **VERIFIED (Steps 15 & 19)** |
| Microservices (`ingestion`, `intelligence`, `recognition`, `storage`) | Raw dicts/permissive models, `storage-service` `503`->`500` & `trace_id` bugs, `Settings.__repr__` exposed `DATABASE_URL`, and `StorageClient`/`StorageWriter` surfaced raw `str(exc)`. | Step 15 enforced nested `extra="forbid"` schemas and `503` preservation; Step 19 added `_redact_database_url()` in `storage-service/app/config.py` and sanitized `StorageClient`/`StorageWriter` error dicts/logs while preserving `trace_id` and status codes. | **VERIFIED (Steps 15 & 19)** |

---

## 3. Acceptance Criteria Verification Matrix (`T-GOV-F02`)

| Gate / Criterion | Measured Evidence | Status |
|---|---|---|
| **Full pytest suite passes** | **432 passed, 0 failed, 0 skipped, 0 errors** (`300` unit in `1.97s` + `132` integration in `4.19s`; full suite `5.13s` via `python -m pytest -v` in `.venv`, Python `3.12.10`, `pytest 8.3.4`, `pytest-asyncio 0.24.0`, `pytest-cov 6.2.1`) | **PASS** |
| **50 consecutive deterministic SHA-256 runs (Step 18 Baseline)** | Step 18 baseline: 50 independent `RuleEngine().evaluate(...)` runs produced 1 identical SHA-256 hash: `3e84916a29863cc5ba69770a44462b584d5f7894c7335c2e4f40d225c56bfe29` (`evaluation_engine/rule_engine.py` unchanged in Step 19) | **PASS (Step 18 Baseline)** |
| **Zero unhandled HTTP 500 on malformed inputs** | Controlled `4xx` (`422`/`404`/`400`/`409`) responses across `api/production.py`, `backend/app/main.py`, and all 4 microservices (`ingestion`, `intelligence`, `recognition`, `storage`) with sanitized 500 boundaries | **PASS** |
| **Strict inbound Pydantic validation (`extra="forbid"`)** | Applied across `api/production.py`, `backend/app/schemas.py`, `backend/app/camera_intelligence.py`, and all 4 microservice `app/main.py` boundaries (including nested models) | **PASS** |
| **Coverage > 90% (Target remediated modules)** | **98% line coverage** (`713` stmts, `15` missed) and **97% line+branch coverage** (`150` branches, `11` partial) across the 6 original target modules | **PASS** |
| **Coverage > 90% (Full active repository: root + `backend/app/` + microservices)** | **95% line coverage** (`3488` stmts, `185` missed) and **92% combined line+branch coverage** (`874` branches, `133` partial) across all active packages (`api`, `evaluation_engine`, `task_selector`, `integrations`, `security`, `backend/app`, and all 4 microservice `app` packages) | **PASS** |
| **Step 19 security hardening (5 modules)** | COSEC fallback `password123` removed & fail-closed (`cosec.py` `100%`/`99%`, `background.py` `98%`/`95%`), `Settings.__repr__` redacted (`storage-service/app/config.py` `78%`/`72%`), `StorageClient` (`88%`/`87%`) & `StorageWriter` (`95%`/`89%`) exceptions sanitized | **PASS** |
| **Dependency pinning (`==`) — All 8 repository `requirements.txt` files** | All 61 package entries across all 8 `requirements.txt` files strictly pinned with `==` (`0` unpinned or range entries; `backend/logs/requirements.txt` has `uvicorn[standard]==0.34.0`; `pip check` clean; no pins modified in Step 15) | **PASS** |
| **Mandatory brief dependency versions (`pytest==9.0.3`, `uvicorn[standard]==0.34.0`)** | `uvicorn[standard]==0.34.0` is pinned and satisfied in root, `backend/`, and `backend/logs/`; **`pytest==8.3.4` + `pytest-asyncio==0.24.0` locked per Step 15 Section 2** because `pytest==9.0.3` and `pytest-asyncio==0.24.0` fail pip resolution (`ResolutionImpossible`: `pytest-asyncio 0.24.0` requires `pytest<9,>=8.2`). Legacy microservice Docker pins (`fastapi==0.104.1`, `pydantic==2.5.0`, `pytest==7.4.3`) also remain unchanged per Step 15 | **UNRESOLVED (Awaiting Governance Waiver)** |
| **Microservice schema hardening & `storage-service` fixes** | Strict Pydantic `extra="forbid"` request/nested models added to `ingestion`, `intelligence`, `recognition`, and `storage` services; `storage-service` malformed `trace_id` & `503` preservation verified (`test_microservices_api.py` & `test_microservices_components.py`) | **PASS** |
| **Patch hygiene (`git diff --check`)** | Exit code `0` — 0 trailing whitespace or patch formatting errors | **PASS** |
| **Authentication / Authorization** | Intentionally **out of scope (Policy B)** — tracked as a separate security task | **NOT IMPLEMENTED (Policy B)** |

---

## 4. Verification Evidence Details

### 4.1 Deterministic SHA-256 Execution Proof (Step 18 Baseline)

- **Canonical implementation:** `compute_state_hash()` in `evaluation_engine/rule_engine.py` uses recursive canonicalization (`_canonicalize_hash_value`) and `json.dumps(..., sort_keys=True, separators=(",", ":"), allow_nan=False)`.
- **Step 18 50-run independent verification (`evaluation_engine/rule_engine.py` unchanged in Step 19):**
  - `50` fresh `RuleEngine().evaluate("S001", settings={"emergency_mode": False, "access_window_start": "07:00", "access_window_end": "21:00"}, simulated_time="14:30")` invocations: `unique=1`
  - `50` fresh `compute_state_hash({"user_id": "S001", "decision": "ALLOW", "reason": "VALID", "rule": "RULE_3_GRANT_ACCESS"})` invocations: `unique=1`
  - **SHA-256 Hash:** `3e84916a29863cc5ba69770a44462b584d5f7894c7335c2e4f40d225c56bfe29`

### 4.2 Coverage Breakdown (`--cov-branch --cov-report=term-missing`)

#### A. Six Remediated Target Modules (`T-GOV-F01` / `T-GOV-F02` Scope)

| Module | Stmts | Miss | Branch | BrPart | Line+Branch Cover | Missing Lines / Branches |
|---|---:|---:|---:|---:|---:|---|
| `api/production.py` | 203 | 3 | 26 | 3 | **97%** (`99%` line) | `82, 126, 155` |
| `backend/app/schemas.py` (`app.schemas`) | 151 | 2 | 12 | 2 | **98%** (`99%` line) | `31, 92` |
| `evaluation_engine/rule_engine.py` | 123 | 2 | 52 | 2 | **98%** | `100, 127` |
| `integrations/local_llm_client.py` | 111 | 6 | 38 | 4 | **93%** (`95%` line) | `64, 67, 89, 91->99, 214-221` |
| `security/middleware.py` | 52 | 0 | 4 | 0 | **100%** | — |
| `task_selector/review_orchestrator.py` | 73 | 2 | 18 | 0 | **98%** (`97%` line) | `130-131` |
| **TOTAL (Target Scope)** | **713** | **15** | **150** | **11** | **97%** (`98%` line) | — |

#### B. Full Active Repository (`api`, `evaluation_engine`, `task_selector`, `integrations`, `security`, `backend/app`, and 4 Microservices)

- **Combined Total (Line Coverage):** `3488` stmts, `185` missed -> **95% line coverage**.
- **Combined Total (Line + Branch Coverage):** `3488` stmts, `185` missed, `874` branches, `133` partial branches -> **92% combined line+branch coverage**.
- **Step 19 Security-Hardened Module Coverage (Line / Combined Line+Branch):** `backend/app/adapters/cosec.py` **100% / 99%** (`206` stmts, `0` miss, `64` branch, `3` brpart), `backend/app/background.py` **98% / 95%** (`188` stmts, `4` miss, `68` branch, `9` brpart), `storage-service/app/writer.py` **95% / 89%** (`135` stmts, `7` miss, `48` branch, `13` brpart), `intelligence-service/app/storage_client.py` **88% / 87%** (`82` stmts, `10` miss, `22` branch, `4` brpart), `storage-service/app/config.py` **78% / 72%** (`65` stmts, `14` miss, `16` branch, `3` brpart).
- **Other Controller Module Upgrades:** `backend/app/main.py` **95% / 93%**, `backend/app/camera_intelligence.py` **98% / 98%**, `backend/app/database.py` **100% / 96%**, `backend/app/hardware.py` **89% / 89%**, `backend/app/logger.py` **100%**, `backend/app/engine.py` **100%**, `backend/app/schemas.py` **99% / 98%**.

---

## 5. Known Limitations & Pending Governance Blockers

1. **Authentication & Authorization Gap (Policy B):** Endpoints in `api/production.py`, `backend/app/main.py`, and the four microservices have **no authentication or authorization checks**. Per Policy B, AuthN/AuthZ remains excluded and is tracked as a separate security task prior to production deployment.
2. **Locked Dependency Conflict (Written Waiver Pending):** Per Step 15 Section 2, `pytest==8.3.4` and `pytest-asyncio==0.24.0` remain locked without modifying any `requirements.txt` pins or `.venv`. The original brief conflict (`pytest==9.0.3` vs `pytest-asyncio==0.24.0` `ResolutionImpossible`: `pytest<9,>=8.2`) awaits a formal written governance waiver. Standalone microservice Docker pins (`fastapi==0.104.1`, `pydantic==2.5.0`, `pytest==7.4.3`, `uvicorn[standard]==0.24.0`) also remain unchanged.
3. **Parikshak DB Confirmation & Governance Sign-Off:** Parikshak DB update with **Ishan Shirode** is **not confirmed**, and formal governance sign-off has not been granted or claimed.
4. **Emergency-Mode & Manual Override Policies:** Preserved per approved policy: `RuleEngine` `Rule 0` still permits unknown users in `emergency_mode=True`, and `/manual/override` evaluates `"S100"` while recording `payload.operator_id` separately in `api/production.py`.
5. **Repository-Wide Exact Pinning (`61/61`):** Verified clean (`pip check` exit `0`, `0` unpinned entries across all 8 `requirements.txt` files). Microservice tests stub optional container-only libraries (`jsonschema`, `pymongo`) inside the test harness so the locked `.venv` executes all tests cleanly without modifying dependencies.

---

## 6. Historical Baseline Record (`T-GOV-F02`, 2026-10-27)

> **Historical Note:** Prior `T-GOV-F02` submission records dated `2026-10-27` (on Python `3.11.3`, reporting **119 passed** tests prior to adding `test_convergence_mission.py`, `T-GOV-F01` schema tests, `T-GOV-F02` Steps 2–10 remediations, Step 15 repository-wide remediations, and Step 19 security hardening) are superseded by the current **432 passed** verification results above.
