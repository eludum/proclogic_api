"""Billing endpoints an agent can drive end to end.

GET /billing/plans tells it what exists, POST /billing/checkout returns a
Stripe-hosted payment link for the human to complete, GET /billing/usage shows
what has been metered so far. All of it answers 404 while billing is disabled,
except usage, which a self-hosted instance can still read.
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

import app.crud.company as crud_company
from app.config.postgres import get_session
from app.config.settings import settings
from app.services import billing
from app.util.clerk import AuthUser, get_auth_user

logger = logging.getLogger(__name__)

billing_router = APIRouter(prefix="/billing", tags=["billing"])


class CheckoutRequest(BaseModel):
    plan: str
    success_url: Optional[str] = None
    cancel_url: Optional[str] = None


def _require_billing() -> None:
    if not billing.billing_active():
        raise HTTPException(status_code=404, detail="Billing is not enabled on this instance")


def _company(auth_user: AuthUser, session):
    company = crud_company.get_company_by_email(email=auth_user.email, session=session)
    if company is None:
        raise HTTPException(status_code=404, detail="Company not found")
    return company


def _safe_redirect(url: Optional[str], default: str) -> str:
    """Only send the payer back to our own frontend, never to an arbitrary URL
    an agent was told to put here."""
    if not url:
        return default
    allowed = urlparse(settings.frontend_base_url).hostname
    parsed = urlparse(url)
    if parsed.scheme == "https" and parsed.hostname == allowed:
        return url
    return default


@billing_router.get("/plans")
async def list_plans():
    """Public: the plans an agent can check out."""
    return {
        "enabled": billing.billing_active(),
        "plans": [
            {
                "id": plan,
                "description": description,
                "metered": plan in settings.billing_metered_plans,
                "available": plan in settings.stripe_plan_prices,
            }
            for plan, description in settings.billing_plan_descriptions.items()
        ],
        "metered_events": sorted(settings.stripe_meter_events),
    }


@billing_router.get("/account")
def get_billing_account(auth_user: AuthUser = Depends(get_auth_user)):
    with get_session() as session:
        company = _company(auth_user, session)
        account = billing.get_or_create_account(session, company.vat_number)
        return {
            "enabled": billing.billing_active(),
            "vat_number": company.vat_number,
            "mode": account.billing_mode,
            "plan": account.plan,
            "status": account.status,
        }


@billing_router.get("/usage")
def get_usage(
    days: int = Query(default=30, ge=1, le=366),
    include_events: bool = False,
    auth_user: AuthUser = Depends(get_auth_user),
):
    """Metered usage for the caller's company (recorded on every instance)."""
    since = datetime.now(timezone.utc) - timedelta(days=days)
    with get_session() as session:
        company = _company(auth_user, session)
        summary = billing.usage_summary(session, company.vat_number, since)
        if include_events:
            summary["events"] = [
                {
                    "id": e.id,
                    "metric": e.metric,
                    "quantity": e.quantity,
                    "created_at": e.created_at,
                    "reported": e.reported_at is not None,
                    "api_key_id": e.api_key_id,
                    "oauth_client_id": e.oauth_client_id,
                    "details": e.details,
                }
                for e in billing.recent_events(session, company.vat_number)
            ]
        return summary


def _checkout(auth_user: AuthUser, request: CheckoutRequest) -> str:
    import stripe

    stripe.api_key = settings.stripe_secret_key
    prices = settings.stripe_plan_prices.get(request.plan)
    if not prices:
        raise HTTPException(status_code=422, detail=f"Unknown or unavailable plan {request.plan}")

    with get_session() as session:
        company = _company(auth_user, session)
        account = billing.get_or_create_account(session, company.vat_number)
        customer_id = billing.ensure_stripe_customer(
            session, account, email=auth_user.email, name=company.name
        )
        line_items = []
        for price_id in prices:
            price = stripe.Price.retrieve(price_id)
            recurring = getattr(price, "recurring", None)
            if recurring is not None and getattr(recurring, "usage_type", None) == "metered":
                line_items.append({"price": price_id})
            else:
                line_items.append({"price": price_id, "quantity": 1})

        metadata = {"company_vat_number": company.vat_number, "plan": request.plan}
        checkout = stripe.checkout.Session.create(
            mode="subscription",
            customer=customer_id,
            client_reference_id=company.vat_number,
            line_items=line_items,
            metadata=metadata,
            subscription_data={"metadata": metadata},
            success_url=_safe_redirect(request.success_url, settings.billing_success_url),
            cancel_url=_safe_redirect(request.cancel_url, settings.billing_cancel_url),
        )
        return checkout.url


@billing_router.post("/checkout")
async def create_checkout(
    request: CheckoutRequest, auth_user: AuthUser = Depends(get_auth_user)
):
    """Return a Stripe Checkout URL. A human opens it and pays; the webhook then
    activates the plan, and metered usage starts flowing to Stripe."""
    _require_billing()
    try:
        url = await asyncio.to_thread(_checkout, auth_user, request)
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Checkout creation failed: %s", exc)
        raise HTTPException(status_code=502, detail="Could not create a checkout session")
    return {"checkout_url": url, "plan": request.plan}


def _portal(auth_user: AuthUser) -> str:
    import stripe

    stripe.api_key = settings.stripe_secret_key
    with get_session() as session:
        company = _company(auth_user, session)
        account = billing.get_or_create_account(session, company.vat_number)
        if not account.stripe_customer_id:
            raise HTTPException(status_code=409, detail="No billing customer yet; check out first")
        portal = stripe.billing_portal.Session.create(
            customer=account.stripe_customer_id,
            return_url=settings.billing_success_url,
        )
        return portal.url


@billing_router.post("/portal")
async def create_portal(auth_user: AuthUser = Depends(get_auth_user)):
    _require_billing()
    try:
        url = await asyncio.to_thread(_portal, auth_user)
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Billing portal creation failed: %s", exc)
        raise HTTPException(status_code=502, detail="Could not open the billing portal")
    return {"portal_url": url}
