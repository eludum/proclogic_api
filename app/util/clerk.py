import asyncio
import hashlib
from typing import List, Optional
from fastapi import HTTPException, Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import jwt, jwk
from jose.exceptions import JWTError
from pydantic import BaseModel
import httpx
import logging
from clerk_backend_api import Clerk
from contextlib import contextmanager

from app.config.settings import settings


# auto_error=False: a missing header must be a 401 carrying the OAuth discovery
# hint (below), not FastAPI's bare 403.
security = HTTPBearer(auto_error=False)

PROTECTED_RESOURCE_METADATA_PATH = "/.well-known/oauth-protected-resource"


def www_authenticate(error: Optional[str] = None, resource_path: str = "") -> str:
    """RFC 6750 / RFC 9728 challenge pointing clients at our OAuth metadata.

    This header is how an MCP client or agent that has never heard of us finds
    out where to log in: it follows resource_metadata to the protected resource
    document, which names the authorization server.
    """
    url = (
        settings.public_api_base_url.rstrip("/")
        + PROTECTED_RESOURCE_METADATA_PATH
        + resource_path
    )
    value = f'Bearer resource_metadata="{url}"'
    if error:
        value += f', error="{error}"'
    return value


def unauthorized(detail: str, error: Optional[str] = "invalid_token") -> HTTPException:
    return HTTPException(
        status_code=401,
        detail=detail,
        headers={"WWW-Authenticate": www_authenticate(error)},
    )

# JWKS cache
_jwks_cache = None


class AuthUser(BaseModel):
    user_id: str
    email: Optional[str] = None
    # "session" (the web app's Clerk session JWT), "oauth" (an OAuth access
    # token issued to a third-party client) or "api_key".
    auth_method: str = "session"
    # None means unrestricted (a human session). Agents carry explicit scopes.
    scopes: Optional[List[str]] = None
    api_key_id: Optional[str] = None
    oauth_client_id: Optional[str] = None
    # Known up front for API keys; resolved from the email for OAuth callers.
    company_vat_number: Optional[str] = None

    @property
    def is_agent(self) -> bool:
        return self.auth_method != "session"

    def has_scope(self, scope: str) -> bool:
        return self.scopes is None or scope in self.scopes


async def warm_jwks_cache():
    """Pre-warm JWKS cache at startup - call this from lifespan"""
    global _jwks_cache
    if _jwks_cache is None:
        try:
            logging.info("Pre-warming JWKS cache from Clerk")
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.get(settings.clerk_jwks_url)
                if response.status_code == 200:
                    _jwks_cache = response.json()
                    logging.info("JWKS cache pre-warmed successfully")
                else:
                    logging.error(f"Failed to pre-warm JWKS: {response.status_code}")
        except Exception as e:
            logging.error(f"Error pre-warming JWKS cache: {str(e)}")


def get_jwks():
    """Get the JSON Web Key Set from Clerk (synchronous fallback)"""
    global _jwks_cache
    if _jwks_cache is None:
        logging.warning("JWKS cache miss - fetching synchronously (startup pre-warming may have failed)")
        import requests
        # Bounded: this runs on the event loop via the async get_auth_user
        # dependency, so an unbounded fetch would stall the whole worker.
        response = requests.get(settings.clerk_jwks_url, timeout=10)
        if response.status_code != 200:
            logging.error(f"Failed to get JWKS: {response.status_code}")
            raise HTTPException(
                status_code=500, detail="Failed to get authentication keys"
            )
        _jwks_cache = response.json()
    return _jwks_cache


def get_public_key(kid):
    """Get the public key for a specific key ID"""
    jwks = get_jwks()
    for key in jwks["keys"]:
        if key["kid"] == kid:
            return jwk.construct(key)
    # The kid comes out of the caller's own token, so an unknown one is a bad
    # request, not a server fault — WARNING, never ERROR (see decode_token).
    logging.warning(f"No key found for kid: {kid}")
    raise unauthorized("Invalid token")


def decode_token(token: str):
    """Decode and verify the JWT token.

    Nothing this function rejects is a server fault — every failure here is
    decided by bytes the caller sent. ProclogicErrorOccurred pages on any ERROR
    line, so logging a rejected token at ERROR meant an expired session, or any
    anonymous caller posting garbage, could put mail in the ops inbox: 31
    expiries between 00:16 and 00:18 on 2026-09-03 sent one such email. Token
    rejections are WARNING now, so they stay visible in Loki without paging.
    """
    try:
        # Get the key ID from the token headers
        headers = jwt.get_unverified_headers(token)
        kid = headers.get("kid")
        if not kid:
            logging.warning("No kid found in token headers")
            raise unauthorized("Invalid token format")

        # Get the public key
        public_key = get_public_key(kid)

        # Decode and verify the token
        return jwt.decode(
            token,
            public_key.to_pem().decode("utf-8"),
            algorithms=["RS256"],
        )
    except HTTPException:
        # Already a clean 401 from the two checks above. Without this arm it
        # fell through to `except Exception`, which relabelled it "Unexpected
        # error" and logged a SECOND line — so one malformed token produced two
        # distinct alert fingerprints, and the 401 detail was overwritten.
        raise
    except JWTError as e:
        # Includes ExpiredSignatureError, which is the ordinary case: the token
        # aged out and the client will refresh.
        logging.warning(f"JWT Error: {str(e)}")
        raise unauthorized(f"Token verification failed: {str(e)}")
    except Exception as e:
        # Genuinely unexpected — a malformed JWKS payload, a crypto backend
        # fault. That one is ours, so it stays at ERROR and still pages.
        logging.error(f"Unexpected error: {str(e)}")
        raise unauthorized("Authentication failed")


