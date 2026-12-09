"""Usage metering and Stripe billing for agent access.

Two rules shape this module:

1. **Record locally, always.** Every billable action becomes a ``usage_events``
   row, whether or not billing is enabled. A self-hosted instance can read its
   own usage back from ``GET /billing/usage``; nothing leaves the server.

2. **Report to Stripe in real time, but never on the request's critical path.**
   When billing is enabled and the company is on a metered plan, the row is sent
   as a Stripe Billing meter event straight after it is written, from a
   background task. If Stripe is slow or down the request does not notice; the
   row keeps ``reported_at`` NULL and the scraper's flush loop retries it. The
   row id doubles as the meter event ``identifier``, so Stripe drops a retry of
   an event it already counted.
"""

import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Set

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.config.postgres import get_session
from app.config.settings import settings
from app.models.agent_models import BillingAccount, UsageEvent

logger = logging.getLogger(__name__)

METRICS = ("api_request", "mcp_tool_call", "ai_message")

# Statuses in which agent credentials are refused with 402. "past_due" is left
# out on purpose: Stripe retries the card for days and cutting an integration
# off on the first failed charge is harsher than the debt warrants.
BLOCKING_STATUSES = {"canceled", "unpaid", "incomplete_expired", "suspended"}

# Give up retrying a meter event after this many attempts; it stays in the
# table (and in /billing/usage) and is logged once at ERROR.
MAX_REPORT_ATTEMPTS = 20

# Stripe rejects meter events older than 35 days.
STRIPE_METER_MAX_AGE = timedelta(days=35)

_background: Set[asyncio.Task] = set()


def _stripe():
    import stripe

    stripe.api_key = settings.stripe_secret_key
    return stripe


def billing_active() -> bool:
    return settings.billing_enabled and bool(settings.stripe_secret_key)


# --- Billing accounts --------------------------------------------------------


def get_or_create_account(session: Session, company_vat_number: str) -> BillingAccount:
    account = session.get(BillingAccount, company_vat_number)
    if account is None:
        account = BillingAccount(
            company_vat_number=company_vat_number,
            billing_mode="none",
            status="active",
        )
        session.add(account)
        session.commit()
        session.refresh(account)
    return account


def ensure_stripe_customer(
    session: Session, account: BillingAccount, *, email: str, name: str
) -> str:
    if account.stripe_customer_id:
        return account.stripe_customer_id
    customer = _stripe().Customer.create(
        email=email,
        name=name,
        metadata={"company_vat_number": account.company_vat_number},
    )
    account.stripe_customer_id = customer.id
    session.commit()
    return customer.id


def _month_start() -> datetime:
    now = datetime.now(timezone.utc)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def agent_access_blocked(
    company_vat_number: Optional[str], *, allow_billing: bool = False
) -> Optional[str]:
    """Why agent credentials should be refused right now, or None.

    Two reasons on the managed service: the paid plan lapsed (or an admin
    suspended the account), or the company has no plan and has used up this
    month's free allowance. allow_billing lets the /billing endpoints through
    either way, so an agent can always reach checkout to fix it.
    """
    if not billing_active() or not company_vat_number:
        return None
    with get_session() as session:
        account = session.get(BillingAccount, company_vat_number)
        if account is not None and account.status in BLOCKING_STATUSES:
            return None if allow_billing else "inactive"
        if allow_billing:
            return None
        if account is not None and account.billing_mode in ("metered", "subscription"):
            return None
        used = dict(
            session.execute(
                select(UsageEvent.metric, func.sum(UsageEvent.quantity))
                .where(
                    UsageEvent.company_vat_number == company_vat_number,
                    UsageEvent.created_at >= _month_start(),
                )
                .group_by(UsageEvent.metric)
            ).all()
        )
    for metric, allowance in settings.billing_free_allowance.items():
        if int(used.get(metric) or 0) >= allowance:
            return "allowance"
    return None


