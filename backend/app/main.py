import asyncio
import logging
import os
from pathlib import Path
import re
import sys
import time
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

import httpx
from fastapi import Depends, FastAPI, HTTPException, Query, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.sql import func

try:
    from security.middleware import install_security_middlewares
except ImportError:  # pragma: no cover - fallback when running inside backend/ cwd
    _repo_root = str(Path(__file__).resolve().parents[2])
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)
    from security.middleware import install_security_middlewares

from app.schemas import (
    AccessInput, ControllerEvent, Decision, Reason, Direction, Method,
    ReviewAction, ManualOverrideInput, UserEnrollInput, SettingsUpdateInput,
    GateRegisterInput, GateSyncTriggerInput, CredentialCreateInput
)
from app.engine import evaluate, seed_db
from app.hardware import open_gate, GPIO_ENABLED
from app.logger import log_event
from app.database import engine, Base, get_db
from app import camera_intelligence
from app.camera_intelligence import CameraIntelligenceEvent, CameraEventType
from app.models import User, Credential, Gate, GateSyncStatus, Event, Setting
from app.background import CosecWorker, SyncWorker, resolve_identity

# Initialize Database Schema
Base.metadata.create_all(bind=engine)

app = FastAPI(title="HIAS Controller Core", version="0.3.0")

# Error Boundary & Security Middlewares (inner so CORSMiddleware remains outermost)
install_security_middlewares(app)

# Bulletproof CORS Configuration for Girls Hostel onsite local network & cross-origin SSE
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_origin_regex=r"https?://.*",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],
)

logger = logging.getLogger(__name__)
_HHMM_PATTERN = re.compile(r"^[0-9]{2}:[0-9]{2}\Z")
_ENTRY_TOKENS = frozenset({"in", "entry", "enter", "entrance"})
_EXIT_TOKENS = frozenset({"out", "exit"})


def _is_valid_hhmm(value: Any) -> bool:
    if not isinstance(value, str) or not _HHMM_PATTERN.fullmatch(value):
        return False
    hour, minute = map(int, value.split(":"))
    return 0 <= hour <= 23 and 0 <= minute <= 59


def _safe_parse_timestamp(value: Any) -> datetime:
    """Parses an ISO-8601 timestamp string safely, falling back to utcnow() on malformed input."""
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except (ValueError, TypeError):
            pass
    return datetime.utcnow()


def _infer_direction(device_id: str) -> Direction:
    tokens = re.findall(r"[a-z]+", device_id.lower())
    has_entry = any(t in _ENTRY_TOKENS for t in tokens)
    has_exit = any(t in _EXIT_TOKENS for t in tokens)
    if has_entry and not has_exit:
        return Direction.IN
    return Direction.OUT


def _safe_enum(enum_cls, value: Any, default):
    if value is None:
        return default
    try:
        return enum_cls(value)
    except ValueError:
        return default


def _commit_with_boundary(db: Session, conflict_detail: str = "Database constraint conflict") -> None:
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail=conflict_detail)
    except SQLAlchemyError:
        db.rollback()
        logger.exception("Database operation failed")
        raise HTTPException(status_code=500, detail="Database operation failed")


def _next_placeholder_card(db: Session, ref_id: int) -> str:
    candidate = f"328016{ref_id:04d}"
    offset = 0
    while db.query(Credential).filter(Credential.card_number == candidate).first():
        offset += 1
        candidate = f"328016{ref_id + offset:04d}"
    return candidate


def _safe_storage_timeout() -> float:
    raw = os.getenv("STORAGE_REQUEST_TIMEOUT", "5.0")
    try:
        val = float(raw)
        if val > 0:
            return val
    except (ValueError, TypeError):
        pass
    return 5.0

# --- Global State ---
SSE_CLIENTS: List[asyncio.Queue] = []
DUPLICATE_CACHE = {}  # (user_id, device_id) -> timestamp
DUPLICATE_THRESHOLD = 2.0
REVIEW_QUEUE = {}  # trace_id -> ControllerEvent

# Default Settings (will be overridden by DB if exists)
SYSTEM_SETTINGS = {
    "emergency_mode": False,
    "access_window_start": "07:00",
    "access_window_end": "21:00",
    "require_admin_approval": False
}

