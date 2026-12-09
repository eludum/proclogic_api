"""API keys and account provisioning.

Two ways to get an account without clicking through the web app:

- **Self-service, by an agent acting for a user.** The agent connects with
  OAuth (the user signs up or logs in on the consent screen, so a human has
  agreed to the terms), then calls ``POST /provisioning/signup`` to create the
  company and receive an API key it can keep using headlessly.

- **With the admin key.** ``POST /provisioning/accounts`` creates the Clerk
  user, the company, its billing account and a first API key in one call. Meant
  for partners, resellers and our own onboarding of managed clients.
"""

import asyncio
import hmac
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, EmailStr, Field

import app.crud.company as crud_company
from app.config.postgres import get_session
from app.config.settings import settings
from app.schemas.company_schemas import CompanySchema, SectorSchema
from app.services import billing
from app.util import api_keys
from app.util.clerk import AuthUser, get_auth_user, get_clerk_client

logger = logging.getLogger(__name__)

agent_access_router = APIRouter(tags=["agent access"])


# --- Schemas -----------------------------------------------------------------


class ApiKeyOut(BaseModel):
    id: str
    name: str
    prefix: str
    scopes: List[str]
    created_by: str
    created_at: Optional[datetime] = None
    expires_at: Optional[datetime] = None
    last_used_at: Optional[datetime] = None
    revoked_at: Optional[datetime] = None


class ApiKeyCreated(ApiKeyOut):
    secret: str = Field(description="Shown once. Store it now.")


class CreateApiKeyRequest(BaseModel):
    name: str = Field(default="agent", max_length=100)
    scopes: Optional[List[str]] = Field(
        default=None, description="Subset of read, write, billing. Default read+write."
    )
    expires_in_days: Optional[int] = Field(default=None, ge=1, le=3650)


class CompanyDetails(BaseModel):
    company_name: str = Field(max_length=300)
    vat_number: str = Field(description="e.g. BE0123456789")
    summary_activities: str = ""
    operating_regions: List[str] = Field(default_factory=list)
    interested_sectors: List[SectorSchema] = Field(default_factory=list)
    number_of_employees: int = 1


class SignupRequest(CompanyDetails):
    api_key_name: str = "agent"
    api_key_scopes: Optional[List[str]] = None


class ProvisionAccountRequest(CompanyDetails):
    email: EmailStr
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    plan: Optional[str] = Field(
        default=None, description="Billing plan; see GET /billing/plans"
    )
    api_key_name: str = "default"
    api_key_scopes: Optional[List[str]] = None


class ProvisionedAccount(BaseModel):
    vat_number: str
    company_name: str
    user_id: str
    email: str
    api_key: ApiKeyCreated
    api_base_url: str
    mcp_url: str
    billing: Dict[str, Any]


# --- Helpers -----------------------------------------------------------------


def _key_out(record) -> ApiKeyOut:
    return ApiKeyOut(
        id=record.id,
        name=record.name,
        prefix=record.prefix,
        scopes=list(record.scopes),
        created_by=record.created_by,
        created_at=record.created_at,
        expires_at=record.expires_at,
        last_used_at=record.last_used_at,
        revoked_at=record.revoked_at,
    )


def _created(issued: api_keys.IssuedKey) -> ApiKeyCreated:
    return ApiKeyCreated(**_key_out(issued.record).model_dump(), secret=issued.secret)


VAT_RE = re.compile(r"^[A-Z]{2}[0-9A-Z]{2,13}$")


def _normalise_vat(vat: str) -> str:
    cleaned = re.sub(r"[\s.\-]", "", vat).upper()
    if not VAT_RE.match(cleaned):
        raise HTTPException(status_code=422, detail="vat_number is not a valid VAT number")
    return cleaned


def _company_for(auth_user: AuthUser, session):
    if not auth_user.email:
        raise HTTPException(status_code=400, detail="User email not available")
    company = crud_company.get_company_by_email(email=auth_user.email, session=session)
    if company is None:
        raise HTTPException(
            status_code=404,
            detail="No company for this user yet. POST /provisioning/signup first.",
        )
    return company