# --- Usage events ------------------------------------------------------------


def _insert_event(
    company_vat_number: str,
    metric: str,
    quantity: int,
    user_id: Optional[str],
    api_key_id: Optional[str],
    oauth_client_id: Optional[str],
    details: Optional[Dict[str, Any]],
) -> Optional[str]:
    """Write the row. Returns its id if it should be reported to Stripe."""
    with get_session() as session:
        event = UsageEvent(
            id="ue_" + uuid.uuid4().hex,
            company_vat_number=company_vat_number,
            user_id=user_id,
            api_key_id=api_key_id,
            oauth_client_id=oauth_client_id,
            metric=metric,
            quantity=quantity,
            details=details,
            report_attempts=0,
        )
        session.add(event)
        session.commit()

        if not billing_active() or metric not in settings.stripe_meter_events:
            return None
        account = session.get(BillingAccount, company_vat_number)
        if (
            account is None
            or account.billing_mode != "metered"
            or not account.stripe_customer_id
        ):
            return None
        return event.id


def _report_event(event_id: str) -> bool:
    """Send one usage event to Stripe. True once Stripe has it."""
    with get_session() as session:
        event = session.get(UsageEvent, event_id)
        if event is None or event.reported_at is not None:
            return True
        account = session.get(BillingAccount, event.company_vat_number)
        meter = settings.stripe_meter_events.get(event.metric)
        if account is None or not account.stripe_customer_id or not meter:
            return True  # nothing to report against; not an error

        created = event.created_at or datetime.now(timezone.utc)
        if datetime.now(timezone.utc) - created > STRIPE_METER_MAX_AGE:
            logger.error(
                "Usage event %s is older than Stripe accepts and was never reported",
                event.id,
            )
            event.report_attempts = MAX_REPORT_ATTEMPTS
            session.commit()
            return False

        try:
            _stripe().billing.MeterEvent.create(
                event_name=meter,
                identifier=event.id,
                timestamp=int(created.timestamp()),
                payload={
                    "stripe_customer_id": account.stripe_customer_id,
                    "value": str(event.quantity),
                },
            )
        except Exception as exc:
            event.report_attempts = (event.report_attempts or 0) + 1
            session.commit()
            # WARNING, not ERROR: the flush loop retries, and a Stripe blip would
            # otherwise page once per request. The give-up path logs at ERROR.
            logger.warning("Stripe meter event %s not accepted: %s", event.id, exc)
            if event.report_attempts >= MAX_REPORT_ATTEMPTS:
                logger.error(
                    "Giving up on usage event %s after %d attempts",
                    event.id,
                    event.report_attempts,
                )
            return False

        event.reported_at = datetime.now(timezone.utc)
        session.commit()
        return True


async def _record_and_report(*args) -> None:
    try:
        event_id = await asyncio.to_thread(_insert_event, *args)
        if event_id:
            await asyncio.to_thread(_report_event, event_id)
    except Exception as exc:
        # Metering must never break the request it is metering.
        logger.warning("Could not record usage %s: %s", args[1], exc)


def record_usage(
    *,
    company_vat_number: Optional[str],
    metric: str,
    quantity: int = 1,
    user_id: Optional[str] = None,
    api_key_id: Optional[str] = None,
    oauth_client_id: Optional[str] = None,
    details: Optional[Dict[str, Any]] = None,
) -> None:
    """Fire-and-forget: record one billable action and report it if metered."""
    if not company_vat_number:
        return
    if metric not in METRICS:
        raise ValueError(f"Unknown metric {metric}")
    task = asyncio.create_task(
        _record_and_report(
            company_vat_number,
            metric,
            quantity,
            user_id,
            api_key_id,
            oauth_client_id,
            details,
        )
    )
    # asyncio keeps only weak references to tasks; hold it until it is done.
    _background.add(task)
    task.add_done_callback(_background.discard)