COSEC_WORKER: Optional[CosecWorker] = None
SYNC_WORKER: Optional[SyncWorker] = None


@app.on_event("startup")
async def startup_event():
    with next(get_db()) as db:
        seed_db(db)
        # Load settings from DB if they exist and pass validation
        db_settings = db.query(Setting).all()
        for s in db_settings:
            if s.key in ("emergency_mode", "require_admin_approval"):
                SYSTEM_SETTINGS[s.key] = str(s.value).strip().lower() == "true"
            elif s.key in ("access_window_start", "access_window_end"):
                if _is_valid_hhmm(s.value):
                    SYSTEM_SETTINGS[s.key] = s.value
            elif s.key in SYSTEM_SETTINGS:
                SYSTEM_SETTINGS[s.key] = s.value

    # Initialize COSEC Background Worker & Sync Engine
    global COSEC_WORKER, SYNC_WORKER
    SYNC_WORKER = SyncWorker(get_db)
    COSEC_WORKER = CosecWorker(process_access_request, broadcast_event)
    asyncio.create_task(COSEC_WORKER.start())


@app.on_event("shutdown")
async def shutdown_event():
    if COSEC_WORKER:
        await COSEC_WORKER.stop()


async def broadcast_event(event: ControllerEvent):
    """Push event to all connected SSE clients."""
    data = event.model_dump_json()
    for queue in list(SSE_CLIENTS):
        try:
            await queue.put(data)
        except Exception:
            pass


def process_access_request(
    db: Session,
    user_id: str,
    method: Method,
    device_id: str,
    bypass_cache: bool = False
) -> Optional[ControllerEvent]:
    """Core logic for processing access requests from any gate or reader."""
    # 1. Duplicate Prevention with expired entry pruning
    if not bypass_cache:
        now = time.monotonic()
        expired = [k for k, seen in DUPLICATE_CACHE.items() if now - seen >= DUPLICATE_THRESHOLD]
        for k in expired:
            del DUPLICATE_CACHE[k]
        dup_key = (user_id, device_id)
        if dup_key in DUPLICATE_CACHE:
            return None
        DUPLICATE_CACHE[dup_key] = now

    # 2. Enrichment & Deterministic Decision
    decision, reason, name = evaluate(db, user_id, dict(SYSTEM_SETTINGS))

    # 3. Infer Direction from device_id or Gate registry
    direction = _infer_direction(device_id)
    gate = db.query(Gate).filter(Gate.gate_id == device_id).first()
    if gate and gate.direction:
        direction = Direction.IN if gate.direction.upper() == "IN" else Direction.OUT

    # Resolve canonical user_id if RFID card number was passed
    cred = db.query(Credential).filter(Credential.card_number == user_id).first()
    canonical_user_id = cred.user_id if cred else user_id

    # 4. Build Canonical Event
    event = ControllerEvent(
        user_id=canonical_user_id,
        name=name,
        direction=direction,
        method=method,
        decision=decision,
        reason=reason,
        device_id=device_id
    )

    # 5. Trigger Hardware if ALLOWed
    if decision == Decision.ALLOW:
        open_gate(event.trace_id, event.user_id, device_id)

    # 6. Save to Central Database
    db_event = Event(
        trace_id=event.trace_id,
        user_id=event.user_id if event.user_id != "UNKNOWN" else None,
        name=event.name,
        direction=event.direction,
        method=event.method,
        decision=event.decision,
        reason=str(event.reason),
        device_id=event.device_id,
        timestamp=_safe_parse_timestamp(event.timestamp)
    )
    db.add(db_event)
    try:
        db.commit()
    except SQLAlchemyError:
        db.rollback()
        logger.exception("Failed persisting access event trace_id=%s", event.trace_id)
        raise

    return event


# ---------------------------------------------------------------------------
# Core Health & Status
# ---------------------------------------------------------------------------

@app.get("/health")
async def health_check(db: Session = Depends(get_db)):
    user_count = db.query(User).count()
    gate_count = db.query(Gate).count()
    cred_count = db.query(Credential).count()
    return {
        "status": "healthy",
        "service": "hias-controller",
        "timestamp": datetime.now().isoformat(),
        "database": "connected",
        "metrics": {
            "total_users": user_count,
            "registered_gates": gate_count,
            "credentials": cred_count
        }
    }


