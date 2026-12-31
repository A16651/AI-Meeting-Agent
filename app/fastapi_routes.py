"""
app/fastapi_routes.py
---------------------
All HTTP API endpoints for the AI Meeting Agent.

Fixes applied
─────────────
- ``update_task_status_route``: replaced ``payload: dict`` (which FastAPI
  cannot deserialise from a JSON body) with a proper Pydantic BaseModel.
  The old signature caused a 422 Unprocessable Entity on every "Mark
  Complete" click.
- Upload route: added retry logic for transient database connection errors
  (ConnectionResetError 104 from asyncpg inside Docker). The first-time
  upload now retries the save_meeting() call up to 3 times with exponential
  back-off before returning an error to the client.
- Idempotency: if a hash-matched meeting is still in PROCESSING/PENDING it
  is re-queued to RabbitMQ (handles cases where the original publish failed).
- All write sessions use ``async with session.begin()`` for atomicity.
"""

import asyncio
import hashlib
import logging
import secrets
import uuid
from typing import List, Optional

import bcrypt
import jwt
from fastapi import APIRouter, File, HTTPException, Query, Response, UploadFile, status
from fastapi.responses import RedirectResponse, HTMLResponse
from pydantic import BaseModel, Field, model_validator
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from app.database_session import async_session_factory
from app.database_service import (
    add_meeting_team_association,
    delete_meeting,
    delete_task,
    delete_tasks_bulk,
    get_all_meetings,
    get_all_risks,
    get_all_tasks,
    get_meeting_by_id,
    get_meeting_id_by_hash,
    save_meeting,
    update_task_status,
    get_user_google_status,
    get_user_google_refresh_token,
    update_user_google_connection,
    save_google_meeting,
    get_google_meeting_by_id,
    update_google_meeting_status,
    get_active_google_meetings,
)
from app.google_calendar_service import GoogleCalendarService, CLIENT_ID as GOOGLE_CLIENT_ID
from google.oauth2 import id_token
from google.auth.transport import requests as auth_requests
import os
import zoneinfo
import re
import datetime
from app.llm_service import extract_meeting_data
from app.query_service import process_natural_language_query
from app.schema import QueryRequest
from app.utils.hasher import generate_file_hash
from app.utils.rabbitmq import publish_to_processing_queue
from app.utils.text_parser import extract_text

logger = logging.getLogger(__name__)
router = APIRouter()

JWT_SECRET = os.getenv("JWT_SECRET", "dev-meeting-agent-jwt-secret-change-in-production")
JWT_ALGORITHM = "HS256"
TOKEN_ROTATION_HOURS = 24