def record_usage_for(auth_user, metric: str, **details) -> None:
    """record_usage for an authenticated caller, if it is an agent."""
    if not getattr(auth_user, "is_agent", False):
        return
    record_usage(
        company_vat_number=auth_user.company_vat_number,
        metric=metric,
        user_id=auth_user.user_id,
        api_key_id=auth_user.api_key_id,
        oauth_client_id=auth_user.oauth_client_id,
        details=details or None,
    )


def flush_unreported(limit: int = 500) -> int:
    """Retry every metered event Stripe has not acknowledged yet."""
    if not billing_active():
        return 0
    with get_session() as session:
        ids = session.scalars(
            select(UsageEvent.id)
            .join(
                BillingAccount,
                BillingAccount.company_vat_number == UsageEvent.company_vat_number,
            )
            .where(
                UsageEvent.reported_at.is_(None),
                UsageEvent.report_attempts < MAX_REPORT_ATTEMPTS,
                UsageEvent.metric.in_(list(settings.stripe_meter_events)),
                BillingAccount.billing_mode == "metered",
                BillingAccount.stripe_customer_id.is_not(None),
            )
            .order_by(UsageEvent.created_at)
            .limit(limit)
        ).all()
    return sum(1 for event_id in ids if _report_event(event_id))


async def flush_loop() -> None:
    """Scraper-side retry loop for meter events (one pod, so no duplicates)."""
    interval = settings.billing_flush_interval_seconds
    if interval <= 0 or not billing_active():
        return
    while True:
        try:
            await asyncio.to_thread(flush_unreported)
        except Exception as exc:
            logger.warning("Meter event flush failed: %s", exc)
        try:
            await asyncio.sleep(interval)
        except asyncio.CancelledError:
            return


def usage_summary(
    session: Session, company_vat_number: str, since: datetime
) -> Dict[str, Any]:
    rows = session.execute(
        select(
            UsageEvent.metric,
            func.sum(UsageEvent.quantity),
            func.count().filter(UsageEvent.reported_at.is_(None)),
        )
        .where(
            UsageEvent.company_vat_number == company_vat_number,
            UsageEvent.created_at >= since,
        )
        .group_by(UsageEvent.metric)
    ).all()
    totals = {metric: 0 for metric in METRICS}
    unreported = 0
    for metric, total, pending in rows:
        totals[metric] = int(total or 0)
        unreported += int(pending or 0)
    return {"since": since.isoformat(), "totals": totals, "unreported_events": unreported}


def recent_events(
    session: Session, company_vat_number: str, limit: int = 100
) -> List[UsageEvent]:
    return list(
        session.scalars(
            select(UsageEvent)
            .where(UsageEvent.company_vat_number == company_vat_number)
            .order_by(UsageEvent.created_at.desc())
            .limit(limit)
        ).all()
    )


# --- Stripe webhook side -----------------------------------------------------


def apply_subscription(
    session: Session,
    *,
    company_vat_number: str,
    customer_id: Optional[str],
    subscription_id: Optional[str],
    status: str,
    plan: Optional[str],
) -> None:
    account = get_or_create_account(session, company_vat_number)
    if customer_id:
        account.stripe_customer_id = customer_id
    if subscription_id:
        account.stripe_subscription_id = subscription_id
    if plan:
        account.plan = plan
        account.billing_mode = (
            "metered" if plan in settings.billing_metered_plans else "subscription"
        )
    # An admin suspension outlives Stripe status changes until lifted by hand.
    if account.status != "suspended":
        account.status = status
    session.commit()


def update_status_by_subscription(
    session: Session, subscription_id: str, status: str
) -> bool:
    result = session.execute(
        update(BillingAccount)
        .where(
            BillingAccount.stripe_subscription_id == subscription_id,
            BillingAccount.status != "suspended",
        )
        .values(status=status)
    )
    session.commit()
    return result.rowcount > 0
