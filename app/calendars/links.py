# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2025-2026 TG11
"""Connections (OAuth accounts) and task<->event links.  One-way push:
Flowboard -> external calendar.  Tokens are encrypted at rest with the same
AES-GCM envelope as AI credentials (AAD binds them to the owning user).

Adding an event (`push_task`) happens while the user waits.  Everything after
that is queued: a route that changes tasks calls `queue_board_sync` once, which
marks the links that are out of date as `pending`, and `sync_links` updates the
calendars after the response has been sent."""
from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any, Dict, List, Optional

from fastapi import BackgroundTasks
from sqlalchemy import and_, or_, select, update
from sqlalchemy.orm import Session

from ..db import SessionLocal
from ..models import Board, CalendarConnection, CalendarEventLink, Task, User, utcnow
from ..security.crypto import get_cipher
from ..services.boards import membership_for
from ..services.tasks import log_activity, parse_due
from .providers import CalendarEventDetached, CalendarEventGone, CalendarProvider, CalendarProviderError, get_provider, public_error_message

log = logging.getLogger("flowboard.calendars")

# A link still marked `syncing` after this long belongs to a process that stopped.
STALE_SYNC = timedelta(minutes=10)
# The page a user loads right after a change must not repeat the update already under way.
PENDING_GRACE = timedelta(minutes=2)
MAX_SYNC_ROUNDS = 3  # a task edited again during its own update is sent again, up to this often

EVENT_REMOVED = "task lost its date; event removed"
EVENT_GONE = "The event was deleted in the calendar. Use + Calendar to add it again."


def _aad(user_id: str, provider: str) -> str:
    return f"calendar-token:{user_id}:{provider}"


# --- connections --------------------------------------------------------

def list_connections(db: Session, user: User) -> List[CalendarConnection]:
    return list(db.scalars(select(CalendarConnection).where(CalendarConnection.user_id == user.id).order_by(CalendarConnection.created_at)))


def get_connection(db: Session, user: User, conn_id: str) -> Optional[CalendarConnection]:
    c = db.get(CalendarConnection, conn_id)
    if c is None or c.user_id != user.id:
        return None
    return c


def store_connection(db: Session, user: User, provider_id: str, token: Dict[str, Any], account: Dict[str, str], scopes: str) -> CalendarConnection:
    cipher = get_cipher()
    blob, ver = cipher.encrypt_json(token, _aad(user.id, provider_id))
    existing = db.scalar(select(CalendarConnection).where(CalendarConnection.user_id == user.id, CalendarConnection.provider == provider_id, CalendarConnection.external_account_id == (account.get("id") or "")))
    conn = existing or CalendarConnection(user_id=user.id, provider=provider_id)
    conn.token_blob, conn.key_version = blob, ver
    conn.account_email = account.get("email", "")[:254]
    conn.external_account_id = (account.get("id") or "")[:255]
    conn.scopes = scopes[:500]
    conn.status, conn.status_message, conn.enabled = "connected", "", True
    db.add(conn)
    db.flush()
    return conn


def _token(conn: CalendarConnection) -> Dict[str, Any]:
    return get_cipher().decrypt_json(conn.token_blob, _aad(conn.user_id, conn.provider))


def _save_token(db: Session, conn: CalendarConnection, token: Dict[str, Any]) -> None:
    conn.token_blob, conn.key_version = get_cipher().encrypt_json(token, _aad(conn.user_id, conn.provider))
    db.flush()


def fresh_token(db: Session, conn: CalendarConnection, provider: Optional[CalendarProvider] = None) -> Dict[str, Any]:
    provider = provider or get_provider(conn.provider)
    token = _token(conn)
    if provider.token_expired(token):
        try:
            token = provider.refresh(token)
        except CalendarProviderError as exc:
            conn.status = "error"
            conn.status_message = public_error_message(provider, exc)
            db.flush()
            raise
        _save_token(db, conn, token)
    conn.last_used_at = utcnow()
    return token


def refresh_calendar_list(db: Session, conn: CalendarConnection) -> List[Dict[str, Any]]:
    provider = get_provider(conn.provider)
    token = fresh_token(db, conn, provider)
    cals = provider.list_calendars(token)
    # CalDAV discovery learns the principal/calendar-home-set during the first
    # list operation.  Persist that encrypted token update without exposing it.
    if conn.provider == "caldav":
        _save_token(db, conn, token)
    conn.calendars_cache_json = json.dumps(cals)
    if not conn.target_calendar_id:
        primary = next((c for c in cals if c.get("primary")), cals[0] if cals else None)
        if primary:
            conn.target_calendar_id, conn.target_calendar_name = primary["id"], primary["name"]
    db.flush()
    return cals


