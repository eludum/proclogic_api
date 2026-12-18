"""End-to-end tests for agent access: OAuth tokens, API keys, provisioning and
metered billing.

They run the real app against a real (throwaway) PostgreSQL; Clerk, Stripe and
OpenAI are faked. Point POSTGRES_CON_URL at an empty database you can write to,
plus the other required settings (any value works for the external services):

    OPENAI_API_KEY=x PUBPROC_CLIENT_ID=x PUBPROC_CLIENT_SECRET=x \\
    PUBPROC_SERVER=http://x PUBPROC_TOKEN_URL=http://x CLERK_SECRET_KEY=x \\
    POSTGRES_CON_URL=postgresql://user@localhost:5432/proclogic_test \\
    LOG_HEARTBEAT_SECONDS=0 pytest tests/

Redis is optional: every cache read/write here already tolerates its absence.
"""

import time
import uuid
from types import SimpleNamespace

import pytest
from anyio.from_thread import start_blocking_portal
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import select, text

from app.config.postgres import get_session
from app.config.settings import settings
from app.models.agent_models import BillingAccount, UsageEvent
from app.util.alembic_runner import run_migration

ADMIN_KEY = "test-admin-key"

# token -> (user_id, email, kind)
TOKENS = {}


def make_user(kind="session"):
    uid = "user_" + uuid.uuid4().hex[:10]
    email = f"{uid}@proclogic-test.be"
    token = f"{kind}-{uid}"
    TOKENS[token] = (uid, email, kind)
    return token, uid, email


@pytest.fixture(scope="session", autouse=True)
def database():
    run_migration()
    yield


@pytest.fixture(autouse=True)
def fakes(monkeypatch):
    import app.util.clerk as clerk
    import app.routers.agent_access as agent_access

    def fake_decode(token):
        if token.startswith("oat_"):
            raise AssertionError("opaque tokens must not be decoded as JWT")
        if token not in TOKENS:
            raise clerk.unauthorized("Invalid token")
        uid, _email, kind = TOKENS[token]
        payload = {"sub": uid}
        if kind == "oauthjwt":
            payload["client_id"] = "client_claude"
        return payload

    def fake_email(user_id):
        for uid, email, _kind in TOKENS.values():
            if uid == user_id:
                return email
        raise HTTPException(status_code=404, detail="User not found")

    def fake_opaque(token):
        if token not in TOKENS:
            raise clerk.unauthorized("OAuth access token is not valid")
        uid, _email, _kind = TOKENS[token]
        return {"sub": uid, "client_id": "client_chatgpt", "scopes": ["profile", "email"]}

    monkeypatch.setattr(clerk, "decode_token", fake_decode)
    monkeypatch.setattr(clerk, "_user_email", fake_email)
    monkeypatch.setattr(clerk, "_verify_opaque_oauth", fake_opaque)
    monkeypatch.setattr(agent_access, "_mark_onboarded", lambda user_id: None)
    monkeypatch.setattr(agent_access, "_start_recommendations", lambda vat: None)
    monkeypatch.setattr(
        agent_access, "_find_or_create_clerk_user", lambda req: "user_admin_" + req.email.split("@")[0]
    )
    monkeypatch.setattr(settings, "provisioning_admin_key", ADMIN_KEY)
    monkeypatch.setattr(settings, "billing_enabled", False)


@pytest.fixture
def client():
    from app.main import proclogic

    test_client = TestClient(proclogic)
    # One event loop for the whole test, like a real server. By default each request
    # gets its own, and closing it cancels the fire-and-forget usage reporting.
    with start_blocking_portal() as portal:
        test_client.portal = portal
        yield test_client
        test_client.portal = None


def new_vat():
    return "BE0" + str(uuid.uuid4().int)[:9]


def signup(client, token, vat=None, **extra):
    body = {
        "company_name": "Agent Test BV",
        "vat_number": vat or new_vat(),
        "summary_activities": "wegenwerken en riolering",
        **extra,
    }
    return client.post(
        "/provisioning/signup", json=body, headers={"Authorization": f"Bearer {token}"}
    )


