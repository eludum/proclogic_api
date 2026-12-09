import asyncio
import logging

import stripe
from app.config.postgres import get_session
from app.config.settings import settings
from app.services import billing
from clerk_backend_api import Clerk, CreateInvitationRequestBody
from fastapi import APIRouter, Header, HTTPException, Request
from fastapi.responses import JSONResponse

stripe_router = APIRouter()


stripe.api_key = settings.stripe_secret_key
endpoint_secret = settings.stripe_webhook_secret


@stripe_router.post("/stripe/webhook")
async def stripe_webhook(request: Request, stripe_signature: str = Header(None)):
    payload = await request.body()
    try:
        event = stripe.Webhook.construct_event(
            payload=payload, sig_header=stripe_signature, secret=endpoint_secret
        )
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid payload")
    except stripe.SignatureVerificationError:
        raise HTTPException(status_code=400, detail="Invalid signature")

    event_type = event["type"]
    obj = event["data"]["object"]

    if event_type in [
        "checkout.session.completed",
        "checkout.session.async_payment_succeeded",
    ]:
        if _metadata(obj).get("company_vat_number"):
            # Started by POST /billing/checkout for an existing company.
            await asyncio.to_thread(activate_company_checkout, obj["id"])
        else:
            # The marketing site's payment links: invite the payer to Clerk.
            await fulfill_checkout(obj["id"])
    elif event_type in [
        "customer.subscription.updated",
        "customer.subscription.deleted",
        "customer.subscription.paused",
        "customer.subscription.resumed",
    ]:
        await asyncio.to_thread(sync_subscription_status, obj["id"], obj["status"])

    return JSONResponse(status_code=200, content={"status": "success"})


def _metadata(obj) -> dict:
    """Stripe objects stopped being dicts in stripe-python 13+, so metadata
    has to be converted before .get() works on it."""
    try:
        metadata = obj["metadata"]
    except (KeyError, TypeError):
        return {}
    if metadata is None:
        return {}
    return metadata.to_dict() if hasattr(metadata, "to_dict") else dict(metadata)


def activate_company_checkout(session_id: str) -> None:
    """Record the customer and subscription a /billing/checkout produced."""
    try:
        checkout = stripe.checkout.Session.retrieve(session_id)
    except stripe.StripeError as e:
        logging.error(f"Stripe error retrieving checkout {session_id}: {e}")
        return

    if checkout.payment_status not in ("paid", "no_payment_required"):
        return

    metadata = _metadata(checkout)
    status = "active"
    if checkout.subscription:
        try:
            status = stripe.Subscription.retrieve(checkout.subscription).status
        except stripe.StripeError as e:
            logging.warning(f"Could not read subscription {checkout.subscription}: {e}")

    with get_session() as session:
        billing.apply_subscription(
            session,
            company_vat_number=metadata["company_vat_number"],
            customer_id=checkout.customer,
            subscription_id=checkout.subscription,
            status=status,
            plan=metadata.get("plan"),
        )


def sync_subscription_status(subscription_id: str, status: str) -> None:
    with get_session() as session:
        billing.update_status_by_subscription(session, subscription_id, status)


async def fulfill_checkout(session_id: str):
    try:
        session = stripe.checkout.Session.retrieve(session_id, expand=["line_items"])
    except stripe.StripeError as e:
        logging.error(f"Stripe error occurred: {e}")
        return

    if session.payment_status != "paid":
        # Payment not completed; no fulfillment
        return

    email = session.customer_details.email
    managed = {
        "plan": "managed",
        "stripe_customer_id": session.customer,
        "stripe_subscription_id": session.subscription,
    }

    # Already a ProcLogic user with a company: attach the plan to it directly.
    if await asyncio.to_thread(_attach_managed_to_existing_company, email, managed):
        return

    # Otherwise invite them. The plan rides along in the invitation's public
    # metadata, and POST /company/ attaches it once onboarding creates the
    # company (see attach_pending_managed_plan).
    try:
        with Clerk(bearer_auth=settings.clerk_secret_key) as clerk:
            invitation = clerk.invitations.create(
                request=CreateInvitationRequestBody(
                    email_address=email,
                    public_metadata={"onboardingComplete": False, "managedPlan": managed},
                )
            )
    except Exception as e:
        logging.error(f"Failed to create Clerk invitation for {email}: {e}")
        return False

    if not invitation:
        logging.error(f"Failed to create Clerk invitation for {email}")
        return False
    return


def _attach_managed_to_existing_company(email: str, managed: dict) -> bool:
    from app.crud.company import get_company_by_email

    with get_session() as db:
        company = get_company_by_email(email=email, session=db)
        if company is None:
            return False
        billing.apply_subscription(
            db,
            company_vat_number=company.vat_number,
            customer_id=managed["stripe_customer_id"],
            subscription_id=managed["stripe_subscription_id"],
            status="active",
            plan="managed",
        )
        return True


def attach_pending_managed_plan(user_id: str, company_vat_number: str) -> None:
    """Called after onboarding creates a company: if the user bought Managed
    on the marketing site before signing up, record that plan now."""
    try:
        with Clerk(bearer_auth=settings.clerk_secret_key) as clerk:
            user = clerk.users.get(user_id=user_id)
        metadata = getattr(user, "public_metadata", None) or {}
        managed = metadata.get("managedPlan") if isinstance(metadata, dict) else None
        if not managed:
            return
        with get_session() as db:
            billing.apply_subscription(
                db,
                company_vat_number=company_vat_number,
                customer_id=managed.get("stripe_customer_id"),
                subscription_id=managed.get("stripe_subscription_id"),
                status="active",
                plan=managed.get("plan", "managed"),
            )
    except Exception as e:
        logging.warning(f"Could not attach a pending Managed plan for {user_id}: {e}")