def cached_calendars(conn: CalendarConnection) -> List[Dict[str, Any]]:
    try:
        return json.loads(conn.calendars_cache_json or "[]")
    except Exception:
        return []


def set_target_calendar(db: Session, conn: CalendarConnection, calendar_id: str) -> None:
    for c in cached_calendars(conn):
        if c["id"] == calendar_id:
            conn.target_calendar_id, conn.target_calendar_name = c["id"], c["name"]
            db.flush()
            return
    raise ValueError("unknown calendar")


def disconnect(db: Session, conn: CalendarConnection) -> None:
    """Remove the connection and its links.  Events already created remain in
    the external calendar (we do not delete user data on disconnect)."""
    try:
        get_provider(conn.provider).revoke(_token(conn))
    except (CalendarProviderError, ValueError):
        pass
    for link in db.scalars(select(CalendarEventLink).where(CalendarEventLink.connection_id == conn.id)):
        db.delete(link)
    db.delete(conn)
    db.flush()


# --- links ----------------------------------------------------------------

def event_payload(task: Task, board: Board, *, timezone: str = "UTC", default_duration_min: int = 60) -> Dict[str, Any]:
    due = task.due_at or parse_due(task.due)
    scheduled = task.scheduled_date
    if due is None and scheduled is None:
        raise ValueError("Task needs a due date or scheduled day before adding it to a calendar")
    all_day = bool(due and task.due and len(task.due) <= 10) or (due is None and not task.scheduled_start)
    if all_day:
        event_day = due.date() if due is not None else scheduled
        start: Any = event_day
        end: Any = event_day + timedelta(days=1)
    elif due is None:
        try:
            scheduled_time = time.fromisoformat(task.scheduled_start)
        except (TypeError, ValueError):
            scheduled_time = time.min
        start = datetime.combine(scheduled, scheduled_time)
        end = start + timedelta(minutes=max(5, task.estimate_min or default_duration_min))
    else:
        duration = max(5, task.estimate_min or default_duration_min)
        start, end = due - timedelta(minutes=duration), due
    desc = (task.description or "") + f"\n\nFlowboard · {board.name} · est {task.estimate_min} min · importance {task.importance}/5"
    return {"summary": f"[{task.primary_context}] {task.title}", "description": desc.strip(), "start": start, "end": end, "all_day": all_day, "timezone": timezone, "task_id": task.id}


def links_for_board(db: Session, board: Board) -> Dict[str, List[CalendarEventLink]]:
    out: Dict[str, List[CalendarEventLink]] = {}
    for l in db.scalars(select(CalendarEventLink).where(CalendarEventLink.board_id == board.id)):
        out.setdefault(l.task_id, []).append(l)
    return out


def _fingerprint(payload: Dict[str, Any]) -> str:
    """Hash of the event as it would be sent, so whatever changes it counts."""
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()[:32]


def _timezone(user: Optional[User]) -> str:
    return user.profile.timezone if user is not None and user.profile else "UTC"


def _payload_or_none(task: Task, board: Board, owner: Optional[User]) -> Optional[Dict[str, Any]]:
    """The event for a task in its calendar owner's time zone; None without a date."""
    try:
        return event_payload(task, board, timezone=_timezone(owner))
    except ValueError:
        return None


def _event_exists(link: CalendarEventLink) -> bool:
    return bool(link.external_event_id) and link.sync_status != "orphaned"


def _event_key(task_id: str, connection_id: str) -> str:
    """Names the event, so that adding it again after a lost reply finds it."""
    return f"{task_id}-{connection_id[:8]}"


def _writer(conn: CalendarConnection) -> CalendarProvider:
    """The provider, if the user lets Flowboard change this calendar."""
    provider = get_provider(conn.provider)
    if not provider.supports_writes or not conn.can_write:
        raise CalendarProviderError("connection is read-only", "Flowboard may only read this calendar. Allow adding events in Settings → Calendars first.")
    return provider


def push_task(db: Session, user: User, board: Board, task: Task, conn: CalendarConnection) -> CalendarEventLink:
    """Create (or update if already linked) the external event for a task."""
    assert conn.user_id == user.id and task.board_id == board.id
    provider = _writer(conn)
    if not conn.target_calendar_id:
        refresh_calendar_list(db, conn)
    payload = event_payload(task, board, timezone=_timezone(user))
    link = db.scalar(select(CalendarEventLink).where(CalendarEventLink.task_id == task.id, CalendarEventLink.connection_id == conn.id))
    try:
        token = fresh_token(db, conn, provider)
        updated = False
        if link is not None and _event_exists(link):
            try:
                provider.update_event(token, link.external_calendar_id, link.external_event_id, payload)
                updated = True
            except CalendarEventGone:
                pass  # deleted in the calendar; the user is asking for it again
        if not updated:
            created = provider.create_event(token, conn.target_calendar_id, {**payload, "key": _event_key(task.id, conn.id)})
            if link is None:
                link = CalendarEventLink(task_id=task.id, board_id=board.id, user_id=user.id, connection_id=conn.id, provider=conn.provider)
                db.add(link)
            link.external_calendar_id, link.external_event_id = conn.target_calendar_id, created["id"]
            link.external_url = created.get("url", "")[:500]
        link.sync_status, link.last_error, link.last_synced_at = "synced", "", utcnow()
        link.fingerprint, link.auto_update = _fingerprint(payload), True
    except CalendarProviderError as exc:
        if link is None:
            raise
        link.sync_status, link.last_error = "error", public_error_message(provider, exc)
    db.flush()
    return link