def _hash_one_time_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _create_long_lived_jwt(
    *,
    user_id: str,
    organization_id: str,
    username: str,
    role: str,
    jti: str,
    issued_at: datetime.datetime,
) -> str:
    payload = {
        "sub": user_id,
        "user_id": user_id,
        "organization_id": organization_id,
        "username": username,
        "role": role,
        "jti": jti,
        "iat": int(issued_at.timestamp()),
        "type": "pocketmate_long_lived",
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def _create_iframe_session_token(
    *,
    user_id: str,
    organization_id: str,
    username: str,
    role: str,
    issued_at: datetime.datetime,
) -> str:
    payload = {
        "sub": user_id,
        "user_id": user_id,
        "organization_id": organization_id,
        "username": username,
        "role": role,
        "jti": str(uuid.uuid4()),
        "iat": int(issued_at.timestamp()),
        "exp": int((issued_at + datetime.timedelta(minutes=15)).timestamp()),
        "type": "iframe_session",
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def _decode_jwt(token: str, verify_exp: bool = True) -> dict:
    try:
        return jwt.decode(
            token,
            JWT_SECRET,
            algorithms=[JWT_ALGORITHM],
            options={"verify_exp": verify_exp},
        )
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token has expired")
    except jwt.InvalidTokenError as exc:
        raise HTTPException(status_code=401, detail=f"Invalid token: {exc}")

# ── Transient DB error types that are safe to retry ──────────────────────────
# asyncpg raises plain ConnectionResetError / OSError when the underlying
# TCP connection is dropped by Docker's NAT.  SQLAlchemy wraps these in
# OperationalError.  We retry these automatically so a first-time upload
# doesn't fail just because of a momentary connection hiccup.
_TRANSIENT_DB_ERRORS = (ConnectionResetError, OSError, OperationalError)


async def _save_meeting_with_retry(
    *,
    title: str,
    file_name: str,
    content_hash: str,
    raw_transcript: str,
    organization_id: str,
    uploaded_by: str,
    team_id: str | None,
    max_retries: int = 3,
    base_delay: float = 0.5,
) -> str:
    """
    Call ``save_meeting()`` with automatic retries on transient connection errors.

    Retries up to *max_retries* times with exponential back-off:
      attempt 1 → immediate
      attempt 2 → 0.5 s delay
      attempt 3 → 1.0 s delay
    After all retries are exhausted the last exception is re-raised.
    """
    last_exc: Exception | None = None
    for attempt in range(1, max_retries + 1):
        try:
            return await save_meeting(
                title=title,
                file_name=file_name,
                content_hash=content_hash,
                raw_transcript=raw_transcript,
                organization_id=organization_id,
                uploaded_by=uploaded_by,
                team_id=team_id,
            )
        except _TRANSIENT_DB_ERRORS as exc:
            last_exc = exc
            if attempt < max_retries:
                delay = base_delay * (attempt)  # 0.5s, 1.0s
                logger.warning(
                    "save_meeting transient error (attempt %d/%d), retrying in %.1fs: %s",
                    attempt, max_retries, delay, exc,
                )
                await asyncio.sleep(delay)
            else:
                logger.error(
                    "save_meeting failed after %d attempts: %s", max_retries, exc, exc_info=True
                )
    raise last_exc  # type: ignore[misc]


# ── File upload ───────────────────────────────────────────────────────────────

@router.post("/upload", summary="Upload meeting transcript files")
async def upload_files(
    response: Response,
    files: List[UploadFile] = File(...),
    organization_id: str = Query(...),
    uploaded_by: str = Query(...),
    team_id: Optional[str] = Query(None),
):
    results = []
    has_new = False

    for file in files:
        content = await file.read()
        content_hash = generate_file_hash(content)

        # Idempotency check — re-use existing meeting if transcript is a duplicate
        existing_id = await get_meeting_id_by_hash(content_hash)
        if existing_id:
            if team_id:
                try:
                    await add_meeting_team_association(existing_id, team_id)
                except Exception as exc:
                    logger.error("Failed to add team association: %s", exc)

            # Check if this meeting is still stuck in PROCESSING/PENDING
            # (e.g. original RabbitMQ publish failed due to a connection reset).
            # If so, re-queue it so the worker can pick it up.
            try:
                existing_meeting = await get_meeting_by_id(existing_id, organization_id)
                stuck_statuses = ("PROCESSING", "PENDING")
                if existing_meeting and existing_meeting.get("status") in stuck_statuses:
                    logger.info(
                        "Meeting %s found with status '%s' — re-queuing for processing.",
                        existing_id, existing_meeting["status"]
                    )
                    await publish_to_processing_queue(existing_id)
                    has_new = True
                    results.append({"filename": file.filename, "status": "accepted", "meeting_id": existing_id})
                    continue
            except Exception as exc:
                logger.warning("Could not check status of existing meeting %s: %s", existing_id, exc)

            results.append({"filename": file.filename, "status": "linked", "meeting_id": existing_id})
            continue

        # Parse raw text from the uploaded file
        try:
            raw_text = extract_text(file.filename, content)
        except ValueError as exc:
            results.append({"filename": file.filename, "status": "error", "reason": str(exc)})
            continue

        # Step 1: Persist meeting + transcript (with automatic retry on transient errors)
        try:
            meeting_id = await _save_meeting_with_retry(
                title=file.filename,
                file_name=file.filename,
                content_hash=content_hash,
                raw_transcript=raw_text,
                organization_id=organization_id,
                uploaded_by=uploaded_by,
                team_id=team_id,
            )
        except Exception as exc:
            logger.error("Failed to save meeting '%s' after retries: %s", file.filename, exc, exc_info=True)
            results.append({
                "filename": file.filename,
                "status": "error",
                "reason": f"Database error: {exc}",
            })
            continue

        # Step 2: Publish to queue (separate try so DB save is not rolled back on queue failure)
        try:
            await publish_to_processing_queue(meeting_id)
        except Exception as exc:
            logger.error(
                "Meeting '%s' saved (id=%s) but failed to publish to queue: %s — "
                "it will remain in PROCESSING until re-uploaded.",
                file.filename, meeting_id, exc, exc_info=True,
            )

        has_new = True
        results.append({"filename": file.filename, "status": "accepted", "meeting_id": meeting_id})

    response.status_code = status.HTTP_202_ACCEPTED if has_new else status.HTTP_200_OK
    return {"results": results}


# ── Meetings ──────────────────────────────────────────────────────────────────

@router.get("/meetings", summary="List all meetings for an organisation")
async def get_meetings(organization_id: str = Query(...)):
    meetings = await get_all_meetings(organization_id)
    return {"meetings": meetings}


@router.get("/meetings/{meeting_id}", summary="Get a single meeting by ID")
async def get_meeting(meeting_id: str, organization_id: str = Query(...)):
    meeting = await get_meeting_by_id(meeting_id, organization_id)
    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found")
    return {"meeting": meeting}


@router.get("/meetings/{meeting_id}/status", summary="Get a meeting's processing status")
async def get_meeting_status(meeting_id: str, organization_id: str = Query(...)):
    meeting = await get_meeting_by_id(meeting_id, organization_id)
    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found")
    return {"status": meeting.get("status", "PENDING")}


# ── Meetings — DELETE ─────────────────────────────────────────────────────────

@router.delete("/meetings/{meeting_id}", summary="Permanently delete a meeting and all its tasks, risks, and summaries")
async def delete_meeting_route(meeting_id: str, organization_id: str = Query(...)):
    """Hard-deletes a meeting and cascades to tasks, risks, and transcripts."""
    meeting = await get_meeting_by_id(meeting_id, organization_id)
    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found")
    try:
        await delete_meeting(meeting_id)
        return {"success": True, "message": "Meeting and all related data permanently deleted"}
    except Exception as exc:
        logger.error("Failed to delete meeting %s: %s", meeting_id, exc, exc_info=True)
        raise HTTPException(status_code=500, detail=str(exc))


# ── Tasks ─────────────────────────────────────────────────────────────────────

@router.get("/tasks", summary="List tasks for an organisation (optionally filtered by meeting)")
async def get_tasks(
    organization_id: str = Query(...),
    meeting_id: Optional[str] = Query(None),
):
    tasks = await get_all_tasks(organization_id, meeting_id)
    return {"tasks": tasks}


class UpdateTaskStatusRequest(BaseModel):
    """Request body for the task-status PATCH endpoint."""
    status: str = Field(..., pattern="^(Open|Closed|In Progress)$", description="New status: 'Open', 'In Progress', or 'Closed'")


@router.put("/tasks/{task_id}/status", summary="Update a task's Open/Closed status")
async def update_task_status_route(task_id: str, payload: UpdateTaskStatusRequest):
    """
    Toggle a task between Open and Closed.

    Previously this accepted ``payload: dict`` which FastAPI cannot parse from
    a JSON body, causing a 422 on every call.  Now uses a typed Pydantic model.
    """
    try:
        await update_task_status(task_id, payload.status)
        return {"status": "success", "message": f"Task status updated to '{payload.status}'"}
    except Exception as exc:
        logger.error("Failed to update task %s: %s", task_id, exc, exc_info=True)
        raise HTTPException(status_code=500, detail=str(exc))


class BulkDeleteTasksRequest(BaseModel):
    """Request body for the bulk-delete tasks endpoint."""
    task_ids: List[str] = Field(..., min_length=1, description="List of task IDs to permanently delete")


@router.delete("/tasks/bulk", summary="Permanently delete multiple completed tasks")
async def delete_tasks_bulk_route(payload: BulkDeleteTasksRequest):
    """Bulk hard-delete tasks by ID list. Returns count of deleted rows."""
    if not payload.task_ids:
        raise HTTPException(status_code=400, detail="task_ids list cannot be empty")
    try:
        deleted_count = await delete_tasks_bulk(payload.task_ids)
        return {
            "success": True,
            "deleted_count": deleted_count,
            "message": f"{deleted_count} task(s) permanently deleted",
        }
    except Exception as exc:
        logger.error("Failed to bulk delete tasks: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail=str(exc))


# ── Risks ─────────────────────────────────────────────────────────────────────

@router.get("/risks", summary="List risks for an organisation (optionally filtered by meeting)")
async def get_risks(
    organization_id: str = Query(...),
    meeting_id: Optional[str] = Query(None),
):
    risks = await get_all_risks(organization_id, meeting_id)
    return {"risks": risks}


# ── Query agent ───────────────────────────────────────────────────────────────

@router.post("/query", summary="Ask a natural-language question about meeting data")
async def query_agent(request: QueryRequest, organization_id: str = Query(...)):
    try:
        result = await process_natural_language_query(request.question, organization_id, request.user_name)
        return result
    except Exception as exc:
        logger.error("Query agent failed: %s", exc, exc_info=True)
        raise HTTPException(status_code=500, detail=str(exc))


# ── Auth & Organisation Management ───────────────────────────────────────────

class CreateOrganizationRequest(BaseModel):
    organization_name: str
    username: str


class OnboardRequest(BaseModel):
    organization_id: str
    username: str
    one_time_token: str


class PocketMateSessionRequest(BaseModel):
    token: str


class AckTokenRequest(BaseModel):
    token: str


class IframeSessionRequest(BaseModel):
    iframe_session_token: Optional[str] = None
    token: Optional[str] = None


class CreateDepartmentRequest(BaseModel):
    name: str


class CreateUserRequest(BaseModel):
    username: str
    name: Optional[str] = None
    email: Optional[str] = None
    role: str = "employee"
    department_id: Optional[str] = None


class UpdateUserDepartmentRequest(BaseModel):
    department_id: str


class LinkMeetingRequest(BaseModel):
    meeting_id: str


# ── Helper: build a user dict from a DB row ───────────────────────────────────

async def _resolve_user_dept(session, user_id) -> str | None:
    """Return the team_id (as str) for a user, or None."""
    res = await session.execute(
        text("SELECT team_id FROM team_members WHERE user_id = :uid LIMIT 1"),
        {"uid": user_id},
    )
    val = res.scalar()
    return str(val) if val else None


def _user_dict(u, dept_id: str | None) -> dict:
    full_name = f"{u.get('f_name') or ''} {u.get('l_name') or ''}".strip()
    display_name = full_name or u.get("username") or u.get("email") or "User"
    return {
        "id": str(u["id"]),
        "username": u.get("username") or display_name,
        "name": display_name,
        "email": u.get("email"),
        "role": u["role"],
        "organizationId": str(u["organization_id"]),
        "departmentId": dept_id,
    }


async def _build_session_payload(session, user_row) -> dict:
    org_id = user_row["organization_id"]
    user_id = user_row["id"]

    res_org = await session.execute(
        text("SELECT name FROM organizations WHERE id = :id"),
        {"id": org_id},
    )
    org_row = res_org.mappings().first()
    org_name = org_row["name"] if org_row else "Unknown Organisation"

    dept_id = await _resolve_user_dept(session, user_id)
    dept_row = None
    if dept_id:
        res_dept = await session.execute(
            text("SELECT id, name, organization_id FROM teams WHERE id = :id"),
            {"id": uuid.UUID(dept_id)},
        )
        dept_row = res_dept.mappings().first()

    res_depts = await session.execute(
        text("SELECT id, name, organization_id FROM teams WHERE organization_id = :oid"),
        {"oid": org_id},
    )
    depts_list = [
        {"id": str(r["id"]), "name": r["name"], "organizationId": str(r["organization_id"])}
        for r in res_depts.mappings().all()
    ]

    res_users = await session.execute(
        text(
            "SELECT id, f_name, l_name, username, email, role, organization_id "
            "FROM users WHERE organization_id = :oid"
        ),
        {"oid": org_id},
    )
    users_list = []
    for u in res_users.mappings().all():
        u_dept = await _resolve_user_dept(session, u["id"])
        users_list.append(_user_dict(u, u_dept))

    return {
        "user": _user_dict(user_row, dept_id),
        "organization": {"id": str(org_id), "name": org_name},
        "department": {
            "id": str(dept_row["id"]),
            "name": dept_row["name"],
            "organizationId": str(dept_row["organization_id"]),
        } if dept_row else None,
        "users": users_list,
        "departments": depts_list,
    }


# ── PocketMate Organization Creation, Onboarding & Crash-Safe JWT Handshake ───

@router.post("/api/auth/create-organization", status_code=201, summary="Create a new organization and initial admin user")
@router.post("/auth/create-organization", status_code=201, include_in_schema=False)
async def create_organization_route(payload: CreateOrganizationRequest):
    org_name = payload.organization_name.strip()
    username = payload.username.strip()
    if not org_name or not username:
        raise HTTPException(status_code=400, detail="organization_name and username are required")

    now = datetime.datetime.now(datetime.timezone.utc)
    org_id = uuid.uuid4()
    dept_id = uuid.uuid4()
    admin_id = uuid.uuid4()
    jti = str(uuid.uuid4())

    token = _create_long_lived_jwt(
        user_id=str(admin_id),
        organization_id=str(org_id),
        username=username,
        role="admin",
        jti=jti,
        issued_at=now,
    )

    async with async_session_factory() as session:
        async with session.begin():
            await session.execute(
                text("INSERT INTO organizations (id, name) VALUES (:id, :name)"),
                {"id": org_id, "name": org_name},
            )
            await session.execute(
                text(
                    "INSERT INTO teams (id, organization_id, name, description) "
                    "VALUES (:id, :oid, :name, :desc)"
                ),
                {
                    "id": dept_id,
                    "oid": org_id,
                    "name": "General",
                    "desc": "Default department",
                },
            )
            await session.execute(
                text(
                    "INSERT INTO users (id, organization_id, f_name, l_name, username, role, current_token_jti, token_created_at) "
                    "VALUES (:id, :oid, :f, '', :username, 'admin'::user_role, :jti, :token_created_at)"
                ),
                {
                    "id": admin_id,
                    "oid": org_id,
                    "f": username,
                    "username": username,
                    "jti": jti,
                    "token_created_at": now,
                },
            )
            await session.execute(
                text("INSERT INTO team_members (team_id, user_id) VALUES (:tid, :uid)"),
                {"tid": dept_id, "uid": admin_id},
            )

    return {
        "organization_id": str(org_id),
        "username": username,
        "token": token,
        "token_created_at": now.isoformat(),
    }


@router.post("/api/auth/onboard", summary="Onboard a user using an admin-generated one-time token")
@router.post("/auth/onboard", include_in_schema=False)
async def onboard_route(payload: OnboardRequest):
    username = payload.username.strip()
    raw_ott = payload.one_time_token.strip()
    if not username or not raw_ott:
        raise HTTPException(status_code=400, detail="organization_id, username, and one_time_token are required")

    try:
        org_uuid = uuid.UUID(payload.organization_id.strip())
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid organization_id format")

    token_hash = _hash_one_time_token(raw_ott)
    now = datetime.datetime.now(datetime.timezone.utc)
    new_jti = str(uuid.uuid4())

    async with async_session_factory() as session:
        async with session.begin():
            res_user = await session.execute(
                text(
                    "SELECT id, organization_id, username, role "
                    "FROM users WHERE organization_id = :oid AND username = :username"
                ),
                {"oid": org_uuid, "username": username},
            )
            user_row = res_user.mappings().first()
            if not user_row:
                raise HTTPException(status_code=401, detail="Invalid organization, username, or one-time token")

            res_ott = await session.execute(
                text(
                    "SELECT id, used FROM one_time_tokens "
                    "WHERE user_id = :uid AND organization_id = :oid AND token_hash = :th "
                    "FOR UPDATE"
                ),
                {"uid": user_row["id"], "oid": org_uuid, "th": token_hash},
            )
            ott_row = res_ott.mappings().first()
            if not ott_row or ott_row["used"]:
                raise HTTPException(status_code=401, detail="Invalid or already used one-time token")

            await session.execute(
                text("UPDATE one_time_tokens SET used = TRUE, used_at = :now WHERE id = :id"),
                {"now": now, "id": ott_row["id"]},
            )

            long_lived_token = _create_long_lived_jwt(
                user_id=str(user_row["id"]),
                organization_id=str(org_uuid),
                username=user_row["username"],
                role=user_row["role"],
                jti=new_jti,
                issued_at=now,
            )

            await session.execute(
                text(
                    "UPDATE users SET current_token_jti = :jti, pending_token_jti = NULL, token_created_at = :now "
                    "WHERE id = :uid"
                ),
                {"jti": new_jti, "now": now, "uid": user_row["id"]},
            )

    return {
        "organization_id": str(org_uuid),
        "username": username,
        "token": long_lived_token,
        "token_created_at": now.isoformat(),
    }


@router.post("/api/auth/pocketmate-session", summary="Verify PocketMate JWT with crash-safe 24-hour rotation")
@router.post("/auth/pocketmate-session", include_in_schema=False)
async def pocketmate_session_route(payload: PocketMateSessionRequest):
    claims = _decode_jwt(payload.token, verify_exp=False)
    jti = claims.get("jti")
    user_id_str = claims.get("user_id") or claims.get("sub")
    if not jti or not user_id_str:
        raise HTTPException(status_code=401, detail="Invalid token claims")

    try:
        user_uuid = uuid.UUID(user_id_str)
    except ValueError:
        raise HTTPException(status_code=401, detail="Invalid user_id in token")

    now = datetime.datetime.now(datetime.timezone.utc)

    async with async_session_factory() as session:
        async with session.begin():
            res = await session.execute(
                text(
                    "SELECT id, organization_id, username, f_name, role, "
                    "current_token_jti, pending_token_jti, token_created_at "
                    "FROM users WHERE id = :uid FOR UPDATE"
                ),
                {"uid": user_uuid},
            )
            user_row = res.mappings().first()
            if not user_row:
                raise HTTPException(status_code=401, detail="User not found")

            username = user_row["username"] or user_row["f_name"] or ""
            org_id_str = str(user_row["organization_id"])
            role = user_row["role"]

            # Crash-safe verification
            if user_row["pending_token_jti"] and jti == user_row["pending_token_jti"]:
                # Previous ACK was lost; promote pending -> current
                await session.execute(
                    text(
                        "UPDATE users SET current_token_jti = :jti, pending_token_jti = NULL, token_created_at = :now "
                        "WHERE id = :uid"
                    ),
                    {"jti": jti, "now": now, "uid": user_uuid},
                )
                effective_created_at = now
            elif user_row["current_token_jti"] and jti == user_row["current_token_jti"]:
                effective_created_at = user_row["token_created_at"]
            else:
                raise HTTPException(status_code=401, detail="Token is revoked or unrecognized")

            if effective_created_at is not None and effective_created_at.tzinfo is None:
                effective_created_at = effective_created_at.replace(tzinfo=datetime.timezone.utc)

            needs_rotation = (
                effective_created_at is None
                or (now - effective_created_at) >= datetime.timedelta(hours=TOKEN_ROTATION_HOURS)
            )

            iframe_session_token = _create_iframe_session_token(
                user_id=str(user_uuid),
                organization_id=org_id_str,
                username=username,
                role=role,
                issued_at=now,
            )

            if needs_rotation:
                new_jti = str(uuid.uuid4())
                new_token = _create_long_lived_jwt(
                    user_id=str(user_uuid),
                    organization_id=org_id_str,
                    username=username,
                    role=role,
                    jti=new_jti,
                    issued_at=now,
                )
                # Store only in pending_token_jti until ACK arrives
                await session.execute(
                    text("UPDATE users SET pending_token_jti = :new_jti WHERE id = :uid"),
                    {"new_jti": new_jti, "uid": user_uuid},
                )
                return {
                    "valid": True,
                    "rotated": True,
                    "new_token": new_token,
                    "token_created_at": now.isoformat(),
                    "iframe_session_token": iframe_session_token,
                }

            return {
                "valid": True,
                "rotated": False,
                "iframe_session_token": iframe_session_token,
            }


@router.post("/api/auth/ack-token", summary="Acknowledge a rotated PocketMate JWT token")
@router.post("/auth/ack-token", include_in_schema=False)
async def ack_token_route(payload: AckTokenRequest):
    claims = _decode_jwt(payload.token, verify_exp=False)
    jti = claims.get("jti")
    user_id_str = claims.get("user_id") or claims.get("sub")
    if not jti or not user_id_str:
        raise HTTPException(status_code=401, detail="Invalid token claims")

    try:
        user_uuid = uuid.UUID(user_id_str)
    except ValueError:
        raise HTTPException(status_code=401, detail="Invalid user_id in token")

    now = datetime.datetime.now(datetime.timezone.utc)

    async with async_session_factory() as session:
        async with session.begin():
            res = await session.execute(
                text("SELECT pending_token_jti FROM users WHERE id = :uid FOR UPDATE"),
                {"uid": user_uuid},
            )
            user_row = res.mappings().first()
            if not user_row or not user_row["pending_token_jti"] or jti != user_row["pending_token_jti"]:
                raise HTTPException(status_code=401, detail="Pending token mismatch")

            await session.execute(
                text(
                    "UPDATE users SET current_token_jti = :jti, pending_token_jti = NULL, token_created_at = :now "
                    "WHERE id = :uid"
                ),
                {"jti": jti, "now": now, "uid": user_uuid},
            )

    return {"acknowledged": True}


@router.post("/api/auth/iframe-session", summary="Exchange an iframe_session_token for full frontend session data")
@router.post("/auth/iframe-session", include_in_schema=False)
async def iframe_session_route(payload: IframeSessionRequest):
    raw_token = payload.iframe_session_token or payload.token
    if not raw_token:
        raise HTTPException(status_code=400, detail="iframe_session_token is required")

    # Peek unverified or decode with exp check; long-lived tokens have no exp so verify_exp=True still passes
    claims = _decode_jwt(raw_token, verify_exp=True)
    user_id_str = claims.get("user_id") or claims.get("sub")
    if not user_id_str:
        raise HTTPException(status_code=401, detail="Invalid token claims")

    try:
        user_uuid = uuid.UUID(user_id_str)
    except ValueError:
        raise HTTPException(status_code=401, detail="Invalid user_id in token")

    async with async_session_factory() as session:
        res = await session.execute(
            text(
                "SELECT id, f_name, l_name, username, email, role, organization_id, "
                "current_token_jti, pending_token_jti "
                "FROM users WHERE id = :uid"
            ),
            {"uid": user_uuid},
        )
        user_row = res.mappings().first()
        if not user_row:
            raise HTTPException(status_code=401, detail="User not found")

        if claims.get("type") == "pocketmate_long_lived":
            jti = claims.get("jti")
            if jti not in (user_row["current_token_jti"], user_row["pending_token_jti"]):
                raise HTTPException(status_code=401, detail="Token is revoked or unrecognized")

        return await _build_session_payload(session, user_row)


# ── Departments ───────────────────────────────────────────────────────────────

@router.post("/departments", summary="Create a new department (team) in an organisation")
async def create_department_route(
    payload: CreateDepartmentRequest,
    organization_id: str = Query(...),
):
    async with async_session_factory() as session:
        async with session.begin():
            dept_id = uuid.uuid4()
            await session.execute(
                text(
                    "INSERT INTO teams (id, organization_id, name, description) "
                    "VALUES (:id, :oid, :name, '')"
                ),
                {"id": dept_id, "oid": uuid.UUID(organization_id), "name": payload.name},
            )
    return {"id": str(dept_id), "name": payload.name, "organizationId": organization_id}


@router.post("/departments/{dept_id}/meetings", summary="Link a meeting to a department")
async def link_meeting_to_department_route(dept_id: str, payload: LinkMeetingRequest):
    async with async_session_factory() as session:
        async with session.begin():
            await session.execute(
                text(
                    "INSERT INTO meeting_teams (meeting_id, team_id) "
                    "VALUES (:mid, :tid) ON CONFLICT DO NOTHING"
                ),
                {"mid": uuid.UUID(payload.meeting_id), "tid": uuid.UUID(dept_id)},
            )
    return {"status": "success"}


@router.get("/departments/{dept_id}/meetings", summary="List meeting IDs linked to a department")
async def get_department_meetings_route(dept_id: str):
    async with async_session_factory() as session:
        res = await session.execute(
            text("SELECT meeting_id FROM meeting_teams WHERE team_id = :tid"),
            {"tid": uuid.UUID(dept_id)},
        )
        meeting_ids = [str(row[0]) for row in res.all()]
    return {"meeting_ids": meeting_ids}


# ── Users ─────────────────────────────────────────────────────────────────────

@router.post("/users", summary="Create a new user in an organisation with a one-time onboarding token")
async def create_user_route(
    payload: CreateUserRequest,
    organization_id: str = Query(...),
):
    username = payload.username.strip()
    if not username:
        raise HTTPException(status_code=400, detail="Username is required")

    org_uuid = uuid.UUID(organization_id)
    email = payload.email.strip() if payload.email and payload.email.strip() else None
    display_name = payload.name.strip() if payload.name and payload.name.strip() else username
    name_parts = display_name.split(None, 1)
    f_name = name_parts[0] if name_parts else username
    l_name = name_parts[1] if len(name_parts) > 1 else ""
    db_role = "admin" if payload.role == "admin" else "employee"

    raw_ott = secrets.token_urlsafe(32)
    ott_hash = _hash_one_time_token(raw_ott)

    async with async_session_factory() as session:
        async with session.begin():
            res_u = await session.execute(
                text(
                    "SELECT 1 FROM users WHERE organization_id = :oid AND username = :username LIMIT 1"
                ),
                {"oid": org_uuid, "username": username},
            )
            if res_u.scalar():
                raise HTTPException(status_code=400, detail="A user with this username already exists in the organization")

            if email:
                res_e = await session.execute(
                    text("SELECT 1 FROM users WHERE email = :email LIMIT 1"),
                    {"email": email},
                )
                if res_e.scalar():
                    raise HTTPException(status_code=400, detail="A user with this email already exists")

            user_id = uuid.uuid4()
            await session.execute(
                text(
                    "INSERT INTO users (id, organization_id, f_name, l_name, username, email, role) "
                    "VALUES (:id, :oid, :f, :l, :username, :email, CAST(:role AS user_role))"
                ),
                {
                    "id": user_id,
                    "oid": org_uuid,
                    "f": f_name,
                    "l": l_name,
                    "username": username,
                    "email": email,
                    "role": db_role,
                },
            )

            await session.execute(
                text(
                    "INSERT INTO one_time_tokens (user_id, organization_id, token_hash, used) "
                    "VALUES (:uid, :oid, :th, FALSE)"
                ),
                {"uid": user_id, "oid": org_uuid, "th": ott_hash},
            )

            assigned_dept_id = payload.department_id
            if not assigned_dept_id:
                res_dept = await session.execute(
                    text("SELECT id FROM teams WHERE organization_id = :oid LIMIT 1"),
                    {"oid": org_uuid},
                )
                first_dept = res_dept.scalar()
                assigned_dept_id = str(first_dept) if first_dept else None

            if assigned_dept_id:
                await session.execute(
                    text("INSERT INTO team_members (team_id, user_id) VALUES (:tid, :uid)"),
                    {"tid": uuid.UUID(assigned_dept_id), "uid": user_id},
                )

    return {
        "id": str(user_id),
        "username": username,
        "name": display_name,
        "email": email,
        "role": db_role,
        "organizationId": organization_id,
        "organization_id": organization_id,
        "departmentId": assigned_dept_id,
        "one_time_token": raw_ott,
    }


@router.put("/users/{user_id}/department", summary="Move a user to a different department")
async def update_user_department_route(user_id: str, payload: UpdateUserDepartmentRequest):
    async with async_session_factory() as session:
        async with session.begin():
            await session.execute(
                text("DELETE FROM team_members WHERE user_id = :uid"),
                {"uid": uuid.UUID(user_id)},
            )
            await session.execute(
                text("INSERT INTO team_members (team_id, user_id) VALUES (:tid, :uid)"),
                {"tid": uuid.UUID(payload.department_id), "uid": uuid.UUID(user_id)},
            )
    return {"status": "success"}


class DeleteRequest(BaseModel):
    admin_user_id: Optional[str] = None
    admin_email: Optional[str] = None
    password: Optional[str] = None


async def _verify_admin_for_delete(session, payload: DeleteRequest):
    if payload.admin_user_id:
        res_admin = await session.execute(
            text("SELECT id, role, organization_id FROM users WHERE id = :id"),
            {"id": uuid.UUID(payload.admin_user_id)},
        )
        admin = res_admin.mappings().first()
        if not admin or admin["role"] != "admin":
            raise HTTPException(status_code=403, detail="Unauthorized: Only admins can perform this action")
        return admin

    if payload.admin_email and payload.password:
        res_admin = await session.execute(
            text("SELECT id, password_hash, role, organization_id FROM users WHERE email = :email"),
            {"email": payload.admin_email},
        )
        admin = res_admin.mappings().first()
        if not admin or admin["role"] != "admin":
            raise HTTPException(status_code=403, detail="Unauthorized: Only admins can perform this action")
        try:
            valid = bool(admin["password_hash"]) and bcrypt.checkpw(
                payload.password.encode("utf-8"),
                admin["password_hash"].encode("utf-8"),
            )
        except ValueError:
            valid = admin["password_hash"] == payload.password
        if not valid:
            raise HTTPException(status_code=400, detail="Invalid admin password")
        return admin

    raise HTTPException(status_code=403, detail="Admin authorization required")


@router.delete("/users/{user_id}", summary="Delete an employee user")
async def delete_user_route(user_id: str, payload: DeleteRequest):
    async with async_session_factory() as session:
        admin = await _verify_admin_for_delete(session, payload)

        # 2. Check target user
        user_uuid = uuid.UUID(user_id) if isinstance(user_id, str) else user_id
        res_user = await session.execute(
            text("SELECT organization_id FROM users WHERE id = :id"),
            {"id": user_uuid},
        )
        target_user = res_user.mappings().first()
        if not target_user:
            raise HTTPException(status_code=404, detail="User not found")
        if target_user["organization_id"] != admin["organization_id"]:
            raise HTTPException(status_code=403, detail="Unauthorized to delete users in other organizations")

        # 3. Handle ON DELETE RESTRICT on meetings (re-assign uploaded meetings to admin)
        await session.execute(
            text("UPDATE meetings SET uploaded_by = :admin_id WHERE uploaded_by = :user_id"),
            {"admin_id": admin["id"], "user_id": user_uuid},
        )
        # Delete user
        await session.execute(
            text("DELETE FROM users WHERE id = :id"),
            {"id": user_uuid},
        )
        await session.commit()

    return {"status": "success"}


@router.delete("/departments/{dept_id}", summary="Delete a department")
async def delete_department_route(dept_id: str, payload: DeleteRequest):
    async with async_session_factory() as session:
        admin = await _verify_admin_for_delete(session, payload)

        # 2. Check target department (team)
        dept_uuid = uuid.UUID(dept_id) if isinstance(dept_id, str) else dept_id
        res_dept = await session.execute(
            text("SELECT organization_id FROM teams WHERE id = :id"),
            {"id": dept_uuid},
        )
        target_dept = res_dept.mappings().first()
        if not target_dept:
            raise HTTPException(status_code=404, detail="Department not found")
        if target_dept["organization_id"] != admin["organization_id"]:
            raise HTTPException(status_code=403, detail="Unauthorized to delete departments in other organizations")

        # 3. Delete department
        await session.execute(
            text("DELETE FROM teams WHERE id = :id"),
            {"id": dept_uuid},
        )
        await session.commit()

    return {"status": "success"}


# ── Google Meet Integration Endpoints ─────────────────────────────────────────

class CreateGoogleMeetingRequest(BaseModel):
    title: str = Field(..., description="Meeting title")
    description: Optional[str] = Field(None, description="Meeting description")
    start: str = Field(..., description="ISO 8601 start time")
    end: str = Field(..., description="ISO 8601 end time")
    timezone: str = Field(..., description="IANA timezone name")
    attendees: List[str] = Field(..., description="List of attendee email addresses")

    @model_validator(mode="after")
    def validate_inputs(self):
        try:
            zoneinfo.ZoneInfo(self.timezone)
        except Exception:
            raise ValueError("Invalid timezone database identifier")

        try:
            start_dt = datetime.datetime.fromisoformat(self.start)
        except Exception:
            raise ValueError("Invalid start date/time format. Use ISO 8601")
        try:
            end_dt = datetime.datetime.fromisoformat(self.end)
        except Exception:
            raise ValueError("Invalid end date/time format. Use ISO 8601")

        if end_dt <= start_dt:
            raise ValueError("End date/time must be strictly after start date/time")

        if not self.attendees:
            raise ValueError("At least one attendee is required")

        email_regex = r"^[^@]+@[^@]+\.[^@]+$"
        cleaned_emails = []
        for email in self.attendees:
            email = email.strip()
            if not email:
                continue
            if not re.match(email_regex, email):
                raise ValueError(f"Invalid email address: {email}")
            cleaned_emails.append(email)

        unique_emails = list(dict.fromkeys(cleaned_emails))
        if len(unique_emails) < 1:
            raise ValueError("At least one valid unique attendee is required")

        self.attendees = unique_emails
        return self


@router.get("/auth/google/login", summary="Start Google OAuth Connect flow")
async def google_login(user_id: str = Query(...)):
    status_dict = await get_user_google_status(user_id)
    if status_dict.get("connected"):
        return RedirectResponse("http://localhost:3000/")

    auth_url = GoogleCalendarService.get_authorization_url(user_id)
    return RedirectResponse(auth_url)


@router.get("/auth/google/callback", summary="Receive Google OAuth authorization code")
async def google_callback(code: str = Query(...), state: str = Query(...)):
    try:
        tokens = GoogleCalendarService.exchange_code(code)
        refresh_token = tokens.get("refresh_token")
        id_token_jwt = tokens.get("id_token")

        id_info = id_token.verify_oauth2_token(
            id_token_jwt,
            auth_requests.Request(),
            GOOGLE_CLIENT_ID
        )
        google_email = id_info.get("email")

        # Save the tokens
        await update_user_google_connection(
            user_id=state,
            refresh_token=refresh_token,
            email=google_email
        )

        html_content = """
        <!DOCTYPE html>
        <html>
        <head>
            <title>Google Connection Successful</title>
            <style>
                body {
                    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
                    display: flex;
                    align-items: center;
                    justify-content: center;
                    height: 100vh;
                    margin: 0;
                    background-color: #0f0f13;
                    color: #f3f4f6;
                    text-align: center;
                }
                .card {
                    background: #181823;
                    border: 1px solid #2a2b3d;
                    padding: 40px;
                    border-radius: 16px;
                    box-shadow: 0 4px 20px rgba(0,0,0,0.3);
                }
                h1 { color: #22c55e; margin-bottom: 8px; }
                p { color: #9ca3af; font-size: 14px; }
            </style>
        </head>
        <body>
            <div class="card">
                <h1>Connection Successful!</h1>
                <p>Google Calendar has been successfully connected.</p>
                <p>This window will close automatically.</p>
            </div>
            <script>
                try {
                    if (window.opener) {
                        window.opener.postMessage("google-connected", "*");
                    }
                } catch (e) {
                    console.error("Failed to post message", e);
                }
                setTimeout(function() {
                    window.close();
                }, 1500);
            </script>
        </body>
        </html>
        """
        return HTMLResponse(content=html_content)
    except Exception as exc:
        logger.error("Google OAuth callback failed: %s", exc)
        raise HTTPException(status_code=400, detail=f"OAuth callback failed: {exc}")


@router.get("/google/status", summary="Check connection status with Google")
async def google_status(user_id: str = Query(...)):
    status_dict = await get_user_google_status(user_id)
    return status_dict


@router.post("/meetings/google", summary="Schedule a Google Meet meeting")
async def create_google_meeting_route(
    payload: CreateGoogleMeetingRequest,
    user_id: str = Query(...),
    organization_id: str = Query(...)
):
    refresh_token = await get_user_google_refresh_token(user_id)
    if not refresh_token:
        raise HTTPException(
            status_code=400,
            detail="Google account not connected. Please complete Google OAuth authorization."
        )

    try:
        # Schedule via Calendar Service
        created = GoogleCalendarService.create_meeting(
            refresh_token=refresh_token,
            title=payload.title,
            description=payload.description,
            start_time=payload.start,
            end_time=payload.end,
            timezone=payload.timezone,
            attendees=payload.attendees
        )

        event_id = created.get("id")
        meet_link = created.get("hangoutLink")

        if not meet_link:
            entry_points = created.get("conferenceData", {}).get("entryPoints", [])
            for ep in entry_points:
                if ep.get("entryPointType") == "video" or "meet.google.com" in ep.get("uri", ""):
                    meet_link = ep.get("uri")
                    break

        if not meet_link:
            meet_link = created.get("htmlLink", "")

        # Parse times for db insert
        start_time_dt = datetime.datetime.fromisoformat(payload.start)
        end_time_dt = datetime.datetime.fromisoformat(payload.end)

        # Store locally
        meeting_id = await save_google_meeting(
            organization_id=organization_id,
            created_by_user_id=user_id,
            title=payload.title,
            description=payload.description,
            google_calendar_event_id=event_id,
            google_meet_link=meet_link,
            start_time=start_time_dt,
            end_time=end_time_dt,
            timezone=payload.timezone,
            attendees=payload.attendees
        )

        return {
            "success": True,
            "meeting": {
                "id": meeting_id,
                "title": payload.title,
                "description": payload.description,
                "meet_link": meet_link,
                "start": payload.start,
                "end": payload.end,
                "timezone": payload.timezone,
                "attendees": payload.attendees
            }
        }
    except Exception as exc:
        logger.error("Failed to create Google Meet meeting: %s", exc)
        raise HTTPException(status_code=500, detail=f"Google API Error: {exc}")


@router.delete("/meetings/google/{meeting_id}", summary="Cancel a Google Meet meeting")
async def cancel_google_meeting_route(meeting_id: str):
    meeting = await get_google_meeting_by_id(meeting_id)
    if not meeting:
        raise HTTPException(status_code=404, detail="Meeting not found")

    creator_user_id = meeting["created_by_user_id"]
    refresh_token = await get_user_google_refresh_token(creator_user_id)
    if not refresh_token:
        raise HTTPException(
            status_code=400,
            detail="Creator user's Google Calendar is not connected. Unable to cancel Google event."
        )

    try:
        # Delete from Google Calendar
        GoogleCalendarService.cancel_meeting(
            refresh_token=refresh_token,
            calendar_event_id=meeting["google_calendar_event_id"]
        )

        # Update local db status to cancelled
        await update_google_meeting_status(meeting_id, "cancelled")

        return {"success": True, "message": "Meeting successfully cancelled"}
    except Exception as exc:
        logger.error("Failed to cancel Google Meet meeting: %s", exc)
        await update_google_meeting_status(meeting_id, "cancelled")
        return {"success": True, "message": f"Meeting status set to cancelled locally. Google sync error: {exc}"}


@router.get("/meetings/google/latest", summary="Get all active upcoming scheduled Google Meet meetings")
async def get_latest_google_meetings_route(
    organization_id: str = Query(...),
    user_id: str = Query(...)
):
    meetings = await get_active_google_meetings(organization_id, user_id)
    return {"meetings": meetings}