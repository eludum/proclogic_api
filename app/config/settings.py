from typing import Dict, List, Optional
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def with_psycopg2_driver(url: Optional[str]) -> Optional[str]:
    """Pin a driverless postgres URL to psycopg2.

    SQLAlchemy 2.1 made a bare ``postgresql://`` load psycopg (v3), which is not
    installed. The live Secret still says ``postgresql://``, so the driver is
    pinned here instead of in every URL that reaches us.
    """
    if url is None:
        return None
    for prefix in ("postgresql://", "postgres://"):
        if url.startswith(prefix):
            return "postgresql+psycopg2://" + url[len(prefix):]
    return url


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_ignore_empty=True,
        extra="ignore",
    )
    scraper_mode: bool = False
    debug_mode: bool = False

    # Liveness canary for the log pipeline itself. proclogic only logs on error
    # or on pod start — 40 active hours out of 337 measured over 14 days, with
    # 44h stretches of legitimate silence — so "healthy and quiet" and "the log
    # path is broken" look identical from the outside. One line on this interval
    # gives koselogic_iac's ProclogicLogIngestAbsent rule something to miss.
    # 0 disables it.
    log_heartbeat_seconds: int = 1800

    openai_api_key: str
    openai_model: str = "gpt-6-luna"

    pubproc_client_id: str
    pubproc_client_secret: str
    pubproc_server: str
    pubproc_token_url: str

    # Optional: a self-hosted instance runs fine without Stripe. Billing features
    # (checkout, metering, portal) answer 404 until billing_enabled is set.
    stripe_secret_key: str = ""
    stripe_webhook_secret: str = ""

    # --- Agent access: OAuth, API keys, provisioning, metered billing --------
    # Public base URL of this API. Used as the OAuth "resource" identifier and
    # to build absolute links in discovery documents.
    public_api_base_url: str = "https://api.proclogic.be"
    # The OAuth 2.1 authorization server MCP clients and agents are sent to.
    # Clerk acts as one when OAuth applications + dynamic client registration
    # are enabled on the instance. Any RFC 8414 server works if its access
    # tokens are Clerk-verifiable or JWTs signed by clerk_jwks_url.
    oauth_authorization_server: str = "https://clerk.proclogic.be"
    # When set, JWT OAuth access tokens must list this audience. Session JWTs
    # (the web app's own tokens) carry no audience and are unaffected.
    oauth_audience: str = ""
    # Shared secret for the admin side of the provisioning API (partners,
    # resellers, our own onboarding scripts). Empty disables those endpoints.
    provisioning_admin_key: str = ""
    # Upper bound on keys per company, so a looping agent cannot mint forever.
    api_key_max_per_company: int = 25

    # Managed-hosting billing. Off by default: the open-source build records
    # usage locally (so you can see it) but never talks to Stripe.
    billing_enabled: bool = False
    # Stripe Billing meter event names, per usage metric. A metric without an
    # entry is recorded locally but not reported.
    stripe_meter_events: Dict[str, str] = {
        "api_request": "proclogic_api_request",
        "mcp_tool_call": "proclogic_mcp_tool_call",
        "ai_message": "proclogic_ai_message",
    }
    # Plan name -> Stripe price ids for checkout. Metered prices are added
    # without a quantity. Example: {"agent": ["price_base", "price_per_call"]}
    stripe_plan_prices: Dict[str, List[str]] = {}
    # Shown by GET /billing/plans so an agent can pick a plan without scraping
    # the marketing site.
    billing_plan_descriptions: Dict[str, str] = {
        "agent": (
            "Pay per use, no base fee. Per month: first 1,000 API requests free, "
            "then EUR 0.002 each; first 250 MCP tool calls free, then EUR 0.01 "
            "each; first 25 AI answers free, then EUR 0.08 each. Excl. VAT."
        ),
        "managed": (
            "Managed ProcLogic, EUR 79/month excl. VAT: unlimited users, the full "
            "web app, and agent access (API, MCP, AI) included without metering."
        ),
        "managed_yearly": "Managed ProcLogic billed yearly, EUR 790/year excl. VAT.",
    }
    # Monthly agent usage a company without any plan gets for free on the
    # managed service, mirroring the free tiers of the metered Stripe prices.
    # Past it, agent credentials get 402 until the company checks out.
    billing_free_allowance: Dict[str, int] = {
        "api_request": 1000,
        "mcp_tool_call": 250,
        "ai_message": 25,
    }
    # Plans billed per use. Checkout for one of these turns on real-time meter
    # events for the company; any other plan is a flat subscription.
    billing_metered_plans: List[str] = ["agent"]
    billing_success_url: str = "https://app.proclogic.be/settings/billing?checkout=success"
    billing_cancel_url: str = "https://app.proclogic.be/settings/billing?checkout=cancel"
    # How often the scraper retries meter events Stripe did not accept.
    billing_flush_interval_seconds: int = 60

    mailtrap_token: str = ""

    clerk_secret_key: str
    clerk_jwks_url: str = "https://clerk.proclogic.be/.well-known/jwks.json"
    pubproc_token: str = ""
    pubproc_token_exp: str = ""
    path_sea_api: str = "/api/eProcurementSea/v1"
    path_loc_api: str = "/api/eProcurementLoc/v1"
    path_dos_api: str = "/api/eProcurementDos/v1"

    postgres_con_url: str
    redis_host: str = "proclogic-redis"
    redis_port: int = 6379
    redis_db: int = 0

    # --- MCP / AI data access -------------------------------------------------
    # The MCP server exposes the procurement database as tools. It is mounted at
    # /mcp for external clients, and the same tool registry backs Procy's chat
    # tool loop and the similar-awards retrieval agent.
    mcp_enabled: bool = True
    # "inprocess" dispatches straight to the handler; "http" drives a real MCP
    # client session against /mcp. Both go through the same registry, so "http"
    # exercises exactly what an external client sees.
    mcp_transport: str = "inprocess"
    # Bearer token used only when mcp_transport="http". Without it the http
    # transport cannot authenticate against /mcp and falls back to inprocess.
    mcp_service_token: str = ""
    # Hosts and origins the MCP transport will accept. The SDK enables DNS
    # rebinding protection by default and, left alone, would allow only
    # localhost -- which rejects every real request to api.proclogic.be.
    mcp_allowed_hosts: List[str] = [
        "api.proclogic.be",
        "localhost:*",
        "127.0.0.1:*",
    ]
    mcp_allowed_origins: List[str] = [
        "https://app.proclogic.be",
        "https://proclogic.be",
        "http://localhost:*",
        "http://127.0.0.1:*",
    ]

    # Raw read-only SQL tool. Fails closed: without postgres_ro_con_url the tool
    # is never registered, so it can never fall back to the read-write engine.
    mcp_sql_tool_enabled: bool = True
    postgres_ro_con_url: Optional[str] = None
    mcp_sql_row_limit: int = 200
    mcp_sql_statement_timeout_ms: int = 5000

    @field_validator("postgres_con_url", "postgres_ro_con_url")
    @classmethod
    def _pin_postgres_driver(cls, v: Optional[str]) -> Optional[str]:
        return with_psycopg2_driver(v)

    # Retrieval agent caps. The agent may call tools this many times before it is
    # forced to answer, and may never consider more than max_candidates rows.
    retrieval_agent_max_rounds: int = 4
    retrieval_agent_max_candidates: int = 60
    retrieval_agent_timeout_seconds: float = 20.0
    # Ceiling for the opt-in deep search, which the user starts deliberately and
    # watches progress for. Measured at ~90s against production, so this leaves
    # room without letting a wedged run hold its lock all day.
    retrieval_agent_deep_timeout_seconds: float = 240.0
    # How many tool-calling rounds Procy may take before it must answer.
    chat_agent_max_rounds: int = 5
    # Messages of history replayed into a chat turn. Unbounded replay was
    # affordable when every turn was one call; with tool results in the loop
    # it is not.
    chat_history_max_messages: int = 30
    similar_awards_cache_ttl: int = 604800  # 7 days

    # Used to build absolute links when Procy cites a publication or a gunning.
    frontend_base_url: str = "https://app.proclogic.be"

    template_folder: str = "email_template"
    mail_username: Optional[str] = ""
    mail_password: Optional[str] = ""
    mail_from: str = "info@proclogic.be"

    prefered_languages_descriptions: List[str] = ["NL", "EN", "FR"]
    openai_vector_store_accepted_formats: List[str] = [
        ".c",
        ".cpp",
        ".cs",
        ".css",
        ".doc",
        ".docx",
        ".go",
        ".html",
        ".java",
        ".js",
        ".json",
        ".md",
        ".pdf",
        ".php",
        ".pptx",
        ".py",
        ".py",
        ".rb",
        ".sh",
        ".tex",
        ".ts",
        ".txt",
    ]


settings = Settings() # type: ignore