# --- keeping events up to date --------------------------------------------

@dataclass(frozen=True)
class RemoteEvent:
    """An event to delete once the task and link that pointed to it are gone."""

    link_id: str
    connection_id: str
    calendar_id: str
    event_id: str
    board_id: str
    title: str


def linked_events(db: Session, board: Board) -> List[RemoteEvent]:
    """The board's events.  Take this before deleting tasks and pass it to
    `queue_board_sync`, because deleting a task deletes its links with it."""
    rows = db.execute(select(CalendarEventLink, Task.title).join(Task, Task.id == CalendarEventLink.task_id).where(CalendarEventLink.board_id == board.id))
    return [RemoteEvent(l.id, l.connection_id, l.external_calendar_id, l.external_event_id, board.id, title) for l, title in rows if _event_exists(l)]


def _mark_stale_links(db: Session, board: Board, *, retry_errors: bool) -> List[str]:
    ids: List[str] = []
    now = utcnow()
    users: Dict[str, Optional[User]] = {}
    conns: Dict[str, Optional[CalendarConnection]] = {}
    rows = db.execute(select(CalendarEventLink, Task).join(Task, Task.id == CalendarEventLink.task_id).where(CalendarEventLink.board_id == board.id).execution_options(populate_existing=True))
    for link, task in rows:
        if not link.auto_update or (link.sync_status == "orphaned" and link.external_event_id):
            continue
        if link.sync_status == "syncing" and now - link.updated_at < STALE_SYNC:
            continue  # its worker compares again before it finishes
        if link.sync_status == "error" and not retry_errors:
            continue
        if link.connection_id not in conns:
            conns[link.connection_id] = db.get(CalendarConnection, link.connection_id)
        conn = conns[link.connection_id]
        if conn is None or not conn.enabled or not conn.can_write:
            continue
        if link.user_id not in users:
            owner = db.get(User, link.user_id)
            # someone who left the board gets no more of its tasks in their calendar
            users[link.user_id] = owner if owner is not None and membership_for(db, board, owner) is not None else None
        if users[link.user_id] is None:
            continue
        payload = _payload_or_none(task, board, users[link.user_id])
        if payload is None:
            if not link.external_event_id:
                continue
        elif link.fingerprint == _fingerprint(payload) and link.sync_status == "synced":
            continue
        if link.sync_status == "pending" and not retry_errors and now - link.updated_at < PENDING_GRACE:
            continue
        link.sync_status, link.updated_at = "pending", now
        ids.append(link.id)
    db.flush()
    return ids


def queue_board_sync(db: Session, background: BackgroundTasks, board: Board, *, before: Optional[List[RemoteEvent]] = None, retry_errors: bool = True) -> None:
    """Bring the board's events up to date after this request.

    Call once, after the tasks changed.  `before` is `linked_events()` from
    before a deletion: events whose task is gone are removed.  Page views pass
    `retry_errors=False` so that a broken calendar is not tried on every visit.

    FastAPI closes `get_db` (and so commits) before background tasks run; the
    calendars are only told about changes that were saved.
    """
    db.flush()
    if before:
        left = set(db.scalars(select(CalendarEventLink.id).where(CalendarEventLink.board_id == board.id)))
        removed = [event for event in before if event.link_id not in left]
        if removed:
            background.add_task(delete_events, removed)
    ids = _mark_stale_links(db, board, retry_errors=retry_errors)
    if ids:
        background.add_task(sync_links, ids)


def sync_links(link_ids: List[str]) -> None:
    """Background: update the calendars for links marked `pending`."""
    for link_id in link_ids:
        try:
            with SessionLocal() as db:
                _sync_link(db, link_id)
        except Exception:
            # the link stays pending/syncing and is picked up again later
            log.exception("calendar sync failed for link %s", link_id)