def _issue(session, *, company_vat: str, user_id: str, email: str, created_by: str,
           name: str, scopes: Optional[List[str]], expires_in_days: Optional[int] = None):
    if api_keys.count_active_keys(session, company_vat) >= settings.api_key_max_per_company:
        raise HTTPException(
            status_code=409,
            detail=f"This company already has {settings.api_key_max_per_company} "
            "active API keys. Revoke one first.",
        )
    try:
        return api_keys.issue_key(
            session,
            name=name,
            user_id=user_id,
            email=email,
            company_vat_number=company_vat,
            created_by=created_by,
            scopes=scopes,
            expires_in_days=expires_in_days,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))


def _create_company(details: CompanyDetails, vat: str, email: str, session):
    """Create the company, or return it if this email already owns this VAT."""
    owned = crud_company.get_company_by_email(email=email, session=session)
    if owned is not None:
        if owned.vat_number != vat:
            raise HTTPException(
                status_code=409,
                detail=f"{email} already belongs to company {owned.vat_number}",
            )
        return owned, False

    if crud_company.get_company_by_vat_number(vat_number=vat, session=session):
        # Joining an existing company is an invitation from one of its users,
        # never something an outsider can claim by knowing the VAT number.
        raise HTTPException(
            status_code=409,
            detail="A company with this VAT number already exists. Ask one of its "
            "users to invite you (POST /users/invite).",
        )

    company = crud_company.create_company(
        company_schema=CompanySchema(
            vat_number=vat,
            name=details.company_name,
            emails=[email],
            summary_activities=details.summary_activities,
            operating_regions=details.operating_regions,
            interested_sectors=details.interested_sectors,
            number_of_employees=details.number_of_employees,
        ),
        session=session,
    )
    if company is None:
        raise HTTPException(status_code=500, detail="Failed to create company")
    return company, True


def _start_recommendations(vat: str) -> None:
    # Same post-onboarding step as POST /company/, so an agent-provisioned
    # company gets its recommended tenders like one created in the web app.
    from app.routers.company import (
        _background_tasks,
        generate_recommendations_for_new_company,
    )

    task = asyncio.create_task(generate_recommendations_for_new_company(company_vat_number=vat))
    _background_tasks.add(task)
    task.add_done_callback(_background_tasks.discard)


def _mark_onboarded(user_id: str) -> None:
    """Skip the web app's onboarding wizard: the company already exists."""
    try:
        with get_clerk_client() as clerk:
            clerk.users.update_metadata(
                user_id=user_id, public_metadata={"onboardingComplete": True}
            )
    except Exception as exc:
        logger.warning("Could not mark %s onboarded in Clerk: %s", user_id, exc)


def _find_or_create_clerk_user(req: ProvisionAccountRequest) -> str:
    with get_clerk_client() as clerk:
        existing = clerk.users.list(request={"email_address": [str(req.email)]})
        if existing:
            return existing[0].id
        user = clerk.users.create(
            email_address=[str(req.email)],
            first_name=req.first_name,
            last_name=req.last_name,
            # Passwordless: they sign in with an email code or a social login.
            skip_password_requirement=True,
            # The live instance requires a first and last name. A partner or
            # agent often only has an email; Clerk asks for the rest at first
            # sign-in instead of refusing the account here.
            skip_user_requirement=not (req.first_name and req.last_name),
            public_metadata={"onboardingComplete": True},
        )
        return user.id


def _billing_view(account) -> Dict[str, Any]:
    return {
        "enabled": billing.billing_active(),
        "mode": account.billing_mode,
        "plan": account.plan,
        "status": account.status,
        "has_payment_method_on_file": bool(account.stripe_subscription_id),
    }


def _response(company, user_id: str, email: str, issued, account) -> ProvisionedAccount:
    base = settings.public_api_base_url.rstrip("/")
    return ProvisionedAccount(
        vat_number=company.vat_number,
        company_name=company.name,
        user_id=user_id,
        email=email,
        api_key=_created(issued),
        api_base_url=base,
        mcp_url=base + "/mcp",
        billing=_billing_view(account),
    )