# ---------------------------------------------------------------------------
# Real-Time SSE Stream with Heartbeat Keep-Alive
# ---------------------------------------------------------------------------

@app.get("/events/stream")
async def event_stream(request: Request):
    queue = asyncio.Queue()
    SSE_CLIENTS.append(queue)

    async def event_generator():
        try:
            # Immediate connection acknowledgement
            yield 'event: ping\ndata: {"status":"connected"}\n\n'
            while True:
                if await request.is_disconnected():
                    break
                try:
                    data = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield f"data: {data}\n\n"
                except asyncio.TimeoutError:
                    # Keep-alive heartbeat comment prevents proxy drops
                    yield ": ping\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            if queue in SSE_CLIENTS:
                SSE_CLIENTS.remove(queue)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
            "Access-Control-Allow-Origin": "*"
        }
    )


# ---------------------------------------------------------------------------
# Access Event Pipeline
# ---------------------------------------------------------------------------

@app.post("/access/event", response_model=ControllerEvent)
async def access_event(payload: AccessInput, db: Session = Depends(get_db)):
    event = process_access_request(db, payload.user_id, payload.method, payload.device_id)
    if not event:
        raise HTTPException(status_code=429, detail="Duplicate scan ignored")
    await broadcast_event(event)
    return event


@app.get("/events")
async def get_events(
    limit: int = Query(default=10, ge=1, le=1000),
    offset: int = Query(default=0, ge=0),
    db: Session = Depends(get_db),
):
    db_events = (
        db.query(Event)
        .order_by(Event.timestamp.desc())
        .offset(offset)
        .limit(limit)
        .all()
    )
    return [
        ControllerEvent(
            trace_id=e.trace_id,
            user_id=e.user_id or "UNKNOWN",
            name=e.name or "Unknown User",
            direction=_safe_enum(Direction, e.direction, Direction.IN),
            method=_safe_enum(Method, e.method, Method.RFID),
            decision=_safe_enum(Decision, e.decision, Decision.DENY),
            reason=e.reason or Reason.VALID,
            device_id=e.device_id or "unknown",
            timestamp=e.timestamp.isoformat() if e.timestamp else datetime.now().isoformat()
        ) for e in db_events
    ]


# ---------------------------------------------------------------------------
# Identity & One-Click Enrollment API
# ---------------------------------------------------------------------------

@app.get("/users")
async def get_all_users(db: Session = Depends(get_db)):
    db_users = db.query(User).all()
    return [
        {
            "user_id": u.user_id,
            "name": u.name,
            "role": u.role,
            "ref_user_id": u.ref_user_id,
            "department": u.department,
            "active": u.active,
            "credentials": [
                {
                    "credential_id": c.credential_id,
                    "type": c.type,
                    "card_number": c.card_number,
                    "status": c.status
                } for c in u.credentials
            ]
        } for u in db_users
    ]


@app.post("/users")
async def enroll_user(user: UserEnrollInput, db: Session = Depends(get_db)):
    """Standard user creation endpoint (backward compatible)."""
    if db.query(User).filter(User.user_id == user.user_id).first():
        raise HTTPException(status_code=400, detail="User ID already exists")

    if user.ref_user_id is not None and db.query(User).filter(User.ref_user_id == user.ref_user_id).first():
        raise HTTPException(status_code=409, detail=f"Reference user ID {user.ref_user_id} already exists")

    if user.rfid_card and db.query(Credential).filter(Credential.card_number == user.rfid_card).first():
        raise HTTPException(status_code=409, detail=f"RFID card {user.rfid_card} is already assigned")

    ref_id = user.ref_user_id
    if not ref_id:
        max_ref = db.query(func.max(User.ref_user_id)).scalar() or 1000
        ref_id = max_ref + 1

    db_user = User(
        user_id=user.user_id,
        name=user.name,
        role=user.role,
        ref_user_id=ref_id,
        department=user.department or "Hostel Resident"
    )
    db.add(db_user)
    _commit_with_boundary(db, "User ID or reference ID conflict")
    return {"status": "success", "user_id": user.user_id}