def wait_for(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(0.05)
    return predicate()


def usage(vat, metric=None):
    with get_session() as session:
        q = select(UsageEvent).where(UsageEvent.company_vat_number == vat)
        if metric:
            q = q.where(UsageEvent.metric == metric)
        return list(session.scalars(q).all())


# --- Discovery ---------------------------------------------------------------


def test_protected_resource_metadata(client):
    body = client.get("/.well-known/oauth-protected-resource").json()
    assert body["resource"] == settings.public_api_base_url
    assert body["authorization_servers"] == [settings.oauth_authorization_server]
    # Must be scopes the authorization server knows, or client logins fail.
    assert body["scopes_supported"] == ["openid", "profile", "email"]

    mcp = client.get("/.well-known/oauth-protected-resource/mcp").json()
    assert mcp["resource"].endswith("/mcp")


def test_agent_manifest(client):
    body = client.get("/.well-known/agent.json").json()
    assert body["mcp"]["url"].endswith("/mcp")
    assert "provisioning" in body and "billing" in body


def test_missing_token_is_401_with_discovery_header(client):
    response = client.get("/api-keys")
    assert response.status_code == 401
    assert "resource_metadata=" in response.headers["www-authenticate"]


def test_mcp_401_points_at_mcp_metadata(client):
    response = client.post("/mcp/", json={})
    assert response.status_code == 401
    assert "oauth-protected-resource/mcp" in response.headers["www-authenticate"]


# --- Self-service signup and API keys ------------------------------------------


def test_oauth_agent_signup_then_api_key_works(client):
    token, uid, email = make_user("oauthjwt")
    vat = new_vat()
    response = signup(client, token, vat)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["vat_number"] == vat
    secret = body["api_key"]["secret"]
    assert secret.startswith("plk_")
    assert body["api_key"]["created_by"] == "oauth:client_claude"

    # The key authenticates as the same user and company.
    me = client.get("/billing/account", headers={"Authorization": f"Bearer {secret}"})
    assert me.status_code == 200, me.text
    assert me.json()["vat_number"] == vat

    # Agent requests are metered, human sessions are not.
    assert wait_for(lambda: usage(vat, "api_request"))


def test_signup_is_idempotent_for_same_user_and_vat(client):
    token, _uid, _email = make_user("oauthjwt")
    vat = new_vat()
    assert signup(client, token, vat).status_code == 201
    again = signup(client, token, vat)
    assert again.status_code == 201
    assert again.json()["vat_number"] == vat


def test_cannot_claim_existing_vat(client):
    owner, _, _ = make_user("oauthjwt")
    vat = new_vat()
    assert signup(client, owner, vat).status_code == 201
    intruder, _, _ = make_user("oauthjwt")
    response = signup(client, intruder, vat)
    assert response.status_code == 409


def test_opaque_oauth_token_signup(client):
    token, _uid, _email = make_user("oat")
    token_opaque = "oat_" + token
    TOKENS[token_opaque] = TOKENS[token]
    response = signup(client, token_opaque)
    assert response.status_code == 201, response.text
    assert response.json()["api_key"]["created_by"] == "oauth:client_chatgpt"


def test_api_key_cannot_mint_keys_or_sign_up(client):
    token, _, _ = make_user("oauthjwt")
    secret = signup(client, token).json()["api_key"]["secret"]
    auth = {"Authorization": f"Bearer {secret}"}
    assert client.post("/api-keys", json={"name": "x"}, headers=auth).status_code == 403
    assert signup(client, secret).status_code == 403


def test_read_only_key_cannot_write(client):
    token, _, _ = make_user("session")
    vat = new_vat()
    assert signup(client, token, vat).status_code == 201
    human = {"Authorization": f"Bearer {token}"}
    created = client.post("/api-keys", json={"name": "ro", "scopes": ["read"]}, headers=human)
    assert created.status_code == 201, created.text
    assert created.json()["created_by"] == "user"
    ro = {"Authorization": f"Bearer {created.json()['secret']}"}

    assert client.get("/api-keys", headers=ro).status_code == 200
    denied = client.post("/billing/checkout", json={"plan": "agent"}, headers=ro)
    assert denied.status_code == 403
    assert "insufficient_scope" in denied.headers["www-authenticate"]


def test_revoked_key_is_rejected(client):
    token, _, _ = make_user("session")
    body = signup(client, token).json()
    human = {"Authorization": f"Bearer {token}"}
    key = {"Authorization": f"Bearer {body['api_key']['secret']}"}
    assert client.get("/api-keys", headers=key).status_code == 200
    assert client.delete(f"/api-keys/{body['api_key']['id']}", headers=human).status_code == 200
    assert client.get("/api-keys", headers=key).status_code == 401


def test_unknown_scope_rejected(client):
    token, _, _ = make_user("session")
    signup(client, token)
    response = client.post(
        "/api-keys",
        json={"scopes": ["admin"]},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 422


def test_secret_is_never_stored(client):
    token, _, _ = make_user("session")
    secret = signup(client, token).json()["api_key"]["secret"]
    with get_session() as session:
        found = session.execute(
            text("SELECT count(*) FROM api_keys WHERE key_hash = :s OR prefix = :s"),
            {"s": secret},
        ).scalar()
    assert found == 0


# --- Admin provisioning ------------------------------------------------------


def test_admin_provisioning_requires_key(client):
    body = {"email": "a@proclogic-test.be", "company_name": "X", "vat_number": new_vat()}
    assert client.post("/provisioning/accounts", json=body).status_code == 401
    assert (
        client.post(
            "/provisioning/accounts", json=body, headers={"X-Admin-Key": "wrong"}
        ).status_code
        == 401
    )


def test_admin_provisioning_disabled_without_key(client, monkeypatch):
    monkeypatch.setattr(settings, "provisioning_admin_key", "")
    body = {"email": "a@proclogic-test.be", "company_name": "X", "vat_number": new_vat()}
    response = client.post(
        "/provisioning/accounts", json=body, headers={"X-Admin-Key": ""}
    )
    assert response.status_code == 404


def test_admin_provision_suspend_reinstate(client):
    vat = new_vat()
    email = f"admin-{uuid.uuid4().hex[:8]}@proclogic-test.be"
    admin = {"X-Admin-Key": ADMIN_KEY}
    response = client.post(
        "/provisioning/accounts",
        json={
            "email": email,
            "company_name": "Managed Client NV",
            "vat_number": vat.lower().replace("be", "BE ", 1),  # normalised
            "plan": "agent",
        },
        headers=admin,
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["vat_number"] == vat
    assert body["billing"]["mode"] == "metered"
    key = {"Authorization": f"Bearer {body['api_key']['secret']}"}
    assert client.get("/billing/usage", headers=key).status_code == 200

    detail = client.get(f"/provisioning/accounts/{vat}", headers=admin).json()
    assert detail["billing"]["plan"] == "agent"
    assert len(detail["api_keys"]) == 1

    suspended = client.post(f"/provisioning/accounts/{vat}/suspend", headers=admin).json()
    assert suspended["revoked_api_keys"] == 1
    assert client.get("/billing/usage", headers=key).status_code == 401

    assert (
        client.post(f"/provisioning/accounts/{vat}/reinstate", headers=admin).json()["status"]
        == "active"
    )


# --- Billing -----------------------------------------------------------------


class FakeStripe:
    def __init__(self):
        self.meter_events = []
        self.fail_meter = False
        self.checkouts = []

    def install(self, monkeypatch):
        import stripe

        fake = self

        def meter_create(**kwargs):
            if fake.fail_meter:
                raise stripe.APIConnectionError("stripe down")
            fake.meter_events.append(kwargs)
            return SimpleNamespace(**kwargs)

        def customer_create(**kwargs):
            return SimpleNamespace(id="cus_" + uuid.uuid4().hex[:10])

        def price_retrieve(price_id):
            usage_type = "metered" if "metered" in price_id else "licensed"
            return SimpleNamespace(recurring=SimpleNamespace(usage_type=usage_type))

        def checkout_create(**kwargs):
            fake.checkouts.append(kwargs)
            return SimpleNamespace(url="https://checkout.stripe.test/c/" + uuid.uuid4().hex)

        monkeypatch.setattr(stripe.billing.MeterEvent, "create", staticmethod(meter_create))
        monkeypatch.setattr(stripe.Customer, "create", staticmethod(customer_create))
        monkeypatch.setattr(stripe.Price, "retrieve", staticmethod(price_retrieve))
        monkeypatch.setattr(stripe.checkout.Session, "create", staticmethod(checkout_create))


@pytest.fixture
def stripe_on(monkeypatch):
    fake = FakeStripe()
    fake.install(monkeypatch)
    monkeypatch.setattr(settings, "billing_enabled", True)
    monkeypatch.setattr(settings, "stripe_secret_key", "sk_test_fake")
    monkeypatch.setattr(
        settings, "stripe_plan_prices", {"agent": ["price_base", "price_metered_calls"]}
    )
    return fake


def test_plans_are_public(client):
    body = client.get("/billing/plans").json()
    assert any(p["id"] == "agent" and p["metered"] for p in body["plans"])


def test_checkout_disabled_without_billing(client):
    token, _, _ = make_user("session")
    signup(client, token)
    response = client.post(
        "/billing/checkout", json={"plan": "agent"}, headers={"Authorization": f"Bearer {token}"}
    )
    assert response.status_code == 404


def test_agent_checkout_and_realtime_meter_events(client, stripe_on):
    token, _, _ = make_user("oauthjwt")
    body = signup(client, token).json()
    vat = body["vat_number"]
    key = {"Authorization": f"Bearer {body['api_key']['secret']}"}

    response = client.post(
        "/billing/checkout",
        json={"plan": "agent", "success_url": "https://evil.example/steal"},
        headers=key,
    )
    assert response.status_code == 200, response.text
    assert response.json()["checkout_url"].startswith("https://checkout.stripe.test/")
    checkout = stripe_on.checkouts[-1]
    assert checkout["metadata"] == {"company_vat_number": vat, "plan": "agent"}
    assert checkout["success_url"] == settings.billing_success_url  # not evil
    assert {"price": "price_metered_calls"} in checkout["line_items"]
    assert {"price": "price_base", "quantity": 1} in checkout["line_items"]

    # What the webhook does once the human has paid.
    from app.services import billing

    with get_session() as session:
        account = session.get(BillingAccount, vat)
        billing.apply_subscription(
            session,
            company_vat_number=vat,
            customer_id=account.stripe_customer_id,
            subscription_id="sub_123" + vat,
            status="active",
            plan="agent",
        )

    before = len(stripe_on.meter_events)
    assert client.get("/billing/account", headers=key).json()["mode"] == "metered"
    assert wait_for(lambda: len(stripe_on.meter_events) > before)
    event = stripe_on.meter_events[-1]
    assert event["event_name"] == "proclogic_api_request"
    assert event["identifier"].startswith("ue_")
    assert event["payload"]["value"] == "1"


def test_failed_meter_events_are_retried(client, stripe_on):
    from app.services import billing

    token, _, _ = make_user("oauthjwt")
    body = signup(client, token).json()
    vat = body["vat_number"]
    with get_session() as session:
        account = billing.get_or_create_account(session, vat)
        account.billing_mode = "metered"
        account.stripe_customer_id = "cus_retry_" + vat
        session.commit()

    stripe_on.fail_meter = True
    key = {"Authorization": f"Bearer {body['api_key']['secret']}"}
    client.get("/billing/account", headers=key)
    assert wait_for(
        lambda: [e for e in usage(vat, "api_request") if e.report_attempts >= 1]
    )

    stripe_on.fail_meter = False
    assert billing.flush_unreported() >= 1
    assert all(e.reported_at is not None for e in usage(vat, "api_request"))


def test_cancelled_subscription_blocks_agents_not_humans(client, stripe_on):
    from app.services import billing

    token, _, _ = make_user("session")
    body = signup(client, token).json()
    vat = body["vat_number"]
    with get_session() as session:
        billing.apply_subscription(
            session,
            company_vat_number=vat,
            customer_id="cus_c_" + vat,
            subscription_id="sub_c_" + vat,
            status="active",
            plan="agent",
        )
        billing.update_status_by_subscription(session, "sub_c_" + vat, "canceled")

    key = {"Authorization": f"Bearer {body['api_key']['secret']}"}
    assert client.get("/kanban/board", headers=key).status_code == 402
    # Billing stays reachable so the agent can resume the plan.
    assert client.get("/billing/account", headers=key).status_code == 200
    human = {"Authorization": f"Bearer {token}"}
    assert client.get("/kanban/board", headers=human).status_code != 402


def test_free_allowance_then_402_but_billing_reachable(client, stripe_on, monkeypatch):
    monkeypatch.setattr(
        settings, "billing_free_allowance", {"api_request": 3, "mcp_tool_call": 250, "ai_message": 25}
    )
    token, _, _ = make_user("oauthjwt")
    body = signup(client, token).json()
    vat = body["vat_number"]
    key = {"Authorization": f"Bearer {body['api_key']['secret']}"}

    for _ in range(3):
        assert client.get("/kanban/board", headers=key).status_code != 402
    assert wait_for(lambda: len(usage(vat, "api_request")) >= 3)

    blocked = client.get("/kanban/board", headers=key)
    assert blocked.status_code == 402
    assert "allowance" in blocked.json()["detail"]
    # The way out stays open.
    assert client.get("/billing/account", headers=key).status_code == 200
    assert client.post("/billing/checkout", json={"plan": "agent"}, headers=key).status_code == 200


def test_admin_plan_lifts_allowance(client, stripe_on, monkeypatch):
    monkeypatch.setattr(
        settings, "billing_free_allowance", {"api_request": 1, "mcp_tool_call": 250, "ai_message": 25}
    )
    token, _, _ = make_user("oauthjwt")
    body = signup(client, token).json()
    vat = body["vat_number"]
    key = {"Authorization": f"Bearer {body['api_key']['secret']}"}
    client.get("/kanban/board", headers=key)
    assert wait_for(lambda: usage(vat, "api_request"))
    assert client.get("/kanban/board", headers=key).status_code == 402

    plan = client.post(
        f"/provisioning/accounts/{vat}/plan",
        json={"plan": "managed"},
        headers={"X-Admin-Key": ADMIN_KEY},
    )
    assert plan.status_code == 200, plan.text
    assert plan.json()["mode"] == "subscription"
    assert client.get("/kanban/board", headers=key).status_code != 402