@contextmanager
def get_clerk_client():
    """Context manager for Clerk client to ensure proper cleanup"""
    with Clerk(bearer_auth=settings.clerk_secret_key) as clerk:
        yield clerk


# --- Token types ------------------------------------------------------------
#
# Three kinds of bearer token reach this API, and all of them end up as the
# same AuthUser, so every router, the MCP server and Procy work unchanged:
#
#   plk_...   our own API key (app/util/api_keys.py), for headless agents
#   oat_...   a Clerk opaque OAuth access token, verified against Clerk's API
#   eyJ...    a JWT: either the web app's session token, or a Clerk OAuth
#             access token in JWT form (typ "at+jwt" / has a client_id claim)

OPAQUE_OAUTH_PREFIX = "oat_"
OAUTH_VERIFY_CACHE_SECONDS = 60


def _cache_get(key: str):
    from app.config.redis_manager import get_redis_client
    import pickle

    try:
        cached = get_redis_client().get(key)
        return pickle.loads(cached) if cached else None
    except Exception as e:
        logging.warning(f"Redis cache read failed for {key}: {str(e)}")
        return None


def _cache_set(key: str, value, ttl: int) -> None:
    from app.config.redis_manager import get_redis_client
    import pickle

    try:
        get_redis_client().set(key, pickle.dumps(value), ex=ttl)
    except Exception as e:
        logging.warning(f"Redis cache write failed for {key}: {str(e)}")


def _user_email(user_id: str) -> str:
    """Primary email of a Clerk user, cached for an hour."""
    cache_key = f"clerk:user:{user_id}"
    cached = _cache_get(cache_key)
    if cached and cached.get("email"):
        return cached["email"]

    try:
        with get_clerk_client() as clerk:
            user = clerk.users.get(user_id=user_id)
            if not user:
                logging.error(f"User not found in Clerk: {user_id}")
                raise HTTPException(status_code=404, detail="User not found")

            email = None
            if user.email_addresses and len(user.email_addresses) > 0:
                for email_obj in user.email_addresses:
                    if getattr(email_obj, "primary", False):
                        email = email_obj.email_address
                        break
                if not email and user.email_addresses:
                    # Fallback to first email if no primary is marked
                    email = user.email_addresses[0].email_address
    except HTTPException:
        raise
    except Exception as e:
        logging.error(f"Error retrieving user data from Clerk: {str(e)}")
        # Don't return a user without an email
        raise HTTPException(status_code=500, detail="Failed to retrieve user email")

    if not email:
        logging.error(f"No email found for user: {user_id}")
        raise HTTPException(status_code=400, detail="User email not available")

    _cache_set(cache_key, {"user_id": user_id, "email": email}, 3600)
    return email


def _is_oauth_jwt(token: str, payload: dict) -> bool:
    try:
        typ = (jwt.get_unverified_headers(token).get("typ") or "").lower()
    except JWTError:
        typ = ""
    return typ in ("at+jwt", "application/at+jwt") or "client_id" in payload


def _scopes_from_claim(value) -> List[str]:
    if isinstance(value, str):
        return [s for s in value.split() if s]
    if isinstance(value, list):
        return [str(s) for s in value]
    return []


def _check_audience(aud) -> None:
    if not settings.oauth_audience:
        return
    audiences = aud if isinstance(aud, list) else [aud] if aud else []
    if settings.oauth_audience not in audiences:
        logging.warning("OAuth token rejected: audience %s", audiences)
        raise unauthorized("Token audience does not match this API")


def _verify_opaque_oauth(token: str) -> dict:
    """Ask Clerk whether an opaque OAuth access token is live."""
    cache_key = "clerk:oat:" + hashlib.sha256(token.encode()).hexdigest()
    cached = _cache_get(cache_key)
    if cached:
        return cached

    try:
        with get_clerk_client() as clerk:
            result = clerk.oauth_access_tokens.verify(access_token=token)
    except Exception as e:
        # Clerk answers a dead token with a 4xx, which the SDK raises.
        logging.warning(f"OAuth token rejected by Clerk: {str(e)}")
        raise unauthorized("OAuth access token is not valid")

    data = result.model_dump() if hasattr(result, "model_dump") else dict(result)
    if data.get("revoked") or data.get("expired") or not data.get("subject"):
        raise unauthorized("OAuth access token is expired or revoked")
    _check_audience(data.get("aud"))

    claims = {
        "sub": data["subject"],
        "client_id": data.get("client_id"),
        "scopes": data.get("scopes") or [],
    }
    _cache_set(cache_key, claims, OAUTH_VERIFY_CACHE_SECONDS)
    return claims


