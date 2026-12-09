"""Agent access: API keys, billing accounts and usage events.

These three tables are what turn the API from "something the web app calls"
into something an agent can sign up for, authenticate against and be billed by:

- ``api_keys``: long-lived bearer credentials an agent can hold. Only a SHA-256
  of the secret is stored; the secret itself is shown once, at creation.
- ``billing_accounts``: one per company. Links the company to a Stripe customer
  and subscription on the managed service. Self-hosted instances get a row too
  (billing_mode="none") so usage can still be read back.
- ``usage_events``: one row per billable action. The row is written first, then
  reported to Stripe; ``reported_at`` stays NULL until Stripe accepted it, which
  is what the retry loop picks up.
"""

from datetime import datetime
from typing import List, Optional

from sqlalchemy import (
    ARRAY,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    func,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base


class ApiKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[str] = mapped_column(String, primary_key=True)
    # sha256 hex of the full secret. Unique, so lookup is one index probe.
    key_hash: Mapped[str] = mapped_column(String, unique=True, index=True)
    # First characters of the secret, for recognising a key in a list.
    prefix: Mapped[str] = mapped_column(String)
    name: Mapped[str] = mapped_column(String)
    scopes: Mapped[List[str]] = mapped_column(ARRAY(String))

    # The key acts as this user, inside this company.
    user_id: Mapped[str] = mapped_column(String, index=True)
    email: Mapped[str] = mapped_column(String)
    company_vat_number: Mapped[str] = mapped_column(
        ForeignKey("companies.vat_number", ondelete="CASCADE"), index=True
    )
    # "user", "oauth:<client_id>" or "admin" -- who minted it.
    created_by: Mapped[str] = mapped_column(String)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_used_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    revoked_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class BillingAccount(Base):
    __tablename__ = "billing_accounts"

    company_vat_number: Mapped[str] = mapped_column(
        ForeignKey("companies.vat_number", ondelete="CASCADE"), primary_key=True
    )
    # "none" (self-hosted / free), "subscription" (flat plan), "metered"
    # (usage reported to Stripe in real time).
    billing_mode: Mapped[str] = mapped_column(String, default="none")
    plan: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    # Mirrors the Stripe subscription status, plus "suspended" set by an admin.
    status: Mapped[str] = mapped_column(String, default="active")
    stripe_customer_id: Mapped[Optional[str]] = mapped_column(
        String, nullable=True, unique=True
    )
    stripe_subscription_id: Mapped[Optional[str]] = mapped_column(
        String, nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class UsageEvent(Base):
    __tablename__ = "usage_events"

    # Also sent to Stripe as the meter event identifier, so a retried report
    # is deduplicated on Stripe's side.
    id: Mapped[str] = mapped_column(String, primary_key=True)
    company_vat_number: Mapped[str] = mapped_column(
        ForeignKey("companies.vat_number", ondelete="CASCADE")
    )
    user_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    api_key_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    oauth_client_id: Mapped[Optional[str]] = mapped_column(String, nullable=True)
    metric: Mapped[str] = mapped_column(String)
    quantity: Mapped[int] = mapped_column(Integer, default=1)
    details: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    reported_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    report_attempts: Mapped[int] = mapped_column(Integer, default=0)

    __table_args__ = (
        Index("ix_usage_events_company_created", "company_vat_number", "created_at"),
        # Partial index: the retry loop only ever looks at unreported rows.
        Index(
            "ix_usage_events_unreported",
            "created_at",
            postgresql_where="reported_at IS NULL",
        ),
    )
