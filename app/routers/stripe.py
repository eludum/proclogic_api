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

    # Ensure idempotency: check if this session_id has already been fulfilled
    # to prevent duplicate processing

    with Clerk(bearer_auth=settings.clerk_secret_key) as clerk:

        # Create Clerk user
        invitation = clerk.invitations.create(
            request=CreateInvitationRequestBody(
                # TODO: add subscription, add stripe session somewhere to keep track he
                email_address=session.customer_details.email,
                public_metadata={"onboardingComplete": False},
            )
        )

        if not invitation:
            logging.error(
                f"Failed to create Clerk invitation for {session.customer_details.email}"
            )
            return False

        # TODO: send custom receipt emails
        # - Save payment details and line items to your database
        # differentiate between subscription types

    return