def _sync_link(db: Session, link_id: str) -> None:
    claimable = or_(CalendarEventLink.sync_status == "pending", and_(CalendarEventLink.sync_status == "syncing", CalendarEventLink.updated_at < utcnow() - STALE_SYNC))
    claimed = db.execute(update(CalendarEventLink).where(CalendarEventLink.id == link_id, claimable).values(sync_status="syncing", updated_at=utcnow()))
    db.commit()
    if not claimed.rowcount:
        return
    link = db.get(CalendarEventLink, link_id)
    conn = db.get(CalendarConnection, link.connection_id)
    owner = db.get(User, link.user_id)
    task = db.get(Task, link.task_id)
    if conn is None or task is None:
        return  # deleted in the meantime, and the link with it
    board = db.get(Board, task.board_id)
    provider = get_provider(conn.provider)
    calendar_id, event_id = link.external_calendar_id, link.external_event_id
    for attempt in range(MAX_SYNC_ROUNDS):
        payload = _payload_or_none(task, board, owner)
        values: Dict[str, Any] = {}
        created = False
        try:
            # the user may have withdrawn permission since this was queued
            db.refresh(conn)
            _writer(conn)
            token = fresh_token(db, conn, provider)
            db.commit()  # hold no database lock while waiting for the calendar server
            if payload is None:
                if event_id:
                    provider.delete_event(token, calendar_id, event_id)
                event_id = ""
                values.update(sync_status="orphaned", last_error=EVENT_REMOVED, external_event_id="", fingerprint="")
            else:
                if event_id:
                    provider.update_event(token, calendar_id, event_id, payload)
                else:  # the date came back after its event was removed
                    calendar_id = conn.target_calendar_id
                    made = provider.create_event(token, calendar_id, {**payload, "key": _event_key(task.id, conn.id)})
                    event_id, created = made["id"], True
                    values.update(external_calendar_id=calendar_id, external_event_id=event_id, external_url=made.get("url", "")[:500])
                values.update(sync_status="synced", last_error="", last_synced_at=utcnow(), fingerprint=_fingerprint(payload))
        except CalendarEventGone:
            values = {"sync_status": "orphaned", "last_error": EVENT_GONE}
        except CalendarEventDetached as exc:
            values = {"sync_status": "error", "last_error": public_error_message(provider, exc), "auto_update": False}
        except CalendarProviderError as exc:
            values = {"sync_status": "error", "last_error": public_error_message(provider, exc)}
        db.commit()
        # The write comes first: it takes SQLite's write lock, so an edit is either
        # already visible to the comparison below or will see this link's new status.
        saved = db.execute(update(CalendarEventLink).where(CalendarEventLink.id == link_id).values(updated_at=utcnow(), **values))
        if not saved.rowcount:
            db.rollback()
            if created:  # task deleted while its event was being made
                provider.delete_event(token, calendar_id, event_id)
            return
        again = False
        if values["sync_status"] in ("synced", "orphaned") and values.get("last_error") != EVENT_GONE:
            task = db.get(Task, link.task_id, populate_existing=True)
            current = _payload_or_none(task, board, owner)
            again = attempt + 1 < MAX_SYNC_ROUNDS and (_fingerprint(current) if current else "") != values["fingerprint"]
        if again:
            db.execute(update(CalendarEventLink).where(CalendarEventLink.id == link_id).values(sync_status="syncing"))
        db.commit()
        if not again:
            return


def delete_events(events: List[RemoteEvent]) -> None:
    """Background: remove the events of tasks that were deleted."""
    for event in events:
        try:
            with SessionLocal() as db:
                conn = db.get(CalendarConnection, event.connection_id)
                if conn is None:
                    continue
                try:
                    provider = _writer(conn)
                    token = fresh_token(db, conn, provider)
                    db.commit()
                    provider.delete_event(token, event.calendar_id, event.event_id)
                except CalendarProviderError:
                    board = db.get(Board, event.board_id)
                    if board is not None:
                        log_activity(db, board, actor_kind="system", action="calendar_error", summary=f"Could not remove “{event.title}” from a connected calendar; delete that event there")
                db.commit()
        except Exception:
            log.exception("could not delete a calendar event")


def unlink(db: Session, user: User, link: CalendarEventLink, *, delete_remote: bool = False) -> None:
    """Stop updating an event.  Raises, and keeps the link, if the event was
    meant to be deleted but could not be.  An event the user made their own is
    left in place: the link goes, and the exception says why the event did not."""
    assert link.user_id == user.id
    if delete_remote and _event_exists(link):
        conn = db.get(CalendarConnection, link.connection_id)
        if conn is not None:
            provider = _writer(conn)
            try:
                provider.delete_event(fresh_token(db, conn, provider), link.external_calendar_id, link.external_event_id)
            except CalendarEventDetached:
                db.delete(link)
                db.flush()
                raise
    db.delete(link)
    db.flush()
