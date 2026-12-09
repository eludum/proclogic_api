"""Discovery documents for OAuth clients and agents.

An MCP client (Claude, ChatGPT, Cursor...) or an autonomous agent that hits a
protected endpoint without a token gets a 401 whose WWW-Authenticate header
points here. From these documents it learns, without any ProcLogic-specific
code:

- which authorization server to send the user to (RFC 9728),
- that server's endpoints, including dynamic client registration (RFC 8414,
  mirrored from the authorization server for clients that look on our origin),
- how to provision an account, mint an API key and pay (/.well-known/agent.json).
"""

import logging
import time
from typing import Any, Dict, Optional

import httpx
from fastapi import APIRouter, HTTPException

from app.config.settings import settings

logger = logging.getLogger(__name__)

wellknown_router = APIRouter(tags=["discovery"])

# Scopes of our own API keys. NOT advertised as OAuth scopes: MCP clients copy
# scopes_supported into the authorization request, and the authorization
# server (Clerk) only knows identity scopes -- asking it for "read" fails the
# whole login.
SCOPES = ["read", "write", "billing"]
# What an OAuth client should request: enough to identify the user by email.
OAUTH_SCOPES = ["openid", "profile", "email"]

_as_metadata: Optional[Dict[str, Any]] = None
_as_metadata_at = 0.0
AS_METADATA_TTL = 3600


def _base() -> str:
    return settings.public_api_base_url.rstrip("/")


def _protected_resource(resource: str) -> Dict[str, Any]:
    return {
        "resource": resource,
        "authorization_servers": [settings.oauth_authorization_server.rstrip("/")],
        "bearer_methods_supported": ["header"],
        "scopes_supported": OAUTH_SCOPES,
        "resource_name": "ProcLogic public procurement API",
        "resource_documentation": "https://github.com/eludum/proclogic_api#agent-access",
    }


@wellknown_router.get("/.well-known/oauth-protected-resource")
async def protected_resource_metadata():
    return _protected_resource(_base())


@wellknown_router.get("/.well-known/oauth-protected-resource/mcp")
async def protected_resource_metadata_mcp():
    # Path-suffixed variant (RFC 9728 section 3.1): the MCP endpoint is its own
    # resource, and MCP clients ask for metadata at exactly this path.
    return _protected_resource(_base() + "/mcp")


@wellknown_router.get("/.well-known/oauth-authorization-server")
async def authorization_server_metadata():
    """Mirror of the authorization server's RFC 8414 document.

    Spec-following clients read it from the authorization server itself, but
    several MCP clients still look on the resource's own origin first.
    """
    global _as_metadata, _as_metadata_at

    if _as_metadata is not None and time.monotonic() - _as_metadata_at < AS_METADATA_TTL:
        return _as_metadata

    url = (
        settings.oauth_authorization_server.rstrip("/")
        + "/.well-known/oauth-authorization-server"
    )
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(url)
            response.raise_for_status()
            _as_metadata = response.json()
            _as_metadata_at = time.monotonic()
    except Exception as exc:
        logger.warning("Could not fetch authorization server metadata: %s", exc)
        if _as_metadata is not None:
            return _as_metadata  # stale beats nothing
        raise HTTPException(
            status_code=502, detail="Authorization server metadata unavailable"
        )
    return _as_metadata


@wellknown_router.get("/.well-known/agent.json")
async def agent_manifest():
    """One document an agent can read to go from nothing to a working, billed
    integration: how to authenticate, how to provision, how to pay."""
    base = _base()
    return {
        "name": "ProcLogic",
        "description": (
            "Belgian and European public procurement: open tenders, awarded "
            "contracts (gunningen), buyers, winners and values. Open source (MIT)."
        ),
        "source_code": "https://github.com/eludum/proclogic_api",
        "api_base_url": base,
        "mcp": {"url": base + "/mcp", "transport": "streamable-http"},
        "authentication": {
            "oauth": {
                "protected_resource_metadata": base
                + "/.well-known/oauth-protected-resource",
                "authorization_server": settings.oauth_authorization_server,
                "dynamic_client_registration": True,
            },
            "api_key": {
                "header": "Authorization: Bearer plk_...",
                "create": "POST " + base + "/api-keys (needs a user session or OAuth token)",
                "scopes": SCOPES,
            },
        },
        "provisioning": {
            "self_service": "POST " + base + "/provisioning/signup (OAuth token of the user)",
            "admin": "POST " + base + "/provisioning/accounts (X-Admin-Key)",
        },
        "billing": {
            "enabled": settings.billing_enabled,
            "plans": "GET " + base + "/billing/plans",
            "checkout": "POST " + base + "/billing/checkout",
            "usage": "GET " + base + "/billing/usage",
            "metered_events": sorted(settings.stripe_meter_events),
        },
        "free_tier": {
            "search": "GET " + base + "/publications/free/search/",
            "publication": "GET " + base + "/publications/free/publication/{workspace_id}/",
        },
    }