async def require_admin_key(x_admin_key: Optional[str] = Header(default=None)) -> None:
    configured = settings.provisioning_admin_key
    if not configured:
        # Not configured on this instance: pretend the endpoint is not there.
        raise HTTPException(status_code=404, detail="Not Found")
    if not x_admin_key or not hmac.compare_digest(x_admin_key, configured):
        raise HTTPException(status_code=401, detail="Invalid admin key")


# --- API keys (for the signed-in user or an OAuth client) --------------------


@agent_access_router.get("/api-keys", response_model=List[ApiKeyOut])
def list_api_keys(auth_user: AuthUser = Depends(get_auth_user)):
    with get_session() as session:
        company = _company_for(auth_user, session)
        return [_key_out(k) for k in api_keys.list_keys(session, company.vat_number)]


@agent_access_router.post("/api-keys", response_model=ApiKeyCreated, status_code=201)
def create_api_key(
    request: CreateApiKeyRequest, auth_user: AuthUser = Depends(get_auth_user)
):
    if auth_user.auth_method == "api_key":
        raise HTTPException(
            status_code=403,
            detail="An API key cannot create API keys. Use a user session or OAuth token.",
        )
    created_by = (
        f"oauth:{auth_user.oauth_client_id}" if auth_user.auth_method == "oauth" else "user"
    )
    with get_session() as session:
        company = _company_for(auth_user, session)
        issued = _issue(
            session,
            company_vat=company.vat_number,
            user_id=auth_user.user_id,
            email=auth_user.email,
            created_by=created_by,
            name=request.name,
            scopes=request.scopes,
            expires_in_days=request.expires_in_days,
        )
        return _created(issued)


@agent_access_router.delete("/api-keys/{key_id}")
def revoke_api_key(key_id: str, auth_user: AuthUser = Depends(get_auth_user)):
    with get_session() as session:
        company = _company_for(auth_user, session)
        if not api_keys.revoke_key(session, key_id, company.vat_number):
            raise HTTPException(status_code=404, detail="API key not found")
    return {"revoked": key_id}


# --- Provisioning ------------------------------------------------------------


@agent_access_router.post(
    "/provisioning/signup", response_model=ProvisionedAccount, status_code=201
)
async def agent_signup(
    request: SignupRequest, auth_user: AuthUser = Depends(get_auth_user)
):
    """Create the caller's company and an API key in one step.

    Call it with the OAuth token you received when the user connected. Safe to
    repeat: if this user already owns this VAT number you get a fresh key for
    the existing company.
    """
    if auth_user.auth_method == "api_key":
        raise HTTPException(status_code=403, detail="Sign up with an OAuth token, not an API key")
    if not auth_user.email:
        raise HTTPException(status_code=400, detail="User email not available")

    vat = _normalise_vat(request.vat_number)
    with get_session() as session:
        company, created = _create_company(request, vat, auth_user.email, session)
        account = billing.get_or_create_account(session, company.vat_number)
        issued = _issue(
            session,
            company_vat=company.vat_number,
            user_id=auth_user.user_id,
            email=auth_user.email,
            created_by=(
                f"oauth:{auth_user.oauth_client_id}"
                if auth_user.auth_method == "oauth"
                else "user"
            ),
            name=request.api_key_name,
            scopes=request.api_key_scopes,
        )
        response = _response(company, auth_user.user_id, auth_user.email, issued, account)

    if created:
        await asyncio.to_thread(_mark_onboarded, auth_user.user_id)
        _start_recommendations(vat)
    return response