@app.post("/users/enroll")
async def enroll_user_one_click(user_in: UserEnrollInput, db: Session = Depends(get_db)):
    """
    Outcome 2: One-Click Central Enrollment Flow.
    Creates canonical User identity, creates RFID/Face Credential,
    registers sync across all physical hostel gates, and pushes provisioning.
    """
    # 1. Duplicate check on User ID
    if db.query(User).filter(User.user_id == user_in.user_id).first():
        raise HTTPException(status_code=400, detail="User ID already exists")

    # 2. Duplicate check on RFID Card & ref_user_id
    if user_in.rfid_card:
        existing_card = db.query(Credential).filter(Credential.card_number == user_in.rfid_card).first()
        if existing_card:
            raise HTTPException(
                status_code=409,
                detail=f"RFID card {user_in.rfid_card} is already assigned to user {existing_card.user_id}"
            )

    if user_in.ref_user_id is not None and db.query(User).filter(User.ref_user_id == user_in.ref_user_id).first():
        raise HTTPException(status_code=409, detail=f"Reference user ID {user_in.ref_user_id} already exists")

    # 3. Reference ID allocation
    ref_id = user_in.ref_user_id
    if not ref_id:
        max_ref = db.query(func.max(User.ref_user_id)).scalar() or 1000
        ref_id = max_ref + 1

    # 4. Save canonical user record
    new_user = User(
        user_id=user_in.user_id,
        name=user_in.name,
        role=user_in.role,
        ref_user_id=ref_id,
        department=user_in.department or "Hostel Resident",
        active=True
    )
    db.add(new_user)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(status_code=409, detail="User ID or reference ID conflict")

    # 5. Create Credentials
    created_creds = []
    if user_in.rfid_card:
        rfid_cred = Credential(
            credential_id=str(uuid.uuid4()),
            user_id=new_user.user_id,
            type="RFID",
            card_number=user_in.rfid_card,
            status="PENDING"
        )
        db.add(rfid_cred)
        created_creds.append(rfid_cred)

    if user_in.face_data:
        face_cred = Credential(
            credential_id=str(uuid.uuid4()),
            user_id=new_user.user_id,
            type="FACE",
            face_data=user_in.face_data,
            status="PENDING"
        )
        db.add(face_cred)
        created_creds.append(face_cred)

    # If no credential given, create unique default RFID credential placeholder
    if not created_creds:
        rfid_cred = Credential(
            credential_id=str(uuid.uuid4()),
            user_id=new_user.user_id,
            type="RFID",
            card_number=_next_placeholder_card(db, ref_id),
            status="PENDING"
        )
        db.add(rfid_cred)
        created_creds.append(rfid_cred)

    # 6. Associate with all active registered gates
    gates = db.query(Gate).filter(Gate.is_active == True).all()
    for cred in created_creds:
        for gate in gates:
            sync_entry = GateSyncStatus(
                id=str(uuid.uuid4()),
                credential_id=cred.credential_id,
                gate_id=gate.gate_id,
                status="PENDING"
            )
            db.add(sync_entry)

    _commit_with_boundary(db, "Enrollment conflict: duplicate user, reference ID, or RFID card")

    # 7. Drive Synchronization
    sync_report = {}
    if user_in.auto_sync:
        sync_worker = SyncWorker(get_db)
        sync_report = await sync_worker.sync_user_to_all_gates(new_user.user_id)

    return {
        "status": "success",
        "user_id": new_user.user_id,
        "name": new_user.name,
        "ref_user_id": new_user.ref_user_id,
        "role": new_user.role,
        "credentials": [
            {"credential_id": c.credential_id, "type": c.type, "card_number": c.card_number}
            for c in created_creds
        ],
        "sync_report": sync_report
    }


@app.get("/users/search")
async def search_users(
    q: str = Query(default="", max_length=100),
    limit: int = Query(default=20, ge=1, le=100),
    db: Session = Depends(get_db),
):
    q_str = f"%{q.strip()}%"
    db_users = db.query(User).filter(
        (User.user_id.ilike(q_str)) | (User.name.ilike(q_str))
    ).limit(limit).all()
    return [
        {
            "user_id": u.user_id,
            "name": u.name,
            "role": u.role,
            "ref_user_id": u.ref_user_id,
            "credentials": [
                {"type": c.type, "card_number": c.card_number, "status": c.status}
                for c in u.credentials
            ]
        } for u in db_users
    ]


