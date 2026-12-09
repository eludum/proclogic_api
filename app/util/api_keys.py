"""API keys: the credential an agent holds when no human is in the loop.

A key is ``plk_`` + 43 url-safe characters (256 bits). Only its SHA-256 is
stored, so a database leak does not leak usable keys, and lookup is a single
unique-index probe. The plaintext is returned exactly once, by ``issue_key``.

Scopes are deliberately coarse:

- ``read``: every GET, and the MCP server (whose tools only read).
- ``write``: everything that changes state (save, kanban, chat, company edits).
- ``billing``: start a checkout or open the billing portal.

A key can never mint another key; that takes a human session or an OAuth
token, so a leaked key cannot be used to entrench itself.
"""

import hashlib
import logging
import secrets
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.models.agent_models import ApiKey

logger = logging.getLogger(__name__)

KEY_PREFIX = "plk_"
ALL_SCOPES = ("read", "write", "billing")
DEFAULT_SCOPES = ["read", "write"]

# last_used_at is advisory. Writing it on every request would turn every read
# into a write, so it is refreshed at most this often.
LAST_USED_RESOLUTION = timedelta(minutes=5)


def looks_like_api_key(token: str) -> bool:
    return token.startswith(KEY_PREFIX)


def hash_key(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def normalise_scopes(scopes: Optional[List[str]]) -> List[str]:
    if not scopes:
        return list(DEFAULT_SCOPES)
    unknown = sorted(set(scopes) - set(ALL_SCOPES))
    if unknown:
        raise ValueError(f"Unknown scopes: {', '.join(unknown)}")
    # Keep a stable order so the stored array is comparable.
    return [s for s in ALL_SCOPES if s in scopes]


@dataclass
class IssuedKey:
    record: ApiKey
    secret: str


def issue_key(
    session: Session,
    *,
    name: str,
    user_id: str,
    email: str,
    company_vat_number: str,
    created_by: str,
    scopes: Optional[List[str]] = None,
    expires_in_days: Optional[int] = None,
) -> IssuedKey:
    secret = KEY_PREFIX + secrets.token_urlsafe(32)
    record = ApiKey(
        id="key_" + uuid.uuid4().hex,
        key_hash=hash_key(secret),
        prefix=secret[: len(KEY_PREFIX) + 6],
        name=name,
        scopes=normalise_scopes(scopes),
        user_id=user_id,
        email=email,
        company_vat_number=company_vat_number,
        created_by=created_by,
        expires_at=(
            datetime.now(timezone.utc) + timedelta(days=expires_in_days)
            if expires_in_days
            else None
        ),
    )
    session.add(record)
    session.commit()
    session.refresh(record)
    return IssuedKey(record=record, secret=secret)


def count_active_keys(session: Session, company_vat_number: str) -> int:
    rows = session.scalars(
        select(ApiKey.id).where(
            ApiKey.company_vat_number == company_vat_number,
            ApiKey.revoked_at.is_(None),
        )
    ).all()
    return len(rows)


def verify_key(session: Session, secret: str) -> Optional[ApiKey]:
    """The live key for this secret, or None. Touches last_used_at."""
    record = session.scalar(select(ApiKey).where(ApiKey.key_hash == hash_key(secret)))
    if record is None or record.revoked_at is not None:
        return None

    now = datetime.now(timezone.utc)
    if record.expires_at is not None and record.expires_at <= now:
        return None

    if record.last_used_at is None or now - record.last_used_at > LAST_USED_RESOLUTION:
        try:
            session.execute(
                update(ApiKey).where(ApiKey.id == record.id).values(last_used_at=now)
            )
            session.commit()
        except Exception as exc:  # advisory only, never fail auth over it
            logger.warning("Could not touch last_used_at for %s: %s", record.id, exc)
            session.rollback()

    # The commit above expired the instance; load it again before detaching so
    # the caller can read its attributes after the session closes.
    session.refresh(record)
    session.expunge(record)
    return record


def revoke_key(session: Session, key_id: str, company_vat_number: str) -> bool:
    result = session.execute(
        update(ApiKey)
        .where(
            ApiKey.id == key_id,
            ApiKey.company_vat_number == company_vat_number,
            ApiKey.revoked_at.is_(None),
        )
        .values(revoked_at=datetime.now(timezone.utc))
    )
    session.commit()
    return result.rowcount > 0


def revoke_all_keys(session: Session, company_vat_number: str) -> int:
    result = session.execute(
        update(ApiKey)
        .where(
            ApiKey.company_vat_number == company_vat_number,
            ApiKey.revoked_at.is_(None),
        )
        .values(revoked_at=datetime.now(timezone.utc))
    )
    session.commit()
    return result.rowcount


def list_keys(session: Session, company_vat_number: str) -> List[ApiKey]:
    return list(
        session.scalars(
            select(ApiKey)
            .where(ApiKey.company_vat_number == company_vat_number)
            .order_by(ApiKey.created_at.desc())
        ).all()
    )
