# SPDX-License-Identifier: AGPL-3.0-or-later
"""Limits on repeated failed password sign-ins.

Every attempt is written to the database *before* the password is checked, and
removed again when it turns out to be right.  Counting first means a burst of
parallel guesses cannot slip past the limit, and the database (not memory)
means all worker processes share one count.

Three limits apply over the same window:

* one login name from one address: stops ordinary guessing.  It is the lowest,
  so that a stranger elsewhere does not lock the owner out;
* one address over all login names: stops trying one password on many accounts;
* one login name over all addresses: stops guessing from many addresses.
  Resetting the password lifts it, and TG11 sign-in is never affected.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
from dataclasses import dataclass
from datetime import timedelta
from typing import Iterable

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from ..config import settings
from ..models import LoginAttempt, utcnow

WINDOW = timedelta(minutes=15)
MAX_PER_NAME_AND_ADDRESS = 10
MAX_PER_ADDRESS = 30
MAX_PER_NAME = 50


@dataclass(frozen=True)
class Attempt:
    id: str
    name_key: str
    address_key: str


def name_key(identifier: str) -> str:
    """Keyed hash: people sometimes type a password into the name field."""
    name = (identifier or "").strip().lower()
    return hmac.new(settings.FLOWBOARD_SECRET_KEY.encode(), b"login-name:" + name.encode(), hashlib.sha256).hexdigest()


def address_key(address: str) -> str:
    """The IPv4 address, or the /64 of an IPv6 one (a single visitor holds a whole /64)."""
    raw = (address or "").strip()
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return raw[:64] or "unknown"
    if ip.version == 6:
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network((int(ip), 64), strict=False))
    return str(ip)


def begin(db: Session, identifier: str, address: str) -> Attempt | None:
    """Count this attempt.  None means a limit is reached: do not check the password.

    Commits, so that other requests see the attempt at once.
    """
    now = utcnow()
    since = now - WINDOW
    row = LoginAttempt(name_key=name_key(identifier), address_key=address_key(address), created_at=now)
    db.execute(delete(LoginAttempt).where(LoginAttempt.created_at < since))
    db.add(row)
    db.commit()

    def count(*where) -> int:
        return db.scalar(select(func.count()).select_from(LoginAttempt).where(LoginAttempt.created_at >= since, *where)) or 0

    same_name = LoginAttempt.name_key == row.name_key
    same_address = LoginAttempt.address_key == row.address_key
    if (
        count(same_name, same_address) > MAX_PER_NAME_AND_ADDRESS
        or count(same_address) > MAX_PER_ADDRESS
        or count(same_name) > MAX_PER_NAME
    ):
        # A refused attempt does not count, so the wait never grows by retrying.
        db.execute(delete(LoginAttempt).where(LoginAttempt.id == row.id))
        db.commit()
        return None
    return Attempt(row.id, row.name_key, row.address_key)


def succeeded(db: Session, attempt: Attempt) -> None:
    """The password was right: forget this name's failures from this address only,
    so signing in to one's own account does not reset guesses at other accounts."""
    db.execute(delete(LoginAttempt).where(LoginAttempt.name_key == attempt.name_key, LoginAttempt.address_key == attempt.address_key))


def clear_names(db: Session, identifiers: Iterable[str]) -> None:
    """The owner proved who they are by e-mail (password reset)."""
    db.execute(delete(LoginAttempt).where(LoginAttempt.name_key.in_([name_key(i) for i in identifiers])))