def _authenticate_api_key(token: str) -> AuthUser:
    from app.config.postgres import get_session
    from app.util.api_keys import verify_key

    with get_session() as session:
        record = verify_key(session, token)
    if record is None:
        raise unauthorized("API key is invalid, expired or revoked")
    return AuthUser(
        user_id=record.user_id,
        email=record.email,
        auth_method="api_key",
        scopes=list(record.scopes),
        api_key_id=record.id,
        company_vat_number=record.company_vat_number,
    )


def _resolve_company_vat(email: Optional[str]) -> Optional[str]:
    if not email:
        return None
    from app.config.postgres import get_session
    from app.crud.company import get_company_by_email

    with get_session() as session:
        company = get_company_by_email(email=email, session=session)
        return company.vat_number if company else None


async def authenticate_token(token: str) -> AuthUser:
    """Turn any supported bearer token into an AuthUser, or raise 401."""
    if not token:
        raise unauthorized("Authentication required", error=None)

    from app.util.api_keys import looks_like_api_key

    if looks_like_api_key(token):
        return await asyncio.to_thread(_authenticate_api_key, token)

    if token.startswith(OPAQUE_OAUTH_PREFIX):
        claims = await asyncio.to_thread(_verify_opaque_oauth, token)
        email = await asyncio.to_thread(_user_email, claims["sub"])
        return AuthUser(
            user_id=claims["sub"],
            email=email,
            auth_method="oauth",
            # Clerk's OAuth scopes are identity scopes (profile, email...);
            # they say nothing about our resources, so an OAuth grant gets the
            # same read/write a signed-in user has. The billing portal needs
            # the app itself or an API key minted with the billing scope.
            scopes=["read", "write"],
            oauth_client_id=claims.get("client_id"),
        )

    payload = decode_token(token)
    user_id = payload.get("sub")
    if not user_id:
        logging.warning("No user ID found in token payload")
        raise unauthorized("User ID not found in token")

    email = await asyncio.to_thread(_user_email, user_id)

    if _is_oauth_jwt(token, payload):
        _check_audience(payload.get("aud"))
        return AuthUser(
            user_id=user_id,
            email=email,
            auth_method="oauth",
            scopes=["read", "write"],
            oauth_client_id=payload.get("client_id") or payload.get("azp"),
        )

    return AuthUser(user_id=user_id, email=email)


def required_scope(request: Request) -> str:
    # The billing portal can change payment methods and cancel the plan, so it
    # needs an explicit grant. Starting a checkout only produces a payment link
    # a human still has to complete, so it is an ordinary write.
    if request.url.path.startswith("/billing/portal"):
        return "billing"
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return "read"
    return "write"


async def finish_agent_auth(
    auth_user: AuthUser, scope: str, allow_billing: bool = False
) -> AuthUser:
    """Scope check, company resolution, billing gate and metering for agents.

    Human sessions skip all of it: the web app is not metered per request.
    """
    if not auth_user.is_agent:
        return auth_user

    if not auth_user.has_scope(scope):
        raise HTTPException(
            status_code=403,
            detail=f"This credential lacks the '{scope}' scope",
            headers={"WWW-Authenticate": www_authenticate("insufficient_scope")},
        )

    if auth_user.company_vat_number is None:
        auth_user.company_vat_number = await asyncio.to_thread(
            _resolve_company_vat, auth_user.email
        )

    from app.services import billing

    reason = await asyncio.to_thread(
        billing.agent_access_blocked,
        auth_user.company_vat_number,
        allow_billing=allow_billing,
    )
    if reason == "inactive":
        raise HTTPException(
            status_code=402,
            detail="Billing for this account is not active. "
            "POST /billing/checkout to resume, or open the billing portal.",
        )
    if reason == "allowance":
        raise HTTPException(
            status_code=402,
            detail="This month's free agent allowance is used up. "
            "GET /billing/plans, then POST /billing/checkout with plan 'agent' "
            "(pay per use) or 'managed'.",
        )
    return auth_user


async def get_auth_user(
    request: Request,
    credentials: Optional[HTTPAuthorizationCredentials] = Depends(security),
) -> AuthUser:
    """FastAPI dependency: authenticate, enforce scope, meter agent requests."""
    if credentials is None or not credentials.credentials:
        raise unauthorized("Authentication required", error=None)

    auth_user = await authenticate_token(credentials.credentials)
    auth_user = await finish_agent_auth(
        auth_user,
        required_scope(request),
        # Billing and key management stay reachable past the free allowance,
        # or an agent that ran out could never pay.
        allow_billing=request.url.path.startswith(("/billing", "/api-keys")),
    )

    if auth_user.is_agent:
        from app.services import billing

        billing.record_usage_for(
            auth_user, "api_request", method=request.method, path=request.url.path
        )
    return auth_user