@agent_access_router.post(
    "/provisioning/accounts",
    response_model=ProvisionedAccount,
    status_code=201,
    dependencies=[Depends(require_admin_key)],
)
async def provision_account(request: ProvisionAccountRequest):
    """Admin: create user, company, billing account and first API key."""
    vat = _normalise_vat(request.vat_number)
    if request.plan and request.plan not in settings.billing_plan_descriptions:
        raise HTTPException(status_code=422, detail=f"Unknown plan {request.plan}")

    try:
        user_id = await asyncio.to_thread(_find_or_create_clerk_user, request)
    except Exception as exc:
        logger.error("Provisioning: Clerk user creation failed: %s", exc)
        raise HTTPException(status_code=502, detail="Could not create the user account")

    email = str(request.email)
    with get_session() as session:
        company, created = _create_company(request, vat, email, session)
        account = billing.get_or_create_account(session, company.vat_number)
        if request.plan:
            account.plan = request.plan
            account.billing_mode = (
                "metered" if request.plan in settings.billing_metered_plans else "subscription"
            )
            session.commit()
        if billing.billing_active():
            try:
                await asyncio.to_thread(
                    billing.ensure_stripe_customer,
                    session,
                    account,
                    email=email,
                    name=company.name,
                )
            except Exception as exc:
                logger.warning("Provisioning: Stripe customer not created: %s", exc)
        issued = _issue(
            session,
            company_vat=company.vat_number,
            user_id=user_id,
            email=email,
            created_by="admin",
            name=request.api_key_name,
            scopes=request.api_key_scopes,
        )
        response = _response(company, user_id, email, issued, account)

    if created:
        _start_recommendations(vat)
    return response


@agent_access_router.get(
    "/provisioning/accounts/{vat_number}", dependencies=[Depends(require_admin_key)]
)
def get_provisioned_account(vat_number: str):
    vat = _normalise_vat(vat_number)
    with get_session() as session:
        company = crud_company.get_company_by_vat_number(vat_number=vat, session=session)
        if company is None:
            raise HTTPException(status_code=404, detail="Company not found")
        account = billing.get_or_create_account(session, vat)
        since = datetime.now(timezone.utc) - timedelta(days=30)
        return {
            "vat_number": company.vat_number,
            "company_name": company.name,
            "emails": company.emails,
            "billing": _billing_view(account),
            "api_keys": [_key_out(k) for k in api_keys.list_keys(session, vat)],
            "usage_30d": billing.usage_summary(session, vat, since),
        }


@agent_access_router.post(
    "/provisioning/accounts/{vat_number}/suspend",
    dependencies=[Depends(require_admin_key)],
)
def suspend_account(vat_number: str):
    """Revoke every API key and refuse agent access until reinstated."""
    vat = _normalise_vat(vat_number)
    with get_session() as session:
        if crud_company.get_company_by_vat_number(vat_number=vat, session=session) is None:
            raise HTTPException(status_code=404, detail="Company not found")
        account = billing.get_or_create_account(session, vat)
        account.status = "suspended"
        session.commit()
        revoked = api_keys.revoke_all_keys(session, vat)
    return {"vat_number": vat, "status": "suspended", "revoked_api_keys": revoked}


class SetPlanRequest(BaseModel):
    plan: Optional[str] = Field(description="A plan from GET /billing/plans, or null for none")


@agent_access_router.post(
    "/provisioning/accounts/{vat_number}/plan",
    dependencies=[Depends(require_admin_key)],
)
def set_account_plan(vat_number: str, request: SetPlanRequest):
    """Admin: put a company on a plan by hand (e.g. Managed invoiced outside Stripe)."""
    vat = _normalise_vat(vat_number)
    if request.plan and request.plan not in settings.billing_plan_descriptions:
        raise HTTPException(status_code=422, detail=f"Unknown plan {request.plan}")
    with get_session() as session:
        if crud_company.get_company_by_vat_number(vat_number=vat, session=session) is None:
            raise HTTPException(status_code=404, detail="Company not found")
        account = billing.get_or_create_account(session, vat)
        account.plan = request.plan
        account.billing_mode = (
            "none"
            if not request.plan
            else "metered"
            if request.plan in settings.billing_metered_plans
            else "subscription"
        )
        session.commit()
        return _billing_view(account)


@agent_access_router.post(
    "/provisioning/accounts/{vat_number}/reinstate",
    dependencies=[Depends(require_admin_key)],
)
def reinstate_account(vat_number: str):
    vat = _normalise_vat(vat_number)
    with get_session() as session:
        account = billing.get_or_create_account(session, vat)
        account.status = "active"
        session.commit()
    return {"vat_number": vat, "status": "active"}