@app.get("/users/{user_id}/credentials")
async def get_user_credentials(user_id: str, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.user_id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return [
        {
            "credential_id": c.credential_id,
            "type": c.type,
            "card_number": c.card_number,
            "status": c.status,
            "created_at": c.created_at.isoformat() if c.created_at else None
        } for c in user.credentials
    ]


@app.post("/users/{user_id}/credentials")
async def add_user_credential(user_id: str, cred_in: CredentialCreateInput, db: Session = Depends(get_db)):
    user = db.query(User).filter(User.user_id == user_id).first()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    if cred_in.card_number:
        dup = db.query(Credential).filter(Credential.card_number == cred_in.card_number).first()
        if dup:
            raise HTTPException(status_code=409, detail=f"Card number {cred_in.card_number} already in use")

    cred = Credential(
        credential_id=str(uuid.uuid4()),
        user_id=user_id,
        type=cred_in.type.value,
        card_number=cred_in.card_number,
        face_data=cred_in.face_data,
        status="PENDING"
    )
    db.add(cred)

    # Add sync status for gates
    gates = db.query(Gate).filter(Gate.is_active == True).all()
    for g in gates:
        db.add(GateSyncStatus(
            id=str(uuid.uuid4()),
            credential_id=cred.credential_id,
            gate_id=g.gate_id,
            status="PENDING"
        ))
    _commit_with_boundary(db, "Credential conflict")

    # Sync
    sync_worker = SyncWorker(get_db)
    await sync_worker.sync_user_to_all_gates(user_id)

    return {"status": "success", "credential_id": cred.credential_id}


# ---------------------------------------------------------------------------
# Gate & Terminal Registry
# ---------------------------------------------------------------------------

@app.get("/gates")
async def list_gates(db: Session = Depends(get_db)):
    gates = db.query(Gate).all()
    res = []
    for g in gates:
        synced_count = db.query(GateSyncStatus).filter(
            GateSyncStatus.gate_id == g.gate_id,
            GateSyncStatus.status == "SYNCED"
        ).count()
        pending_count = db.query(GateSyncStatus).filter(
            GateSyncStatus.gate_id == g.gate_id,
            GateSyncStatus.status.in_(["PENDING", "RETRYING", "FAILED"])
        ).count()
        res.append({
            "gate_id": g.gate_id,
            "name": g.name,
            "location": g.location,
            "direction": g.direction,
            "device_ip": g.device_ip,
            "device_port": g.device_port,
            "device_model": g.device_model,
            "device_type": g.device_type,
            "is_active": g.is_active,
            "synced_credentials": synced_count,
            "pending_credentials": pending_count
        })
    return res


@app.post("/gates")
async def register_gate(gate_in: GateRegisterInput, db: Session = Depends(get_db)):
    if db.query(Gate).filter(Gate.gate_id == gate_in.gate_id).first():
        raise HTTPException(status_code=400, detail="Gate ID already exists")

    gate = Gate(
        gate_id=gate_in.gate_id,
        name=gate_in.name,
        location=gate_in.location,
        direction=gate_in.direction.value,
        device_ip=gate_in.device_ip,
        device_port=gate_in.device_port,
        device_model=gate_in.device_model,
        device_type=gate_in.device_type,
        is_active=gate_in.is_active
    )
    db.add(gate)
    _commit_with_boundary(db, "Gate ID already exists")
    return {"status": "success", "gate_id": gate.gate_id}


@app.post("/gates/{gate_id}/sync")
async def trigger_gate_resync(gate_id: str, db: Session = Depends(get_db)):
    gate = db.query(Gate).filter(Gate.gate_id == gate_id).first()
    if not gate:
        raise HTTPException(status_code=404, detail="Gate not found")

    sync_worker = SyncWorker(get_db)
    # Mark all credentials for this gate as PENDING and sync
    db.query(GateSyncStatus).filter(GateSyncStatus.gate_id == gate_id).update({"status": "PENDING"})
    _commit_with_boundary(db, "Gate sync status update conflict")

    report = await sync_worker.retry_failed_syncs()
    return {"status": "sync_triggered", "gate_id": gate_id, "report": report}


# ---------------------------------------------------------------------------
# Sync Engine Management Endpoints
# ---------------------------------------------------------------------------

@app.get("/sync/status")
async def get_sync_status(db: Session = Depends(get_db)):
    total_syncs = db.query(GateSyncStatus).count()
    synced = db.query(GateSyncStatus).filter(GateSyncStatus.status == "SYNCED").count()
    pending = db.query(GateSyncStatus).filter(GateSyncStatus.status == "PENDING").count()
    retrying = db.query(GateSyncStatus).filter(GateSyncStatus.status == "RETRYING").count()
    failed = db.query(GateSyncStatus).filter(GateSyncStatus.status == "FAILED").count()

    recent_failures = db.query(GateSyncStatus).filter(
        GateSyncStatus.status.in_(["RETRYING", "FAILED"])
    ).limit(10).all()

    return {
        "summary": {
            "total_records": total_syncs,
            "synced": synced,
            "pending": pending,
            "retrying": retrying,
            "failed": failed,
            "sync_health": f"{(synced / max(total_syncs, 1)) * 100:.1f}%"
        },
        "recent_issues": [
            {
                "gate_id": f.gate_id,
                "credential_id": f.credential_id,
                "retry_count": f.retry_count,
                "last_error": f.last_error
            } for f in recent_failures
        ]
    }


@app.post("/sync/retry")
async def trigger_sync_retry():
    sync_worker = SyncWorker(get_db)
    report = await sync_worker.retry_failed_syncs()
    return {"status": "completed", "report": report}


# ---------------------------------------------------------------------------
# Settings & Overrides
# ---------------------------------------------------------------------------

@app.get("/settings")
async def get_settings():
    return SYSTEM_SETTINGS


@app.post("/settings")
async def update_settings(new_settings: SettingsUpdateInput, db: Session = Depends(get_db)):
    global SYSTEM_SETTINGS
    update_data = new_settings.model_dump(exclude_none=True)
    for key, value in update_data.items():
        db_setting = db.query(Setting).filter(Setting.key == key).first()
        if db_setting:
            db_setting.value = str(value)
        else:
            db.add(Setting(key=key, value=str(value)))
    _commit_with_boundary(db, "Settings update conflict")
    SYSTEM_SETTINGS.update(update_data)
    return dict(SYSTEM_SETTINGS)


@app.post("/manual/override", response_model=ControllerEvent)
async def manual_override(payload: ManualOverrideInput, db: Session = Depends(get_db)):
    reason_text = payload.reason
    event = process_access_request(db, "S100", Method.MANUAL, "manual_console_01", bypass_cache=True)
    if event:
        event.reason = reason_text
        db_event = db.query(Event).filter(Event.trace_id == event.trace_id).first()
        if db_event:
            db_event.reason = reason_text
            _commit_with_boundary(db, "Manual override update conflict")
        await broadcast_event(event)
    return event


@app.get("/system/devices")
async def get_system_devices(db: Session = Depends(get_db)):
    gates = db.query(Gate).all()
    devices = [
        {"name": "HIAS Controller Core", "status": "Healthy", "uptime": "99.98%", "latency": "2ms", "type": "software"},
        {"name": "Central SQLite/PostgreSQL Database", "status": "Healthy", "uptime": "100%", "latency": "3ms", "type": "software"},
        {"name": "Relay Control Unit", "status": "Healthy" if GPIO_ENABLED else "Simulated", "uptime": "99.90%", "latency": "1ms", "type": "hardware"}
    ]
    for g in gates:
        devices.append({
            "name": f"{g.name} ({g.device_model})",
            "status": "Online" if g.is_active else "Offline",
            "uptime": "99.95%",
            "latency": "8ms" if g.device_type == "COSEC" else "1ms",
            "type": "hardware"
        })
    return devices


@app.get("/review/queue")
async def get_review_queue():
    return list(REVIEW_QUEUE.values())


@app.post("/review/action")
async def process_review_action(data: ReviewAction, db: Session = Depends(get_db)):
    if data.trace_id not in REVIEW_QUEUE:
        raise HTTPException(status_code=404, detail="Event not found in queue")
    event = REVIEW_QUEUE.pop(data.trace_id)
    if data.action == "confirm":
        event.decision = Decision.ALLOW
        open_gate(event.trace_id, event.user_id, event.device_id)
    else:
        event.decision = Decision.DENY

    db_event = db.query(Event).filter(Event.trace_id == event.trace_id).first()
    if db_event:
        db_event.decision = event.decision
        db_event.reason = str(event.reason)
        _commit_with_boundary(db, "Review event update conflict")
    else:
        db_event = Event(
            trace_id=event.trace_id,
            user_id=event.user_id,
            name=event.name,
            direction=event.direction,
            method=event.method,
            decision=event.decision,
            reason=str(event.reason),
            device_id=event.device_id,
            timestamp=_safe_parse_timestamp(event.timestamp)
        )
        db.add(db_event)
        _commit_with_boundary(db, "Review event creation conflict")

    await broadcast_event(event)
    return {"status": "success", "decision": event.decision}


@app.post("/simulate/review")
async def simulate_review_event(db: Session = Depends(get_db)):
    event = process_access_request(db, "S002", Method.FACE, "cam_01")
    if event:
        event.decision = Decision.REVIEW
        event.reason = Reason.UNKNOWN
        REVIEW_QUEUE[event.trace_id] = event
        await broadcast_event(event)
    return event


@app.get("/reports/stats")
async def get_report_stats(db: Session = Depends(get_db)):
    from collections import Counter
    db_events = db.query(Event).all()
    hours = [e.timestamp.hour for e in db_events if e.timestamp]
    hour_counts = Counter(hours)
    decisions = Counter([e.decision for e in db_events])
    methods = Counter([e.method for e in db_events])
    return {
        "hourly_distribution": [hour_counts.get(i, 0) for i in range(24)],
        "decision_split": {
            "allowed": decisions.get(Decision.ALLOW, 0),
            "denied": decisions.get(Decision.DENY, 0)
        },
        "method_split": {
            "rfid": methods.get(Method.RFID, 0),
            "face": methods.get(Method.FACE, 0),
            "manual": methods.get(Method.MANUAL, 0)
        }
    }


@app.get("/reports/export")
async def export_logs_csv(db: Session = Depends(get_db)):
    import io, csv
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Timestamp", "User ID", "Name", "Method", "Decision", "Reason", "Device ID"])
    db_events = db.query(Event).order_by(Event.timestamp.desc()).all()
    for e in db_events:
        writer.writerow([e.timestamp, e.user_id, e.name, e.method, e.decision, e.reason, e.device_id])
    output.seek(0)
    return StreamingResponse(
        output,
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=hias_access_logs.csv"}
    )


@app.get("/alerts")
async def get_alerts(
    limit: int = Query(default=20, ge=1, le=200),
    db: Session = Depends(get_db),
):
    alerts = []
    db_events = db.query(Event).order_by(Event.timestamp.desc()).limit(limit).all()
    for event in db_events:
        if event.decision == Decision.DENY:
            alerts.append({
                "id": event.trace_id,
                "type": "Security",
                "message": f"Unauthorized Access Attempt: {event.name} ({event.user_id})",
                "severity": "High",
                "timestamp": event.timestamp.isoformat() if event.timestamp else datetime.now().isoformat()
            })
        elif event.method == Method.MANUAL:
            alerts.append({
                "id": event.trace_id,
                "type": "System",
                "message": f"Manual Override Triggered at {event.device_id}",
                "severity": "Medium",
                "timestamp": event.timestamp.isoformat() if event.timestamp else datetime.now().isoformat()
            })
    if not GPIO_ENABLED:
        alerts.append({
            "id": "h-001",
            "type": "Hardware",
            "message": "GPIO Not Detected: Simulated Mode",
            "severity": "Low",
            "timestamp": datetime.now().isoformat()
        })
    return sorted(alerts, key=lambda x: x["timestamp"], reverse=True)


@app.post("/alerts/clear")
async def clear_alerts(db: Session = Depends(get_db)):
    db.query(Event).delete()
    _commit_with_boundary(db, "Failed clearing alerts")
    return {"status": "success"}


@app.get("/stats/summary")
async def get_stats_summary(db: Session = Depends(get_db)):
    total = db.query(Event).count()
    granted = db.query(Event).filter(Event.decision == Decision.ALLOW).count()
    denied = total - granted
    overrides = db.query(Event).filter(Event.method == Method.MANUAL).count()
    return {"total": total, "granted": granted, "denied": denied, "overrides": overrides}


# Camera Intelligence Integration - Audit Only

@app.post("/integrations/camera-intelligence/event")
async def camera_intelligence_event(
    payload: CameraIntelligenceEvent, db: Session = Depends(get_db)
):
    """
    Receive a final event from the Camera Intelligence service.

    Audit-only mode: The event is persisted to the Storage Service as a REVIEW record.
    The mapped HIAS user is verified against local SQLite, but the camera event itself
    is persisted only in the Storage Service (no local SQLite event duplicate).
    No call to process_access_request() or open_gate() is made.
    """
    # 1. Check if integration is enabled
    if not camera_intelligence.CAMERA_INTELLIGENCE_ENABLED:
        raise HTTPException(
            status_code=403,
            detail="Camera Intelligence integration is disabled",
        )

    # 2. Validate and map camera student_id to canonical HIAS user_id.
    is_valid, hias_user_id, error = (
        camera_intelligence.validate_and_map_event(payload)
    )
    if not is_valid:
        raise HTTPException(status_code=422, detail=error)

    # 3. Verify that the mapped HIAS user exists.
    db_user = (
        db.query(User)
        .filter(User.user_id == hias_user_id)
        .first()
    )
    if not db_user:
        raise HTTPException(
            status_code=422,
            detail=f"Mapped HIAS user '{hias_user_id}' does not exist",
        )
    user_name = db_user.name

    # 4. Construct the canonical Storage Service payload.
    # Preserve the original student_id; do not replace it with user_id.
    storage_event = {
        "trace_id": payload.trace_id,
        "timestamp": payload.timestamp,
        "student_id": payload.student_id,
        "event": payload.event.value,
        "confidence": payload.confidence,
        "status": "REVIEW",
        "source_service": payload.source_service.value,
        "metadata": {
            "mapped_hias_user_id": hias_user_id,
            "audit_only": True,
        },
    }

    storage_url = os.getenv(
        "STORAGE_SERVICE_URL",
        "http://127.0.0.1:8005",
    ).rstrip("/")

    try:
        timeout = _safe_storage_timeout()
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(
                f"{storage_url}/store-event",
                json=storage_event,
            )
    except httpx.TimeoutException:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "Storage Service timeout",
                "trace_id": payload.trace_id,
            },
        )
    except httpx.RequestError:
        raise HTTPException(
            status_code=503,
            detail={
                "error": "Storage Service unavailable",
                "trace_id": payload.trace_id,
                "reason": "Upstream storage service unreachable",
            },
        )

    if response.status_code >= 400:
        raise HTTPException(
            status_code=502,
            detail={
                "error": "Storage Service HTTP error",
                "status_code": response.status_code,
                "trace_id": payload.trace_id,
            },
        )

    try:
        storage_data = response.json()
    except Exception:
        raise HTTPException(
            status_code=502,
            detail={
                "error": "Storage Service returned invalid JSON",
                "trace_id": payload.trace_id,
            },
        )

    storage_status = storage_data.get("status")
    if storage_status != "ACCEPTED":
        reason = str(storage_data.get("reason", ""))
        if "duplicate" in reason.lower() or "already exists" in reason.lower():
            raise HTTPException(
                status_code=409,
                detail=f"Duplicate camera trace_id: {payload.trace_id}",
            )
        raise HTTPException(
            status_code=502,
            detail={
                "error": "Storage Service rejected event",
                "trace_id": payload.trace_id,
                "reason": reason,
            },
        )

    # 5. Broadcast audit event to SSE clients only upon successful persistence
    direction = Direction.IN if payload.event == CameraEventType.ENTRY else Direction.OUT
    audit_event = ControllerEvent(
        trace_id=payload.trace_id,
        user_id=hias_user_id,
        name=f"[CAM-AUDIT] {user_name}",
        direction=direction,
        method=Method.FACE,
        decision=Decision.REVIEW,
        reason=Reason.VALID,
        device_id="camera-intelligence",
        timestamp=payload.timestamp,
    )
    await broadcast_event(audit_event)

    return {
        "status": "AUDIT_RECORDED",
        "trace_id": payload.trace_id,
        "mapped_user_id": hias_user_id,
        "decision": "REVIEW",
        "storage_result": storage_data,
        "note": "Audit-only mode: no physical access granted",
    }


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", 8000)))
