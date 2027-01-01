"""
Application configuration settings.
"""

import base64
import json
import logging
import os
import re
from copy import deepcopy
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import urlsplit

from cryptography.fernet import Fernet
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from .disposable_cache_config import DisposableCacheEndpoint

_config_logger = logging.getLogger(__name__)

# Google Search Console read-only integration (#2068). The service-account key
# is supplied as base64-encoded JSON and must only ever be parsed server-side.
GOOGLE_SEARCH_CONSOLE_TOKEN_URI = "https://oauth2.googleapis.com/token"
_GOOGLE_SEARCH_CONSOLE_SERVICE_ACCOUNT_MAX_ENCODED_CHARS = 32_768
_GOOGLE_SEARCH_CONSOLE_SERVICE_ACCOUNT_MAX_DECODED_BYTES = 16_384
_GOOGLE_SEARCH_CONSOLE_EMAIL_RE = re.compile(
    r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$"
)
_GOOGLE_SEARCH_CONSOLE_DOMAIN_RE = re.compile(
    r"^(?=.{1,253}$)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}$"
)
_GOOGLE_SEARCH_CONSOLE_PRIVATE_KEY_MARKERS = (
    ("-----BEGIN PRIVATE KEY-----", "-----END PRIVATE KEY-----"),
    ("-----BEGIN RSA PRIVATE KEY-----", "-----END RSA PRIVATE KEY-----"),
)


def parse_google_search_console_service_account(raw_value: str) -> dict[str, Any]:
    """Decode and validate a base64 Google service-account JSON key.

    Errors use fixed, non-secret reason strings so callers can expose a safe
    invalid-configuration state without echoing any credential material.
    """
    if not isinstance(raw_value, str):
        raise ValueError("invalid_service_account")
    encoded = "".join(raw_value.split())
    if not encoded:
        raise ValueError("missing_service_account")
    if len(encoded) > _GOOGLE_SEARCH_CONSOLE_SERVICE_ACCOUNT_MAX_ENCODED_CHARS:
        raise ValueError("invalid_service_account")
    try:
        padded = encoded + "=" * (-len(encoded) % 4)
        decoded = base64.b64decode(padded, altchars=b"-_", validate=True)
    except Exception:
        raise ValueError("invalid_service_account") from None
    if (
        not decoded
        or len(decoded) > _GOOGLE_SEARCH_CONSOLE_SERVICE_ACCOUNT_MAX_DECODED_BYTES
    ):
        raise ValueError("invalid_service_account")
    try:
        payload = json.loads(decoded.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ValueError("invalid_service_account") from None
    if not isinstance(payload, dict) or payload.get("type") != "service_account":
        raise ValueError("invalid_service_account")

    client_email = payload.get("client_email")
    if (
        not isinstance(client_email, str)
        or len(client_email.strip()) > 320
        or not _GOOGLE_SEARCH_CONSOLE_EMAIL_RE.fullmatch(client_email.strip())
    ):
        raise ValueError("invalid_service_account")

    private_key = payload.get("private_key")
    if (
        not isinstance(private_key, str)
        or not (100 <= len(private_key.strip()) <= 16_384)
        or "\x00" in private_key
    ):
        raise ValueError("invalid_service_account")
    key_text = private_key.strip()
    if not any(
        key_text.startswith(begin) and end in key_text
        for begin, end in _GOOGLE_SEARCH_CONSOLE_PRIVATE_KEY_MARKERS
    ):
        raise ValueError("invalid_service_account")

    token_uri = payload.get("token_uri")
    if not isinstance(token_uri, str) or token_uri.strip() != GOOGLE_SEARCH_CONSOLE_TOKEN_URI:
        raise ValueError("invalid_token_uri")

    private_key_id = payload.get("private_key_id")
    if private_key_id is not None:
        if (
            not isinstance(private_key_id, str)
            or not private_key_id.strip()
            or len(private_key_id.strip()) > 128
            or any(
                ord(character) < 32 or ord(character) == 127 or character.isspace()
                for character in private_key_id.strip()
            )
        ):
            raise ValueError("invalid_service_account")
        private_key_id = private_key_id.strip()

    return {
        "client_email": client_email.strip(),
        "private_key": key_text,
        "token_uri": GOOGLE_SEARCH_CONSOLE_TOKEN_URI,
        "private_key_id": private_key_id,
    }


def validate_google_search_console_property(raw_value: str) -> str:
    """Validate and normalize a Search Console property identifier."""
    if not isinstance(raw_value, str):
        raise ValueError("invalid_property")
    property_value = raw_value.strip()
    if (
        not property_value
        or len(property_value) > 255
        or any(
            ord(character) < 32 or ord(character) == 127 or character.isspace()
            for character in property_value
        )
    ):
        raise ValueError("invalid_property")
    if property_value.lower().startswith("sc-domain:"):
        domain = property_value[len("sc-domain:") :].lower().rstrip(".")
        if not _GOOGLE_SEARCH_CONSOLE_DOMAIN_RE.fullmatch(domain):
            raise ValueError("invalid_property")
        return property_value
    parsed = urlsplit(property_value)
    hostname = (parsed.hostname or "").lower().rstrip(".")
    if (
        parsed.scheme not in {"http", "https"}
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or not _GOOGLE_SEARCH_CONSOLE_DOMAIN_RE.fullmatch(hostname)
    ):
        raise ValueError("invalid_property")
    return property_value


# Pinned official DigiLocker (India) OIDC issuer. The identity verification
# pilot (#1343) must never be pointed at another host: discovery, authorize,
# token and JWKS URLs are all derived from this exact origin.
DIGILOCKER_OFFICIAL_ISSUER = "https://digilocker.meripehchaan.gov.in"
_DIGILOCKER_PLACEHOLDER_MARKERS = (
    "change-me",
    "change_me",
    "changeme",
    "placeholder",
    "replace_with",
    "your_",
    "your-",
    "example",
    "generate_with_openssl",
    "not_a_real",
    "not-a-real",
)

# Resolve paths relative to this file so they work regardless of CWD
_backend_dir = Path(__file__).parent.parent.parent   # backend/
_root_dir = _backend_dir.parent                      # Latexy/


class Settings(BaseSettings):
    """Application settings."""

    model_config = SettingsConfigDict(
        # Load root .env first, then backend/.env (backend overrides root)
        env_file=(_root_dir / ".env", _backend_dir / ".env"),
        env_file_encoding="utf-8",
        case_sensitive=True,
        hide_input_in_errors=True,
        extra="ignore",   # silently ignore NEXT_PUBLIC_*, etc.
    )

    # Application
    APP_NAME: str = "Latexy-Backend"
    APP_VERSION: str = "1.0.0"
    APP_DESCRIPTION: str = "LaTeX resume compilation and optimization service"
    ENVIRONMENT: str = "development"
    DEBUG: bool = False

    # Server
    HOST: str = "0.0.0.0"
    PORT: int = 8030

    # Product analytics (PostHog). Disabled automatically when no key is set.
    POSTHOG_API_KEY: str = ""
    POSTHOG_HOST: str = "https://us.i.posthog.com"
    POSTHOG_ENABLED: bool = True
    # Server-only PostHog personal API key for the admin HogQL template proxy
    # (issues #2169/#2182). Never expose this value to the browser, logs,
    # audit rows or API responses. Blank keeps the proxy gracefully disabled.
    POSTHOG_PERSONAL_API_KEY: str = Field(
        default="",
        repr=False,
        description="Server-only PostHog personal API key for admin HogQL templates",
    )
    POSTHOG_PROJECT_ID: str = Field(
        default="756020",
        description="Fixed PostHog project id used by the server-side admin HogQL proxy",
    )
    POSTHOG_API_HOST: str = Field(
        default="",
        description="Optional PostHog API host for server-side queries; blank derives from POSTHOG_HOST",
    )
    POSTHOG_QUERY_TIMEOUT_SECONDS: float = Field(default=10.0, ge=0.5, le=30.0)
    POSTHOG_QUERY_MAX_RESPONSE_BYTES: int = Field(default=256 * 1024, ge=1024, le=2 * 1024 * 1024)
    ADMIN_HOGQL_RATE_LIMIT_PER_MINUTE: int = Field(default=20, ge=1, le=600)
    # Native admin dashboards (#2171). No PostHog public sharing token or embed
    # URL is accepted: the server allowlist names dashboard ids and projects
    # their metadata through the existing server-side PostHog API helper.
    POSTHOG_EMBED_ENABLED: bool = False
    POSTHOG_EMBED_DASHBOARDS: str = Field(
        default="",
        description="Bounded JSON allowlist for native admin dashboards",
    )
    # Lifecycle-only CDP export propagation (#2172). Destination setup remains
    # operator-only; this deployment only propagates allowlisted lifecycle
    # events and privacy actions through the bounded outbox below.
    POSTHOG_CDP_ENABLED: bool = False
    POSTHOG_CDP_APPROVED_DESTINATION_IDS: str = Field(
        default="",
        description="Bounded comma-separated PostHog CDP destination UUIDs",
    )
    POSTHOG_PRIVACY_API_KEY: str = Field(
        default="",
        repr=False,
        description="Dedicated server-only PostHog privacy key for CDP writes",
    )

    # LaTeX Configuration
    COMPILE_TIMEOUT: int = 30  # seconds — fallback for unauthenticated/unknown plan
    MAX_FILE_SIZE: int = 10 * 1024 * 1024  # 10MB
    # Opt-in PDF/UA-2 tagged PDF pilot (#1288). Disabled by default; requires
    # LuaLaTeX on TeX Live 2025+ and fails closed to the untagged compile path.
    PDF_ACCESSIBILITY_TAGGED_PDF_ENABLED: bool = False
    TEMP_DIR: Path = Path(os.environ.get("TEMP", "/tmp")) / "latex_compile"
    ALLOWED_LATEX_COMPILERS: List[str] = ["pdflatex", "xelatex", "lualatex"]
    # Persisted on newly-created resumes. Keep DEFAULT_LATEX_COMPILER as the
    # compatibility fallback for legacy rows that predate compiler metadata.
    DEFAULT_NEW_RESUME_COMPILER: str = "lualatex"
    DEFAULT_LATEX_COMPILER: str = "pdflatex"

    # Compile timeout per subscription plan (seconds)
    COMPILE_TIMEOUT_FREE: int = 30
    COMPILE_TIMEOUT_BASIC: int = 120
    COMPILE_TIMEOUT_PRO: int = 240
    COMPILE_TIMEOUT_BYOK: int = 240

    # Product-side compile admission paired with the Modal warm pool. The
    # in-flight bound comes from the compile worker's configured
    # ``max_containers``; this setting only bounds the waiting backlog, so
    # accepted work can never grow without limit. A reservation older than the
    # TTL is treated as abandoned (worker/API crash) and pruned.
    COMPILE_ADMISSION_ENABLED: bool = True
    COMPILE_ADMISSION_MAX_QUEUE_DEPTH: int = Field(default=8, ge=0, le=500)
    COMPILE_ADMISSION_RETRY_AFTER_SECONDS: int = Field(default=10, ge=1, le=300)
    COMPILE_ADMISSION_RESERVATION_TTL_SECONDS: int = Field(default=1800, ge=60, le=7200)

    # Optional ``Idempotency-Key`` on job submission. A claim is held briefly
    # while the first request is in flight, then retained for the replay window
    # after acceptance. Replays return the original job id without a second
    # charge or dispatch.
    JOB_IDEMPOTENCY_ENABLED: bool = True
    JOB_IDEMPOTENCY_CLAIM_TTL_SECONDS: int = Field(default=60, ge=5, le=600)
    JOB_IDEMPOTENCY_RESULT_TTL_SECONDS: int = Field(default=86400, ge=60, le=604800)

    # Docker
    LATEX_DOCKER_IMAGE: str = "texlive/texlive:latest"
    # The LaTeX engine runs in that image when a docker CLI is available. When it is
    # not (the production worker image bakes texlive in and ships no docker socket)
    # it runs in-process — see latex_service.local_engine_allowed(). The
    # ALLOW_LOCAL_LATEX_ENGINE env var overrides that decision either way; it is read
    # there rather than here because the Celery workers are its only consumer.

    # CORS
    CORS_ORIGINS: List[str] = Field(
        default=[
            # Local development
            "http://localhost:3000",
            "http://127.0.0.1:3000",
            "http://localhost:5180",
            "http://127.0.0.1:5180",
            "http://localhost:5181",
            "http://127.0.0.1:5181",
            "http://localhost:5182",
            "http://127.0.0.1:5182",
            "http://localhost:5183",
            "http://127.0.0.1:5183",
            # Production
            "https://latexy.xyz",
            "https://www.latexy.xyz",
            "https://latexy.vercel.app",
            "https://latexy-frontend-tau.vercel.app",
        ]
    )

    # Logging
    LOG_LEVEL: str = "INFO"
    SQL_ECHO: bool = False
    OTEL_ENABLED: bool = False
    OTEL_SERVICE_NAME: str = "latexy"
    OTEL_EXPORTER_MODE: str = "none"
    OTEL_EXPORTER_OTLP_ENDPOINT: str = ""
    OTEL_EXPORTER_OTLP_HEADERS: str = ""
    OTEL_RESOURCE_ATTRIBUTES: str = ""
    # Optional operator-configured log browser URL template containing the
    # literal placeholder ``{request_id}``. When unset the rate-limit dashboard
    # reports log links as unavailable rather than fabricating a URL.
    OBSERVABILITY_LOG_URL_TEMPLATE: str = ""

    # Rate limiting
    RATE_LIMIT_ENABLED: bool = True
    RATE_LIMIT_CALLS_PER_MINUTE: int = 60
    RATE_LIMIT_CALLS_PER_HOUR: int = 1000
    # Bounded Redis wait for the limiter itself; timeout fails open so a slow
    # Redis can never hang responses.
    RATE_LIMIT_REDIS_TIMEOUT_SECONDS: float = Field(default=0.25, ge=0.05, le=5.0)
    # Rate-limit operations dashboard metric collection. Best-effort, batched
    # off the request path. Set to false to disable metric writes entirely.
    RATE_LIMIT_METRICS_ENABLED: bool = True
    # Dedicated HMAC key for client identifiers in rate-limit metrics. When
    # empty, a domain-separated key is derived from the configured auth secret.
    # If no server secret is configured, client hashes are omitted (fail safe).
    RATE_LIMIT_METRICS_HMAC_KEY: str = ""
    RATE_LIMIT_METRICS_FLUSH_INTERVAL_SECONDS: float = Field(default=0.5, ge=0.05, le=30.0)
    # Bounded background metric flush budget. Sized for managed Redis with
    # ~200ms RTT (e.g. Upstash) while still bounding a slow/down Redis.
    RATE_LIMIT_METRICS_WRITE_TIMEOUT_SECONDS: float = Field(default=0.4, ge=0.01, le=5.0)
    RATE_LIMIT_METRICS_MAX_BUFFERED_EVENTS: int = Field(default=2048, ge=16, le=100000)
    FRONTEND_TELEMETRY_ENABLED: bool = True

    # Aggregate-only error tracking and threshold alert delivery. Ingestion
    # accepts only a sanitized route, release and error class; alert payloads
    # never include exception text, user identifiers, emails or tokens.
    ERROR_TRACKING_ENABLED: bool = True
    ERROR_ALERT_THRESHOLD: int = Field(default=10, ge=1, le=10000)
    ERROR_ALERT_WINDOW_MINUTES: int = Field(default=15, ge=1, le=1440)
    ERROR_ALERT_COOLDOWN_MINUTES: int = Field(default=60, ge=1, le=10080)
    ALERT_SLACK_WEBHOOK_URL: str = Field(
        default="", description="Slack incoming webhook used for threshold alerts"
    )
    ALERT_SLACK_CHANNEL: str = Field(default="#alerts", description="Slack channel label for alert delivery")
    ALERT_EMAIL_TO: str = Field(
        default="", description="Comma-separated operator inboxes for threshold alerts"
    )

    # OpenAI Configuration
    OPENAI_API_KEY: str = Field(default="", description="OpenAI API key for LLM services")
    # Optional override of the OpenAI API base URL. When set, the PLATFORM key is
    # routed here — this lets us point the OpenAI SDK at an OpenAI-compatible
    # endpoint (e.g. Gemini's /v1beta/openai/) without touching BYOK keys.
    OPENAI_BASE_URL: str = Field(default="", description="OpenAI-compatible base URL for the platform key (blank = api.openai.com)")
    OPENAI_MODEL: str = "gpt-4o-mini"
    OPENAI_MAX_TOKENS: int = 4000
    # Opt in only after quality/provider benchmarks. Unsupported source retains
    # the legacy optimizer; a started compact call never falls back or retries.
    RESUME_COMPACT_PATCHES_ENABLED: bool = False
    RESUME_STAGE_CHECKPOINTS_ENABLED: bool = True
    RESUME_SEMANTIC_ENGINE_ENABLED: bool = True
    # Exact provider/model prices; compatible endpoints must be configured,
    # never priced as OpenAI or silently switched to another provider.
    # Native pricing verified 2026-10-07 against official model pages:
    # developers.openai.com/api/docs/models/gpt-4o-mini and /gpt-4o.
    # Operator override is required for every compatible provider/model.
    RESUME_ENGINE_MODEL_PRICING: Dict[str, Dict[str, float]] = Field(default_factory=lambda: {
        "openai:gpt-4o-mini": {"input_per_million": .15, "output_per_million": .60},
        "openai:gpt-4o-mini-2024-07-18": {"input_per_million": .15, "output_per_million": .60},
        "openai:gpt-4o": {"input_per_million": 2.50, "output_per_million": 10.0},
        "openai:gpt-4o-2024-08-06": {"input_per_million": 2.50, "output_per_million": 10.0},
    })
    # Admin AI-cost guardrails. A zero cap means "not configured" (the dashboard
    # still reports spend and per-user anomalies); the per-user daily threshold
    # drives the outlier alert without suspending accounts. Soft caps warn and
    # hard caps stop *new* jobs at admission; already admitted work is never
    # interrupted. ``ADMIN_AI_MONTHLY_SPEND_CAP_USD`` remains the global hard
    # cap for backwards compatibility.
    ADMIN_AI_MONTHLY_SPEND_CAP_USD: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    ADMIN_AI_MONTHLY_SOFT_CAP_USD: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    ADMIN_AI_USER_MONTHLY_SOFT_CAP_USD: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    ADMIN_AI_USER_MONTHLY_HARD_CAP_USD: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    ADMIN_AI_USER_DAILY_SOFT_CAP_USD: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    ADMIN_AI_USER_DAILY_HARD_CAP_USD: float = Field(default=0.0, ge=0, allow_inf_nan=False)
    # Conservative per-job estimate used only at admission so a cap cannot be
    # overshot by one already-started job. It never changes recorded spend.
    ADMIN_AI_JOB_ESTIMATE_USD: float = Field(default=0.05, ge=0, allow_inf_nan=False)
    ADMIN_AI_USER_DAILY_COST_ALERT_USD: float = Field(default=5.0, ge=0)
    ADMIN_AI_ANOMALY_BASELINE_DAYS: int = Field(default=14, ge=3, le=90)
    ADMIN_AI_ANOMALY_MIN_BASELINE_DAYS: int = Field(default=5, ge=1, le=90)
    ADMIN_AI_ANOMALY_MAD_MULTIPLIER: float = Field(default=3.0, gt=0, le=100)
    ADMIN_AI_ANOMALY_MIN_USD: float = Field(default=0.5, ge=0, allow_inf_nan=False)
    ADMIN_AI_INVOICE_TOLERANCE_MINOR: int = Field(default=100, ge=0)
    ADMIN_AI_COST_USD_INR_RATE: float = Field(default=83.0, gt=0, allow_inf_nan=False)
    # Aggregate routing alert (ai.fallback_rate) evaluated by the existing
    # five-minute admin alert schedule. This is advisory only: it never
    # disables providers or changes routing automatically.
    AI_FALLBACK_ALERT_THRESHOLD_PCT: float = Field(default=25.0, ge=0, le=100, allow_inf_nan=False)
    AI_FALLBACK_ALERT_MIN_ATTEMPTS: int = Field(default=20, ge=1, le=100000)
    AI_FALLBACK_ALERT_WINDOW_HOURS: int = Field(default=24, ge=1, le=720)
    RESUME_ENGINE_PROVIDER_RPM: int = Field(default=60, ge=1, le=10000)
    RESUME_ENGINE_PROVIDER_TPM: int = Field(default=100000, ge=1000, le=10000000)
    # Per owner+credential+model limits leave shared platform headroom under
    # the default global 60 RPM / 100k TPM. They are caps, not a fair scheduler;
    # multiple tenants can still collectively exhaust provider capacity.
    RESUME_ENGINE_TENANT_RPM: int = Field(default=20, ge=1, le=10000)
    RESUME_ENGINE_TENANT_TPM: int = Field(default=50000, ge=1000, le=10000000)
    OPENAI_TEMPERATURE: float = 0.7

    # Multi-Provider & BYOK (Phase 10)
    API_KEY_ENCRYPTION_KEY: str = Field(default="", description="Encryption key for storing user API keys")
    ANTHROPIC_API_KEY: str = Field(default="", description="Default Anthropic API key")
    OPENROUTER_API_KEY: str = Field(default="", description="Default OpenRouter API key")
    GEMINI_API_KEY: str = Field(default="", description="Default Google Gemini API key")

    # MinIO / S3 Configuration
    MINIO_ENDPOINT: str = Field(default="http://localhost:9000", description="MinIO S3 endpoint URL")
    MINIO_ACCESS_KEY: str = Field(default="", description="MinIO access key")
    MINIO_SECRET_KEY: str = Field(default="", description="MinIO secret key")
    MINIO_BUCKET: str = Field(default="latexy", description="MinIO bucket name")

    # File Management
    PDF_RETENTION_TIME: int = 3600  # Keep PDFs for 1 hour (3600 seconds)
    # Short-lived presigned GET URL attached to a completed job's result/event.
    # Only generated after the durable finalization commit; never a share key.
    TERMINAL_PDF_URL_TTL_SECONDS: int = Field(
        default=300,
        ge=30,
        le=3600,
        description="Lifetime of the terminal presigned PDF URL in seconds",
    )
    # Public share PDFs are bearer capabilities that cannot be revoked inside an
    # already-signed bucket URL. Keep their lifetime within the documented
    # revocation SLO (60 s) so revoking a share or removing a collaborator can
    # never leave a leaked link usable for an hour. The hard upper bound is part
    # of the security contract, not a tunable deployment preference.
    SHARE_PDF_URL_TTL_SECONDS: int = Field(
        default=60,
        ge=1,
        le=60,
        description="Max lifetime of a public-share presigned PDF URL (revocation SLO)",
    )

    # Database Configuration
    DATABASE_URL: str = Field(default="", description="PostgreSQL database URL")
    DB_HOST: str = Field(default="localhost", description="Database host")
    DB_PORT: int = Field(default=5432, description="Database port")
    DB_USER: str = Field(default="postgres", description="Database user")
    DB_PASSWORD: str = Field(default="", description="Database password")
    DB_NAME: str = Field(default="postgres", description="Database name")

    # Social Authentication (for Better-Auth)
    GOOGLE_CLIENT_ID: str = Field(default="", description="Google OAuth client ID")
    GOOGLE_CLIENT_SECRET: str = Field(default="", description="Google OAuth client secret")
    GOOGLE_DRIVE_CLIENT_ID: str = Field(default="", description="Google Drive OAuth client ID")
    GOOGLE_DRIVE_CLIENT_SECRET: str = Field(default="", description="Google Drive OAuth client secret")
    GOOGLE_DRIVE_REDIRECT_URI: str = Field(
        default="http://localhost:8030/google-drive/callback",
        description="Google Drive OAuth callback URI",
    )
    GITHUB_CLIENT_ID: str = Field(default="", description="GitHub OAuth client ID")
    GITHUB_CLIENT_SECRET: str = Field(default="", description="GitHub OAuth client secret")
    GITHUB_OAUTH_REDIRECT_URI: str = Field(
        default="http://localhost:8030/github/callback",
        description="Redirect URI for GitHub OAuth (repo sync)",
    )

    # Google Search Console read-only SEO/content performance analytics (#2068).
    # The service-account JSON key is server-only and must never be exposed to
    # the browser, logs, errors or API responses. Blank disables the panel;
    # partial or invalid configuration fails closed.
    GOOGLE_SEARCH_CONSOLE_SERVICE_ACCOUNT_JSON_B64: str = Field(
        default="",
        repr=False,
        description="Base64-encoded Google service-account JSON key for Search Console",
    )
    GOOGLE_SEARCH_CONSOLE_PROPERTY: str = Field(
        default="",
        description="Exact Search Console property (sc-domain:example.com or https://example.com/)",
    )
    GOOGLE_SEARCH_CONSOLE_TIMEOUT_SECONDS: float = Field(default=10.0, ge=0.5, le=30.0)
    GOOGLE_SEARCH_CONSOLE_CACHE_SECONDS: int = Field(default=900, ge=60, le=3600)

    # Better-Auth Configuration
    BETTER_AUTH_SECRET: str = Field(default="", description="Better-Auth secret key")
    BETTER_AUTH_URL: str = Field(default="http://localhost:5180", description="Better-Auth URL")

    # Frontend URL (used to build shareable resume links)
    FRONTEND_URL: str = Field(default="http://localhost:5180", description="Frontend base URL for share links")

    # Email Configuration (Feature 19)
    EMAIL_ENABLED: bool = Field(default=False, description="Master toggle — set True when email provider is configured")
    EMAIL_PROVIDER: str = Field(default="resend", description="Email provider: 'resend' | 'smtp'")
    RESEND_API_KEY: str = Field(default="", description="Resend API key (https://resend.com)")
    RESEND_WEBHOOK_SECRET: str = Field(
        default="",
        description="Resend (Svix) webhook signing secret used to verify delivery events",
    )
    SMTP_HOST: str = Field(default="", description="SMTP server host")
    SMTP_PORT: int = Field(default=587, description="SMTP server port")
    SMTP_USER: str = Field(default="", description="SMTP username")
    SMTP_PASSWORD: str = Field(default="", description="SMTP password")
    EMAIL_FROM: str = Field(default="noreply@latexy.xyz", description="From address for outgoing emails")
    EMAIL_FROM_NAME: str = Field(default="Latexy", description="From name for outgoing emails")
    # Optional isolation for lifecycle/marketing mail. Empty values fall back to
    # EMAIL_FROM so existing deployments keep their current sender.
    EMAIL_MARKETING_FROM: str = Field(
        default="", description="Optional From address for marketing/lifecycle email"
    )
    EMAIL_MARKETING_FROM_NAME: str = Field(
        default="", description="Optional From name for marketing/lifecycle email"
    )
    RESEND_MARKETING_API_KEY: str = Field(
        default="",
        description="Optional separate Resend key/domain for marketing email",
    )

    # LanguageTool spell/grammar check (Feature 35)
    LANGUAGETOOL_URL: str = Field(
        default="https://api.languagetool.org/v2/check",
        description="Public LanguageTool API endpoint",
    )
    LANGUAGETOOL_LOCAL_URL: str = Field(
        default="",
        description="If set, use self-hosted LT server instead of public API",
    )
    SPELL_CHECK_MAX_CHARS: int = Field(
        default=20_000,
        description="Max characters of extracted prose sent to LanguageTool per request",
    )

    # GeoIP provider URL for country detection (Feature 43)
    # Example: "http://ip-api.com/json/{ip}?fields=countryCode"
    # Leave empty to skip country detection.
    GEOIP_PROVIDER_URL: str = Field(default="", description="GeoIP URL template with {ip} placeholder")

    # Admin email — user with this email can access /admin/* endpoints
    ADMIN_EMAIL: str = Field(default="", description="Email of the admin user for /admin/* access")
    ADMIN_EMAILS: str = Field(default="", description="Comma-separated list of admin emails for /admin/* access")
    ADMIN_SECRET_KEY: str = Field(default="", description="Shared secret for template/admin utility endpoints")
    # HMAC-SHA256 secret shared with the deploy workflow for the signed
    # /internal/deploy-events release-marker hook. Unset fails closed (503).
    DEPLOY_EVENT_INGEST_SECRET: str = Field(
        default="",
        description="HMAC secret for signed internal deploy-event ingestion",
    )
    DEPLOY_EVENT_SIGNATURE_TOLERANCE_SECONDS: int = Field(
        default=300,
        ge=30,
        le=900,
        description="Replay window in seconds for signed deploy-event timestamps",
    )
    # Dedicated HMAC-SHA256 secret for signed POST /internal/synthetic-runs
    # ingestion. Unset fails closed (503); never shared with other endpoints.
    SYNTHETIC_CHECK_INGEST_SECRET: str = Field(
        default="",
        description="HMAC secret for signed synthetic check ingestion",
    )
    SYNTHETIC_CHECK_SIGNATURE_TOLERANCE_SECONDS: int = Field(
        default=300,
        ge=30,
        le=900,
        description="Replay window in seconds for signed synthetic check timestamps",
    )
    SYNTHETIC_STALE_AFTER_SECONDS: int = Field(
        default=86400,
        ge=60,
        le=2592000,
        description="Age after which a synthetic check result is considered stale",
    )

    @field_validator("SYNTHETIC_CHECK_INGEST_SECRET")
    @classmethod
    def _validate_synthetic_check_ingest_secret(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            return ""
        lower = cleaned.lower()
        if len(cleaned) < 32 or any(
            marker in lower
            for marker in (
                "generate_with_openssl",
                "placeholder",
                "changeme",
                "change_me",
                "replace_with",
                "your_",
                "example",
            )
        ):
            raise ValueError(
                "SYNTHETIC_CHECK_INGEST_SECRET must be empty or a random value "
                "of at least 32 characters"
            )
        return cleaned

    # Comma-separated list of emails that get TEST_TRIAL_LIMIT instead of TRIAL_LIMIT
    TEST_USER_EMAILS: str = Field(default="", description="Comma-separated test user emails with elevated trial quota")

    # Number of free deep analysis uses per device (anonymous users)
    DEEP_ANALYSIS_TRIAL_LIMIT: int = Field(default=2, description="Number of free deep analysis uses per device")

    # Region used to read phone numbers written WITHOUT a country code, e.g. a
    # bare "98765 43210". Numbers written with one (+91, +44) are unambiguous and
    # parse correctly regardless of this. A bare number from another region
    # yields no phone rather than a wrong one, so this only ever adds coverage.
    RESUME_DEFAULT_PHONE_REGION: str = Field(
        default="US",
        description="ISO 3166-1 alpha-2 region for parsing phone numbers with no country code (e.g. IN, GB, US)",
    )

    # JWT Configuration
    JWT_SECRET_KEY: str = Field(default="", description="JWT secret key for token signing")
    JWT_ALGORITHM: str = Field(default="HS256", description="JWT algorithm")
    JWT_EXPIRATION_HOURS: int = Field(default=24, description="JWT token expiration in hours")
    LEGACY_JWT_ENABLED: bool = Field(
        default=False,
        description="Enable the stateless legacy HS256 JWT auth fallback (migration only; off by default)",
    )
    # GDPR data-subject workflow. The export signing key should be rotated
    # independently of JWT/Better Auth credentials in production; when unset a
    # domain-separated key is derived from the auth secret instead.
    GDPR_EXPORT_SIGNING_KEY: str = Field(
        default="",
        description="HMAC key for signed, time-limited GDPR export bundles (falls back to auth secret derivation)",
    )
    APPLICATION_OUTCOME_MATCH_KEY: str = Field(
        default="",
        repr=False,
        description=(
            "Dedicated HMAC-SHA256 key for hashing applicant emails used only to correlate "
            "employer outcome events. Leave blank to derive a domain-separated key from "
            "BETTER_AUTH_SECRET (then JWT_SECRET_KEY). Raw email is never stored or logged."
        ),
    )
    GDPR_EXPORT_TTL_MINUTES: int = Field(
        default=30,
        ge=5,
        le=1440,
        description="Lifetime of a signed GDPR export download token",
    )
    GDPR_REAUTH_MAX_AGE_MINUTES: int = Field(
        default=15,
        ge=1,
        le=120,
        description="Maximum session age accepted as re-authentication for account deletion",
    )
    # Counsel-only case exports. Unlike GDPR exports this key NEVER falls back
    # to another secret: an unset key makes legal exports unavailable (503).
    LEGAL_EXPORT_SIGNING_KEY: str = Field(
        default="",
        repr=False,
        description="Dedicated HMAC key for legal case export tokens and bundles (no fallback)",
    )
    LEGAL_EXPORT_TTL_MINUTES: int = Field(
        default=30,
        ge=5,
        le=120,
        description="Lifetime of a single-use legal case export token",
    )
    # Admin report exports use short-lived, actor-bound HMAC download tokens.
    # The key should be rotated independently of auth credentials in production.
    ADMIN_EXPORT_SIGNING_KEY: str = Field(
        default="",
        description="HMAC key for signed admin export downloads (falls back to auth secret derivation)",
    )
    ADMIN_EXPORT_TTL_MINUTES: int = Field(
        default=10,
        ge=1,
        le=15,
        description="Lifetime of a signed admin export download token (maximum 15 minutes)",
    )
    TRUST_PROXY_HEADERS: bool = Field(
        default=False,
        description="Trust X-Forwarded-For for client IP (enable ONLY behind a trusted reverse proxy)",
    )
    # Request limits / performance
    MAX_REQUEST_BODY_BYTES: int = Field(default=12 * 1024 * 1024, description="Global request body size ceiling (413 above this)")
    REQUEST_TIMEOUT_SECONDS: float = Field(default=120.0, description="Per-request wall-clock timeout (504 above this)")
    GZIP_MIN_SIZE: int = Field(default=1000, description="Minimum response size in bytes before gzip compression kicks in")
    DB_POOL_SIZE: int = Field(default=10, description="SQLAlchemy async pool size")
    DB_MAX_OVERFLOW: int = Field(default=20, description="SQLAlchemy async pool max overflow")
    DB_POOL_TIMEOUT: int = Field(default=30, description="Seconds to wait for a pooled DB connection before erroring")

    # Dodo credentials are separated by mode so a configuration-only switch is
    # possible without reusing test credentials or product IDs in production.
    DODO_MODE: str = Field(default="test", description="Dodo environment: test or live")
    DODO_TEST_API_KEY: str = Field(default="", description="Dodo test-mode API key (server only)")
    DODO_LIVE_API_KEY: str = Field(default="", description="Dodo live-mode API key (server only)")
    DODO_TEST_WEBHOOK_KEY: str = Field(default="", description="Dodo test webhook signing key")
    DODO_LIVE_WEBHOOK_KEY: str = Field(default="", description="Dodo live webhook signing key")
    DODO_TEST_BUSINESS_ID: str = ""
    DODO_LIVE_BUSINESS_ID: str = ""
    DODO_TEST_PRODUCT_BASIC_MONTHLY: str = ""
    DODO_TEST_PRODUCT_BASIC_ANNUAL: str = ""
    DODO_TEST_PRODUCT_PRO_MONTHLY: str = ""
    DODO_TEST_PRODUCT_PRO_ANNUAL: str = ""
    DODO_TEST_PRODUCT_BYOK_MONTHLY: str = ""
    DODO_TEST_PRODUCT_BYOK_ANNUAL: str = ""
    DODO_TEST_PRODUCT_STUDENT: str = ""
    DODO_TEST_PRODUCT_TEAM: str = ""
    DODO_TEST_PRODUCT_WEEKLY: str = ""
    DODO_TEST_PRODUCT_LIFETIME: str = ""
    DODO_LIVE_PRODUCT_BASIC_MONTHLY: str = ""
    DODO_LIVE_PRODUCT_BASIC_ANNUAL: str = ""
    DODO_LIVE_PRODUCT_PRO_MONTHLY: str = ""
    DODO_LIVE_PRODUCT_PRO_ANNUAL: str = ""
    DODO_LIVE_PRODUCT_BYOK_MONTHLY: str = ""
    DODO_LIVE_PRODUCT_BYOK_ANNUAL: str = ""
    DODO_LIVE_PRODUCT_STUDENT: str = ""
    DODO_LIVE_PRODUCT_TEAM: str = ""
    DODO_LIVE_PRODUCT_WEEKLY: str = ""
    DODO_LIVE_PRODUCT_LIFETIME: str = ""
    DODO_LEGACY_PRODUCT_MAP: str = Field(
        default='{"pdt_0NpiJAXTCn91c8bNoZJQy":"byok"}',
        description="JSON map of legacy Dodo product IDs to plan IDs",
    )
    WEEKLY_AMOUNT_MINOR: int = Field(default=0, ge=0)
    LIFETIME_AMOUNT_MINOR: int = Field(default=0, ge=0)
    BILLING_CURRENCY: str = Field(default="INR", description="ISO currency for optional Weekly/Lifetime SKUs")
    BILLING_MODE: str = Field(
        default="auto",
        description="Billing mode: disabled | auto | required",
    )
    # Operator-maintained credential rotation/expiry metadata. JSON maps of
    # fixed provider ids -> ISO-8601 date/timestamp used only by read-only admin
    # credential health; never secret values, and never logged.
    CREDENTIAL_ROTATED_AT: str = Field(
        default="{}",
        description="JSON map of fixed provider id to ISO-8601 credential rotation timestamp/date",
    )
    CREDENTIAL_EXPIRES_AT: str = Field(
        default="{}",
        description="JSON map of fixed provider id to ISO-8601 credential expiry timestamp/date",
    )
    CREDENTIAL_ROTATION_MAX_AGE_DAYS: int = Field(
        default=90,
        ge=1,
        le=3650,
        description="Maximum credential age in days before rotation is due",
    )
    TEAM_PLAN_MAX_SEATS: int = 5
    PLAN_TRIAL_DAYS: int = Field(
        default=14,
        ge=0,
        le=90,
        description="Default explicit trial length when an admin grants a trialing plan",
    )
    STUDENT_EMAIL_ALLOWED_SUFFIXES: List[str] = Field(
        default=[".edu", ".edu.in", ".ac.in"],
        description="Allowed student email suffixes for discounted student plans",
    )
    # B59 user-referral policy. No monetary reward is inferred in code: an
    # operator must explicitly enable the programme and choose extension days.
    # Affiliate payouts, commissions, and cash credits are deliberately out of
    # scope until a separately reviewed provider/accounting integration exists.
    REFERRAL_PROGRAM_ENABLED: bool = Field(default=False, description="Enable user-to-user referrals")
    REFERRAL_REWARD_DAYS: int = Field(
        default=0,
        ge=0,
        le=3650,
        description="Configured paid-plan extension days per qualifying referred customer (0 = unavailable)",
    )
    REFERRAL_QUALIFYING_PLAN_FAMILIES: List[str] = Field(
        default=["basic", "pro", "byok", "student", "team", "weekly", "lifetime"],
        description="Paid plan families whose server-verified payment qualifies a referral",
    )
    REFERRAL_MAX_ATTRIBUTIONS_PER_REFERRER: int = Field(
        default=1000,
        ge=1,
        le=100000,
        description="Abuse bound on lifetime referred accounts per user",
    )
    REFERRAL_ATTRIBUTION_WINDOW_HOURS: int = Field(
        default=24,
        ge=1,
        le=168,
        description="Maximum account age allowed when claiming a first-touch referral",
    )
    DEV_API_DAILY_LIMIT_FREE: int = 10
    DEV_API_DAILY_LIMIT_BASIC: int = 100
    DEV_API_DAILY_LIMIT_PRO: int = 1000
    DEV_API_DAILY_LIMIT_BYOK: int = 500

    # Deployment target
    DEPLOY_TARGET: str = Field(default="local", description="Deployment target: 'local' (Celery) or 'modal'")

    # Redis Config
    REDIS_URL: str = Field(default="redis://localhost:6379/0", description="Redis URL for job queue")
    REDIS_CACHE_URL: str = Field(default="redis://localhost:6379/1", description="Redis URL for caching")
    REDIS_PASSWORD: str = Field(default="", description="Redis password")
    REDIS_MAX_CONNECTIONS: int = Field(default=20, description="Redis max connections")

    # Opt-in backups for explicitly disposable, content-addressed caches only.
    # REDIS_CACHE_URL remains authoritative for quotas, OAuth and payment locks.
    DISPOSABLE_CACHE_BACKUPS: List[DisposableCacheEndpoint] = Field(default_factory=list, max_length=3, repr=False)
    DISPOSABLE_CACHE_QUOTA_COOLDOWN_SECONDS: int = Field(default=3600, ge=60, le=86400)
    DISPOSABLE_CACHE_ERROR_COOLDOWN_SECONDS: int = Field(default=30, ge=1, le=3600)
    DISPOSABLE_CACHE_TIMEOUT_SECONDS: float = Field(default=1.0, gt=0, le=5)

    # Upstash Redis (for Modal deployment)
    UPSTASH_REDIS_REST_URL: str = Field(default="", description="Upstash Redis REST URL")
    UPSTASH_REDIS_REST_TOKEN: str = Field(default="", description="Upstash Redis REST token")
    UPSTASH_MANAGEMENT_EMAIL: str = Field(
        default="",
        description="Upstash account email for read-only capacity monitoring",
    )
    UPSTASH_MANAGEMENT_API_KEY: str = Field(
        default="",
        description="Upstash Developer API key for read-only capacity monitoring",
    )
    UPSTASH_REDIS_DATABASE_ID: str = Field(
        default="",
        description="Upstash database ID whose monthly request capacity is monitored",
    )
    REDIS_CAPACITY_WARNING_RATIO: float = Field(default=0.80, gt=0, lt=1)
    REDIS_CAPACITY_CRITICAL_RATIO: float = Field(default=0.95, gt=0, le=1)
    REDIS_CAPACITY_CACHE_SECONDS: int = Field(default=300, ge=30, le=3600)

    # Celery Configuration
    CELERY_BROKER_URL: str = Field(default="redis://localhost:6379/0", description="Celery broker URL")
    CELERY_RESULT_BACKEND: str = Field(default="redis://localhost:6379/0", description="Celery result backend URL")
    CELERY_TASK_SERIALIZER: str = Field(default="json", description="Celery task serializer")
    CELERY_RESULT_SERIALIZER: str = Field(default="json", description="Celery result serializer")
    CELERY_ACCEPT_CONTENT: List[str] = Field(default=["json"], description="Celery accepted content types")
    CELERY_TIMEZONE: str = Field(default="UTC", description="Celery timezone")
    CELERY_ENABLE_UTC: bool = Field(default=True, description="Enable UTC in Celery")

    # Job Management Configuration
    JOB_RESULT_TTL: int = Field(default=86400, description="Job result TTL in seconds (24 hours)")
    JOB_RETRY_ATTEMPTS: int = Field(default=3, description="Maximum job retry attempts")
    JOB_RETRY_DELAY: int = Field(default=60, description="Job retry delay in seconds")

    # WebSocket Configuration
    WEBSOCKET_ENABLED: bool = Field(default=True, description="Enable WebSocket for real-time updates")
    WEBSOCKET_HEARTBEAT_INTERVAL: int = Field(default=30, description="WebSocket heartbeat interval in seconds")

    # Subscription Plans (customer-facing copy).
    # NOTE: the "compilations" / "optimizations" entries below are PLACEHOLDERS —
    # they are overwritten at import time from the enforced PLAN_QUOTAS table
    # (see _sync_plan_feature_copy at the bottom of this module), so the pricing
    # page can never advertise a number the meter does not honour.
    SUBSCRIPTION_PLANS: dict = Field(default={
        "free": {
            "name": "Free",
            "price": 0,
            "currency": "INR",
            "interval": "month",
            "billing_period": "monthly",
            "plan_family": "free",
            "discount_percent": 0,
            "features": {
                "compilations": 3,
                "optimizations": 0,
                "historyRetention": 0,
                "prioritySupport": False,
                "apiAccess": False
            }
        },
        "basic": {
            "name": "Basic",
            "price": 29900,  # 299 INR in paise
            "currency": "INR",
            "interval": "month",
            "billing_period": "monthly",
            "plan_family": "basic",
            "discount_percent": 0,
            "features": {
                "compilations": 400,
                "optimizations": 10,
                "historyRetention": 30,
                "prioritySupport": False,
                "apiAccess": False
            }
        },
        "basic_annual": {
            "name": "Basic Annual",
            "price": 287100,  # 20% off 12 months
            "currency": "INR",
            "interval": "year",
            "billing_period": "annual",
            "plan_family": "basic",
            "discount_percent": 20,
            "monthly_equivalent_price": 23925,
            "features": {
                "compilations": 400,
                "optimizations": 10,
                "historyRetention": 30,
                "prioritySupport": False,
                "apiAccess": False
            }
        },
        "pro": {
            "name": "Pro",
            "price": 59900,  # 599 INR in paise
            "currency": "INR",
            "interval": "month",
            "billing_period": "monthly",
            "plan_family": "pro",
            "discount_percent": 0,
            "features": {
                "compilations": "unlimited",
                "optimizations": "unlimited",
                "historyRetention": 365,
                "prioritySupport": True,
                "apiAccess": True
            }
        },
        "pro_annual": {
            "name": "Pro Annual",
            "price": 575000,
            "currency": "INR",
            "interval": "year",
            "billing_period": "annual",
            "plan_family": "pro",
            "discount_percent": 20,
            "monthly_equivalent_price": 47917,
            "features": {
                "compilations": "unlimited",
                "optimizations": "unlimited",
                "historyRetention": 365,
                "prioritySupport": True,
                "apiAccess": True
            }
        },
        "byok": {
            "name": "BYOK (Bring Your Own Key)",
            "price": 19900,  # 199 INR in paise
            "currency": "INR",
            "interval": "month",
            "billing_period": "monthly",
            "plan_family": "byok",
            "discount_percent": 0,
            "features": {
                "compilations": "unlimited",
                "optimizations": "unlimited",
                "historyRetention": 365,
                "prioritySupport": True,
                "apiAccess": True,
                "customModels": True
            }
        },
        "byok_annual": {
            "name": "BYOK Annual",
            "price": 191000,
            "currency": "INR",
            "interval": "year",
            "billing_period": "annual",
            "plan_family": "byok",
            "discount_percent": 20,
            "monthly_equivalent_price": 15917,
            "features": {
                "compilations": "unlimited",
                "optimizations": "unlimited",
                "historyRetention": 365,
                "prioritySupport": True,
                "apiAccess": True,
                "customModels": True
            }
        },
        "student": {
            "name": "Student",
            "price": 29900,
            "currency": "INR",
            "interval": "month",
            "billing_period": "monthly",
            "plan_family": "pro",
            "discount_percent": 50,
            "requires_student_verification": True,
            "features": {
                "compilations": "unlimited",
                "optimizations": "unlimited",
                "historyRetention": 365,
                "prioritySupport": True,
                "apiAccess": True
            }
        },
        "team": {
            "name": "Team",
            "price": 249900,
            "currency": "INR",
            "interval": "month",
            "billing_period": "monthly",
            "plan_family": "team",
            "discount_percent": 0,
            "max_seats": 5,
            "features": {
                "compilations": "unlimited",
                "optimizations": "unlimited",
                "historyRetention": 365,
                "prioritySupport": True,
                "apiAccess": True,
                "teamSeats": 5
            }
        },
        # B57 SKUs intentionally have no commercial default. Their price and
        # provider mapping are operator-configured below; get_subscription_plans
        # omits them until fully configured.
        "weekly": {
            "name": "Weekly",
            "price": 0,
            "currency": "INR",
            "interval": "week",
            "billing_period": "weekly",
            "plan_family": "pro",
            # One-time 7-day Pro pass. Never a recurring Dodo subscription.
            "purchase_type": "one_time",
            "access_days": 7,
            "configuration_required": True,
            "features": {
                "compilations": "unlimited",
                "optimizations": "unlimited",
                "historyRetention": 365,
                "prioritySupport": True,
                "apiAccess": True,
            },
        },
        "lifetime": {
            "name": "Lifetime",
            "price": 0,
            "currency": "INR",
            "interval": "lifetime",
            "billing_period": "lifetime",
            "plan_family": "pro",
            "purchase_type": "one_time",
            "configuration_required": True,
            "features": {
                "compilations": "unlimited",
                "optimizations": "unlimited",
                "historyRetention": 365,
                "prioritySupport": True,
                "apiAccess": True,
            },
        }
    })

    # Zotero integration (Feature 42)
    ZOTERO_CLIENT_KEY: str = Field(default="", description="Zotero OAuth 1.0a client key")
    ZOTERO_CLIENT_SECRET: str = Field(default="", description="Zotero OAuth 1.0a client secret")
    ZOTERO_REDIRECT_URI: str = Field(default="", description="Zotero OAuth callback URI (e.g. https://yourdomain.com/zotero/callback)")

    # Mendeley integration (Feature 42)
    MENDELEY_CLIENT_ID: str = Field(default="", description="Mendeley OAuth 2.0 client ID")
    MENDELEY_CLIENT_SECRET: str = Field(default="", description="Mendeley OAuth 2.0 client secret")
    MENDELEY_REDIRECT_URI: str = Field(default="", description="Mendeley OAuth callback URI (e.g. https://yourdomain.com/mendeley/callback)")

    # Dropbox integration (Feature 77)
    DROPBOX_APP_KEY: str = Field(default="", description="Dropbox OAuth 2.0 app key")
    DROPBOX_APP_SECRET: str = Field(default="", description="Dropbox OAuth 2.0 app secret")
    DROPBOX_REDIRECT_URI: str = Field(
        default="http://localhost:8030/dropbox/callback",
        description="Dropbox OAuth callback URI",
    )

    # DigiLocker India identity verification pilot (#1343). Server-only and
    # disabled by default. Live credentials/onboarding are operator-managed;
    # enabling requires every value below and pins the issuer to the official
    # host. No credential is ever exposed to the browser or logs.
    DIGILOCKER_ENABLED: bool = Field(
        default=False,
        description="Enable the DigiLocker India identity verification pilot",
    )
    DIGILOCKER_CLIENT_ID: str = Field(
        default="",
        description="DigiLocker OIDC client id (server only)",
    )
    DIGILOCKER_CLIENT_SECRET: str = Field(
        default="",
        repr=False,
        description="DigiLocker OIDC client secret (server only)",
    )
    DIGILOCKER_REDIRECT_URI: str = Field(
        default="",
        description="DigiLocker OIDC callback URI registered with DigiLocker",
    )
    DIGILOCKER_ISSUER: str = Field(
        default=DIGILOCKER_OFFICIAL_ISSUER,
        description="Pinned official DigiLocker OIDC issuer",
    )
    DIGILOCKER_IDENTITY_SUBJECT_HMAC_KEY: str = Field(
        default="",
        repr=False,
        description="Server-only HMAC-SHA256 key used to pseudonymize the DigiLocker subject",
    )

    @property
    def normalized_environment(self) -> str:
        """Return the normalized deployment environment name."""
        return (self.ENVIRONMENT or "development").strip().lower()

    @property
    def normalized_billing_mode(self) -> str:
        """Return the normalized billing mode."""
        return (self.BILLING_MODE or "auto").strip().lower()

    def provider_oauth_configuration(self) -> dict[str, dict[str, Any]]:
        """Return read-only provider OAuth configuration status.

        This is safe to expose to admins: it reports whether each credential
        pair and callback URI is present, never the credential value itself.
        """
        providers = {
            "google_drive": {
                "credentials": (self.GOOGLE_DRIVE_CLIENT_ID, self.GOOGLE_DRIVE_CLIENT_SECRET),
                "redirect_uri": self.GOOGLE_DRIVE_REDIRECT_URI,
            },
            "github": {
                "credentials": (self.GITHUB_CLIENT_ID, self.GITHUB_CLIENT_SECRET),
                "redirect_uri": self.GITHUB_OAUTH_REDIRECT_URI,
            },
            "dropbox": {
                "credentials": (self.DROPBOX_APP_KEY, self.DROPBOX_APP_SECRET),
                "redirect_uri": self.DROPBOX_REDIRECT_URI,
            },
            "zotero": {
                "credentials": (self.ZOTERO_CLIENT_KEY, self.ZOTERO_CLIENT_SECRET),
                "redirect_uri": self.ZOTERO_REDIRECT_URI,
            },
            "mendeley": {
                "credentials": (self.MENDELEY_CLIENT_ID, self.MENDELEY_CLIENT_SECRET),
                "redirect_uri": self.MENDELEY_REDIRECT_URI,
            },
        }
        production = self.is_production_like()
        status: dict[str, dict[str, Any]] = {}
        for provider, config in providers.items():
            credentials = tuple(value.strip() for value in config["credentials"])
            redirect_uri = (config["redirect_uri"] or "").strip()
            credential_count = sum(1 for value in credentials if value)

            parsed = urlsplit(redirect_uri) if redirect_uri else None
            host = (parsed.hostname or "").lower() if parsed is not None else ""
            callback_valid = bool(
                parsed is not None
                and parsed.scheme in {"http", "https"}
                and host
                and parsed.username is None
                and parsed.password is None
            )
            if production and host in {"localhost", "127.0.0.1", "0.0.0.0", "::1"}:
                callback_valid = False

            if credential_count == 0:
                state = "not_configured"
            elif credential_count != 2:
                state = "incomplete_credentials"
            elif not redirect_uri:
                state = "missing_callback"
            elif not callback_valid:
                state = "invalid_callback"
            else:
                state = "configured"

            status[provider] = {
                "provider": provider,
                "status": state,
                "credentials_configured": credential_count == 2,
                "callback_configured": bool(redirect_uri),
                "callback_valid": callback_valid,
                "callback_host": host or None,
            }
        return status

    def google_search_console_configuration(self) -> dict[str, Any]:
        """Return safe configuration state for the Search Console integration.

        The service-account value is never included in this status payload.
        Blank credentials and property report ``disabled``; partial, malformed
        or unsafe values report ``invalid`` and must fail closed.
        """
        raw_credentials = (self.GOOGLE_SEARCH_CONSOLE_SERVICE_ACCOUNT_JSON_B64 or "").strip()
        raw_property = (self.GOOGLE_SEARCH_CONSOLE_PROPERTY or "").strip()
        status: dict[str, Any] = {
            "status": "disabled",
            "configured": False,
            "service_account_configured": bool(raw_credentials),
            "property_configured": bool(raw_property),
            "property": None,
            "missing": [],
            "reason": None,
        }
        if not raw_credentials and not raw_property:
            return status

        missing: list[str] = []
        if not raw_credentials:
            missing.append("GOOGLE_SEARCH_CONSOLE_SERVICE_ACCOUNT_JSON_B64")
        if not raw_property:
            missing.append("GOOGLE_SEARCH_CONSOLE_PROPERTY")
        if missing:
            status.update(
                status="invalid",
                missing=missing,
                reason="partial_configuration",
            )
            return status

        try:
            parse_google_search_console_service_account(raw_credentials)
        except ValueError as exc:
            status.update(status="invalid", reason=str(exc) or "invalid_service_account")
            return status
        try:
            property_value = validate_google_search_console_property(raw_property)
        except ValueError as exc:
            status.update(status="invalid", reason=str(exc) or "invalid_property")
            return status

        status.update(
            status="configured",
            configured=True,
            property=property_value,
        )
        return status

    def google_search_console_configuration_errors(self) -> list[str]:
        """Return production-blocking Search Console configuration errors."""
        if not self.is_production_like():
            return []
        state = self.google_search_console_configuration()
        if state["status"] != "invalid":
            return []
        reason = state.get("reason") or "invalid_configuration"
        if reason == "partial_configuration":
            missing = ", ".join(state.get("missing") or [])
            return [f"google_search_console: partial configuration (missing {missing})"]
        return [f"google_search_console: invalid configuration ({reason})"]

    def validate_google_search_console_configuration(self) -> None:
        """Fail production boot when a configured Search Console key is invalid."""
        errors = self.google_search_console_configuration_errors()
        if errors:
            raise ValueError(
                "Search Console configuration is invalid: " + "; ".join(errors)
            )

    def provider_oauth_configuration_errors(self) -> list[str]:
        """Return production-blocking provider OAuth configuration errors."""
        if not self.is_production_like():
            return []
        errors: list[str] = []
        configured_any = False
        for provider, item in self.provider_oauth_configuration().items():
            if item["status"] == "not_configured":
                continue
            configured_any = True
            if item["status"] == "incomplete_credentials":
                errors.append(f"{provider}: credentials are partially configured")
            elif item["status"] == "missing_callback":
                errors.append(f"{provider}: OAuth callback URI is missing")
            elif item["status"] == "invalid_callback":
                errors.append(
                    f"{provider}: OAuth callback URI must be an absolute non-localhost URL"
                )
        if configured_any:
            frontend = urlsplit(self.FRONTEND_URL or "")
            frontend_host = (frontend.hostname or "").lower()
            if (
                frontend.scheme not in {"http", "https"}
                or not frontend_host
                or frontend.username is not None
                or frontend.password is not None
            ):
                errors.append(
                    "FRONTEND_URL must be an absolute http(s) URL when integrations are configured"
                )
            elif frontend_host in {"localhost", "127.0.0.1", "0.0.0.0", "::1"}:
                errors.append("FRONTEND_URL must not point at localhost when integrations are configured")
        if self.is_production_like():
            errors.extend(
                f"digilocker: {error}"
                for error in self.digilocker_configuration_errors()
            )
        return errors

    def validate_provider_oauth_configuration(self) -> None:
        """Fail boot when a configured provider cannot complete its OAuth flow."""
        errors = self.provider_oauth_configuration_errors()
        if errors:
            raise ValueError(
                "Provider OAuth configuration is incomplete: " + "; ".join(sorted(errors))
            )

    def digilocker_configuration_errors(self) -> list[str]:
        """Return fail-closed configuration errors for the DigiLocker pilot.

        Disabled (the default) never blocks boot, even if stale partial values
        remain in the environment. Once enabled, every credential, the HMAC
        key, a safe callback/frontend URL and the pinned official issuer are
        required. Values are never echoed in error messages.
        """
        if not self.DIGILOCKER_ENABLED:
            return []

        errors: list[str] = []
        client_id = (self.DIGILOCKER_CLIENT_ID or "").strip()
        client_secret = (self.DIGILOCKER_CLIENT_SECRET or "").strip()
        hmac_key = (self.DIGILOCKER_IDENTITY_SUBJECT_HMAC_KEY or "").strip()
        issuer = (self.DIGILOCKER_ISSUER or "").strip()
        redirect_uri = (self.DIGILOCKER_REDIRECT_URI or "").strip()

        if not client_id:
            errors.append("DIGILOCKER_CLIENT_ID is required")
        if not client_secret:
            errors.append("DIGILOCKER_CLIENT_SECRET is required")
        elif any(marker in client_secret.lower() for marker in _DIGILOCKER_PLACEHOLDER_MARKERS):
            errors.append("DIGILOCKER_CLIENT_SECRET must not be a placeholder value")
        if not hmac_key:
            errors.append("DIGILOCKER_IDENTITY_SUBJECT_HMAC_KEY is required")
        else:
            if len(hmac_key) < 32:
                errors.append("DIGILOCKER_IDENTITY_SUBJECT_HMAC_KEY must be at least 32 characters")
            if any(marker in hmac_key.lower() for marker in _DIGILOCKER_PLACEHOLDER_MARKERS):
                errors.append("DIGILOCKER_IDENTITY_SUBJECT_HMAC_KEY must not be a placeholder value")

        if issuer.rstrip("/") != DIGILOCKER_OFFICIAL_ISSUER:
            errors.append(
                f"DIGILOCKER_ISSUER must be pinned to {DIGILOCKER_OFFICIAL_ISSUER}"
            )

        production = self.is_production_like()
        if not redirect_uri:
            errors.append("DIGILOCKER_REDIRECT_URI is required")
        else:
            parsed = urlsplit(redirect_uri)
            host = (parsed.hostname or "").lower()
            redirect_valid = bool(
                parsed.scheme in {"http", "https"}
                and host
                and parsed.username is None
                and parsed.password is None
            )
            if not redirect_valid:
                errors.append("DIGILOCKER_REDIRECT_URI must be an absolute http(s) URL")
            elif production and (
                parsed.scheme != "https"
                or host in {"localhost", "127.0.0.1", "0.0.0.0", "::1"}
            ):
                errors.append(
                    "DIGILOCKER_REDIRECT_URI must be an absolute https non-localhost URL in production"
                )

        frontend = urlsplit(self.FRONTEND_URL or "")
        frontend_host = (frontend.hostname or "").lower()
        frontend_valid = bool(
            frontend.scheme in {"http", "https"}
            and frontend_host
            and frontend.username is None
            and frontend.password is None
        )
        if not frontend_valid:
            errors.append("FRONTEND_URL must be an absolute http(s) URL when DigiLocker verification is enabled")
        elif production and frontend_host in {"localhost", "127.0.0.1", "0.0.0.0", "::1"}:
            errors.append("FRONTEND_URL must not point at localhost when DigiLocker verification is enabled")
        return errors

    def validate_digilocker_configuration(self) -> None:
        """Fail closed when DigiLocker is enabled with incomplete/insecure config."""
        errors = self.digilocker_configuration_errors()
        if errors:
            raise ValueError(
                "DigiLocker configuration is incomplete or insecure: " + "; ".join(sorted(errors))
            )

    def digilocker_is_configured(self) -> bool:
        """Return whether the pilot is enabled with a valid complete configuration."""
        return bool(self.DIGILOCKER_ENABLED and not self.digilocker_configuration_errors())

    def is_production_like(self) -> bool:
        """Return whether the app is running in a production-like environment."""
        return self.normalized_environment in {"production", "staging"}

    def effective_cors_origins(self) -> List[str]:
        """Return the CORS origins that should actually be allowed.

        CONFIG-002: In production-like environments, localhost/127.0.0.1 origins
        must not be part of the credentialed allow-list (they would let any local
        page make credentialed cross-origin calls). They are stripped here while
        dev behavior is left unchanged.
        """
        origins = list(self.CORS_ORIGINS or [])
        if self.is_production_like():
            origins = [
                o
                for o in origins
                if "localhost" not in o and "127.0.0.1" not in o
            ]
        return origins

    def billing_credentials_configured(self) -> bool:
        """Return whether the active Dodo mode has both API and webhook keys."""
        return bool(self.dodo_api_key and self.dodo_webhook_key)

    @property
    def normalized_dodo_mode(self) -> str:
        return (self.DODO_MODE or "test").strip().lower()

    @property
    def dodo_api_key(self) -> str:
        return self.DODO_LIVE_API_KEY if self.normalized_dodo_mode == "live" else self.DODO_TEST_API_KEY

    @property
    def dodo_webhook_key(self) -> str:
        return self.DODO_LIVE_WEBHOOK_KEY if self.normalized_dodo_mode == "live" else self.DODO_TEST_WEBHOOK_KEY

    @property
    def dodo_business_id(self) -> str:
        return self.DODO_LIVE_BUSINESS_ID if self.normalized_dodo_mode == "live" else self.DODO_TEST_BUSINESS_ID

    @property
    def dodo_api_base_url(self) -> str:
        return "https://live.dodopayments.com" if self.normalized_dodo_mode == "live" else "https://test.dodopayments.com"

    def dodo_product_id(self, plan_id: str | None) -> str:
        plan = (plan_id or "").strip().lower()
        product_key = {
            "basic": "BASIC_MONTHLY", "basic_annual": "BASIC_ANNUAL",
            "pro": "PRO_MONTHLY", "pro_annual": "PRO_ANNUAL",
            "byok": "BYOK_MONTHLY", "byok_annual": "BYOK_ANNUAL",
            "student": "STUDENT", "team": "TEAM", "weekly": "WEEKLY", "lifetime": "LIFETIME",
        }.get(plan)
        if not product_key:
            return ""
        mode = "LIVE" if self.normalized_dodo_mode == "live" else "TEST"
        return getattr(self, f"DODO_{mode}_PRODUCT_{product_key}", "")

    def legacy_dodo_product_plan(self, product_id: str | None) -> str:
        """Resolve a retired provider product ID to its local plan.

        Older subscriptions can outlive a product catalog change. Hard-coding
        them in webhook handlers would be opaque; this explicit map keeps the
        compatibility surface small and operator-editable.
        """
        if not product_id:
            return ""
        try:
            mapping = json.loads(self.DODO_LEGACY_PRODUCT_MAP or "{}")
        except (TypeError, ValueError):
            return ""
        if not isinstance(mapping, dict):
            return ""
        plan = mapping.get(str(product_id))
        return str(plan) if isinstance(plan, str) else ""

    def model_post_init(self, __context) -> None:
        """Validate required settings at startup."""
        if self.DISPOSABLE_CACHE_BACKUPS:
            primary = DisposableCacheEndpoint(transport="redis", url=self.REDIS_CACHE_URL)
            hosts = [urlsplit(endpoint.url.get_secret_value()).hostname.lower().rstrip(".")
                     for endpoint in [primary, *self.DISPOSABLE_CACHE_BACKUPS]]
            if len(hosts) != len(set(hosts)):
                raise ValueError("Disposable cache backups must use distinct database hosts, including the primary")

        billing_mode = self.normalized_billing_mode
        if billing_mode not in {"disabled", "auto", "required"}:
            raise ValueError(
                "BILLING_MODE must be one of: disabled, auto, required."
            )

        if self.REDIS_CAPACITY_WARNING_RATIO >= self.REDIS_CAPACITY_CRITICAL_RATIO:
            raise ValueError(
                "REDIS_CAPACITY_WARNING_RATIO must be lower than "
                "REDIS_CAPACITY_CRITICAL_RATIO."
            )

        if self.COMPILE_ADMISSION_RESERVATION_TTL_SECONDS <= self.COMPILE_ADMISSION_RETRY_AFTER_SECONDS:
            raise ValueError(
                "COMPILE_ADMISSION_RESERVATION_TTL_SECONDS must exceed "
                "COMPILE_ADMISSION_RETRY_AFTER_SECONDS."
            )

        if self.JOB_IDEMPOTENCY_RESULT_TTL_SECONDS <= self.JOB_IDEMPOTENCY_CLAIM_TTL_SECONDS:
            raise ValueError(
                "JOB_IDEMPOTENCY_RESULT_TTL_SECONDS must exceed "
                "JOB_IDEMPOTENCY_CLAIM_TTL_SECONDS."
            )

        capacity_credentials = (
            self.UPSTASH_MANAGEMENT_EMAIL,
            self.UPSTASH_MANAGEMENT_API_KEY,
            self.UPSTASH_REDIS_DATABASE_ID,
        )
        if any(capacity_credentials) and not all(capacity_credentials):
            raise ValueError(
                "UPSTASH_MANAGEMENT_EMAIL, UPSTASH_MANAGEMENT_API_KEY, and "
                "UPSTASH_REDIS_DATABASE_ID must be configured together."
            )

        # The DigiLocker pilot is disabled by default; when explicitly enabled,
        # incomplete or insecure configuration fails closed at construction
        # time even when unrelated deployment env validation is skipped.
        self.validate_digilocker_configuration()

        if os.environ.get("SKIP_ENV_VALIDATION") == "true":
            return
        missing = []
        if not self.DATABASE_URL:
            missing.append("DATABASE_URL")
        if not self.BETTER_AUTH_SECRET:
            missing.append("BETTER_AUTH_SECRET")
        if not self.JWT_SECRET_KEY:
            missing.append("JWT_SECRET_KEY")
        if self.is_production_like() and not self.API_KEY_ENCRYPTION_KEY:
            missing.append("API_KEY_ENCRYPTION_KEY")
        if missing:
            raise ValueError(
                f"Missing required environment variables: {', '.join(missing)}. "
                f"Copy backend/.env.example to backend/.env and fill in the values."
            )

        # Reject placeholder / weak secrets in production-like environments so a
        # copied-but-unedited .env.example never ships with a known signing secret.
        if self.is_production_like():
            insecure = []
            for name, value in (
                ("BETTER_AUTH_SECRET", self.BETTER_AUTH_SECRET),
                ("JWT_SECRET_KEY", self.JWT_SECRET_KEY),
            ):
                if "change-me" in value.lower() or "your-" in value.lower():
                    insecure.append(f"{name} is a placeholder value")
                elif len(value) < 32:
                    insecure.append(f"{name} is too short (<32 chars)")
            if insecure:
                raise ValueError(
                    "Insecure secrets in production: "
                    + "; ".join(insecure)
                    + ". Generate strong secrets with: openssl rand -hex 32"
                )

        if self.API_KEY_ENCRYPTION_KEY:
            try:
                Fernet(self.API_KEY_ENCRYPTION_KEY.encode("utf-8"))
            except Exception as exc:
                raise ValueError(
                    "API_KEY_ENCRYPTION_KEY must be a valid Fernet key. "
                    "Generate one with: python -c \"from cryptography.fernet import Fernet; "
                    "print(Fernet.generate_key().decode())\""
                ) from exc

        if self.normalized_dodo_mode not in {"test", "live"}:
            raise ValueError("DODO_MODE must be 'test' or 'live'.")
        active_dodo_fields = (self.dodo_api_key, self.dodo_webhook_key)
        if (
            billing_mode != "disabled" and self.is_production_like()
            and any(active_dodo_fields) and self.normalized_dodo_mode != "live"
        ):
            raise ValueError("Production Dodo billing requires DODO_MODE=live.")
        if billing_mode == "required" and not all(active_dodo_fields):
            raise ValueError("BILLING_MODE=required needs the active Dodo API key and webhook signing key.")
        if billing_mode != "disabled" and any(active_dodo_fields) and not all(active_dodo_fields):
            raise ValueError("Set the active Dodo API key and webhook signing key together, or disable billing.")

        # CONFIG-001: Warn when MinIO credentials are still at insecure default values
        # in a production-like environment.
        _MINIO_DEFAULT_KEYS = {"minioadmin", "minioadmin_secret", ""}
        if self.is_production_like() and (
            self.MINIO_ACCESS_KEY in _MINIO_DEFAULT_KEYS
            or self.MINIO_SECRET_KEY in _MINIO_DEFAULT_KEYS
        ):
            _config_logger.warning(
                "MINIO credentials are using default values — this is a security risk in production"
            )

        # OBS-004: Warn when REDIS_URL is empty or pointing at localhost in production.
        #
        # REDIS_CACHE_URL is checked with it because the quota meter lives there,
        # not on REDIS_URL, and consume_quota fails CLOSED — an unreachable cache
        # Redis 503s every metered route for free and basic users while unlimited
        # plans sail through. It was the only production-critical Redis with no
        # startup validation at all.
        _REDIS_LOCALHOST_PREFIXES = ("redis://localhost", "redis://127.0.0.1")
        for _var, _value in (
            ("REDIS_URL", self.REDIS_URL),
            ("REDIS_CACHE_URL", self.REDIS_CACHE_URL),
        ):
            if self.is_production_like() and (
                not _value or _value.startswith(_REDIS_LOCALHOST_PREFIXES)
            ):
                _config_logger.warning(
                    "%s is %s — using a localhost Redis in production is likely misconfigured",
                    _var,
                    repr(_value) if _value else "empty",
                )

        # Provider OAuth callbacks have unsafe localhost/empty defaults. A
        # production deployment that configured credentials but left a callback
        # unset would fail only after a user clicked Connect (503/localhost
        # redirect), so reject that state at boot instead.
        self.validate_provider_oauth_configuration()
        self.validate_google_search_console_configuration()

    def admin_email_set(self) -> set[str]:
        """Return the union of ADMIN_EMAIL + ADMIN_EMAILS, lowercased and stripped.

        Empty entries are dropped. Backward-compatible: ADMIN_EMAIL alone still
        works.
        """
        emails: set[str] = set()
        for raw in [self.ADMIN_EMAIL, *self.ADMIN_EMAILS.split(",")]:
            cleaned = (raw or "").strip().lower()
            if cleaned:
                emails.add(cleaned)
        return emails


# Global settings instance
settings = Settings()


PLAN_FAMILY_ALIASES = {
    "free": "free",
    "basic": "basic",
    "basic_monthly": "basic",
    "basic_annual": "basic",
    "pro": "pro",
    "pro_monthly": "pro",
    "pro_annual": "pro",
    "student": "pro",
    "student_monthly": "pro",
    "byok": "byok",
    "byok_monthly": "byok",
    "byok_annual": "byok",
    "team": "team",
    "team_monthly": "team",
    "team_member": "team",
    "weekly": "pro",
    "lifetime": "pro",
}


def resolve_plan_family(plan_id: str | None) -> str:
    """Map a concrete billing SKU to the feature bucket used by the app."""
    normalized = (plan_id or "free").strip().lower()
    return PLAN_FAMILY_ALIASES.get(normalized, "free")


_ONE_TIME_PLAN_IDS = frozenset({"weekly", "lifetime"})
_FIXED_TERM_ACCESS_DAYS = {"weekly": 7}


def is_one_time_plan(plan_id: str | None) -> bool:
    """Whether a SKU is a one-time purchase, never a recurring subscription.

    Weekly and Lifetime are canonical one-time SKUs. Binding them by ID here
    (instead of only reading catalog copy) keeps an environment override from
    turning Weekly back into a recurring subscription.
    """
    normalized = (plan_id or "").strip().lower()
    if normalized in _ONE_TIME_PLAN_IDS:
        return True
    if normalized in {"", "free"}:
        return False
    return str(get_plan_config(normalized).get("purchase_type") or "").lower() == "one_time"


def get_plan_access_days(plan_id: str | None) -> int | None:
    """Return the fixed access length in days, or ``None`` for indefinite plans."""
    normalized = (plan_id or "").strip().lower()
    if normalized in _FIXED_TERM_ACCESS_DAYS:
        return _FIXED_TERM_ACCESS_DAYS[normalized]
    if normalized in _ONE_TIME_PLAN_IDS or not is_one_time_plan(normalized):
        return None
    raw = get_plan_config(normalized).get("access_days")
    if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0:
        return None
    return raw


def is_fixed_term_plan(plan_id: str | None) -> bool:
    """Whether a one-time purchase grants access for a finite fixed term."""
    return get_plan_access_days(plan_id) is not None


def get_plan_config(plan_id: str | None) -> Dict[str, Any]:
    """Return a defensive copy of plan configuration for the given plan ID."""
    normalized = (plan_id or "free").strip().lower()
    direct = settings.SUBSCRIPTION_PLANS.get(normalized)
    if direct:
        result = deepcopy(direct)
        if normalized == "weekly":
            result["price"] = settings.WEEKLY_AMOUNT_MINOR
            result["currency"] = settings.BILLING_CURRENCY.upper()
            # The approved Weekly offer is always a one-time 7-day Pro pass.
            result["purchase_type"] = "one_time"
            result["access_days"] = _FIXED_TERM_ACCESS_DAYS["weekly"]
            result["interval"] = "week"
            result["billing_period"] = "weekly"
            result["plan_family"] = "pro"
        elif normalized == "lifetime":
            result["price"] = settings.LIFETIME_AMOUNT_MINOR
            result["currency"] = settings.BILLING_CURRENCY.upper()
            result["purchase_type"] = "one_time"
            result["interval"] = "lifetime"
            result["billing_period"] = "lifetime"
            result["plan_family"] = "pro"
        return result

    family = resolve_plan_family(normalized)
    return deepcopy(settings.SUBSCRIPTION_PLANS.get(family, settings.SUBSCRIPTION_PLANS["free"]))


def is_b57_sku_configured(plan_id: str | None) -> bool:
    """Whether a B57 SKU has a complete operator-approved checkout config.

    A zero amount is intentionally treated as unavailable. This prevents a
    missing environment variable from becoming a free lifetime entitlement.
    """
    normalized = (plan_id or "").strip().lower()
    if normalized == "weekly":
        return bool(settings.dodo_product_id("weekly") and settings.WEEKLY_AMOUNT_MINOR > 0)
    if normalized == "lifetime":
        return bool(settings.dodo_product_id("lifetime") and settings.LIFETIME_AMOUNT_MINOR > 0)
    return False


def get_dodo_product_id(plan_id: str | None) -> str:
    """Resolve the server-controlled Dodo catalog product for a concrete SKU."""
    return settings.dodo_product_id(plan_id)


def get_history_retention_days(plan_id: str | None) -> int:
    """Return the advertised and enforced history-retention window in days.

    ``0`` means no retained optimization/checkpoint history for the plan. Unknown
    plans fall back to Free's value so a typo can never extend retention.
    """
    try:
        plan = get_plan_config(plan_id)
        raw = (plan.get("features") or {}).get("historyRetention", 0)
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
            return 0
        return raw
    except Exception:
        return 0


def get_plan_trial_days(plan_id: str | None) -> int:
    """Return the configured explicit trial length for a plan grant."""
    if resolve_plan_family(plan_id) == "free":
        return 0
    return int(settings.PLAN_TRIAL_DAYS)


def get_developer_api_daily_limit(plan_id: str | None) -> int:
    """Return the daily public-API request cap for the effective plan family."""
    family = resolve_plan_family(plan_id)
    return {
        "free": settings.DEV_API_DAILY_LIMIT_FREE,
        "basic": settings.DEV_API_DAILY_LIMIT_BASIC,
        "pro": settings.DEV_API_DAILY_LIMIT_PRO,
        "byok": settings.DEV_API_DAILY_LIMIT_BYOK,
        "team": settings.DEV_API_DAILY_LIMIT_PRO,
    }.get(family, settings.DEV_API_DAILY_LIMIT_FREE)


# Numeric usage quotas metered by the entitlement engine.
#
# ``compilations``   — one LaTeX compile (including the compile inside a
#                      combined run and the watermarked export).
# ``optimizations``  — one user-facing AI resume rewrite (combined, quick
#                      tailor, academic CV convert, /optimize, batch fork).
# ``ai_assists``     — the small one-shot AI helpers in the editor (bullets,
#                      summary, rewrite, translate, error explain, salary
#                      estimate, section reorder, document conversion).
#
# PLAN_QUOTAS below is the ONLY enforced source of truth. The customer-facing
# strings in SUBSCRIPTION_PLANS[...]["features"] are rendered FROM this table
# (see _sync_plan_feature_copy) so pricing copy and enforcement cannot drift.
#
# The window is per dimension AND per plan family: the free tier is deliberately
# generous on compiles (a DAILY window, so nobody is locked out of the editor
# for the rest of the month) and scarce on the expensive LLM rewrites (monthly).
# Signing up must always beat browsing anonymously — the anonymous device trial
# is 3 lifetime uses (trial_service.TRIAL_LIMIT), so every free allowance here
# has to exceed it.
QUOTA_DIMENSIONS = ("compilations", "optimizations", "ai_assists")

QUOTA_WINDOWS = ("day", "month")

# family -> dimension -> (limit, window). limit None == unlimited.
PLAN_QUOTAS: Dict[str, Dict[str, tuple[int | None, str]]] = {
    "free": {
        "compilations": (10, "day"),
        "optimizations": (3, "month"),
        "ai_assists": (25, "month"),
    },
    "basic": {
        "compilations": (400, "month"),
        "optimizations": (10, "month"),
        "ai_assists": (100, "month"),
    },
    "pro": {
        "compilations": (None, "month"),
        "optimizations": (None, "month"),
        "ai_assists": (None, "month"),
    },
    "byok": {
        "compilations": (None, "month"),
        "optimizations": (None, "month"),
        "ai_assists": (None, "month"),
    },
    "team": {
        "compilations": (None, "month"),
        "optimizations": (None, "month"),
        "ai_assists": (None, "month"),
    },
}


def _plan_quota_entry(plan_id: str | None, dimension: str) -> tuple[int | None, str]:
    if dimension not in QUOTA_DIMENSIONS:
        raise KeyError(f"Unknown quota dimension: {dimension!r}")
    family = resolve_plan_family(plan_id)
    quotas = PLAN_QUOTAS.get(family, PLAN_QUOTAS["free"])
    return quotas.get(dimension, PLAN_QUOTAS["free"][dimension])


def get_plan_quota(plan_id: str | None, dimension: str) -> int | None:
    """Return the allowance for a quota dimension, or None if unlimited.

    Raises KeyError for an unknown dimension — quota dimensions are code-defined,
    so a typo must fail loudly rather than silently granting unlimited usage.
    """
    return _plan_quota_entry(plan_id, dimension)[0]


def get_plan_quota_window(plan_id: str | None, dimension: str) -> str:
    """Return the reset window (``day`` or ``month``) for a quota dimension."""
    return _plan_quota_entry(plan_id, dimension)[1]


def format_plan_quota(plan_id: str | None, dimension: str) -> str:
    """Render an allowance as the customer-facing string on the pricing cards."""
    limit, window = _plan_quota_entry(plan_id, dimension)
    if limit is None:
        return "unlimited"
    if limit == 0:
        return "0"
    return f"{limit} / {window}"


def _sync_plan_feature_copy() -> None:
    """Rewrite the advertised feature numbers from the enforced PLAN_QUOTAS.

    SUBSCRIPTION_PLANS doubles as pricing copy (served by /subscriptions/plans)
    and used to double as the enforcement table. Deriving the copy here keeps a
    single source of truth without making the marketing dict authoritative for
    the meter.
    """
    for plan_id, plan in settings.SUBSCRIPTION_PLANS.items():
        features = plan.get("features")
        if not isinstance(features, dict):
            continue
        # Every enforced dimension, not a hard-coded pair: ai_assists is metered
        # at 25/month and returns a 402 like the others, so omitting it here made
        # that limit invisible to the UI and the 402 unpredictable.
        for dimension in QUOTA_DIMENSIONS:
            features[dimension] = format_plan_quota(plan_id, dimension)


_sync_plan_feature_copy()


def get_compile_timeout(user_plan: str) -> int:
    """Return compile timeout (seconds) for a given subscription plan.

    When the compile_timeouts feature flag is disabled (read from Redis via
    sync_get_flag), every user gets the max (pro) timeout.
    """
    try:
        from ..services.feature_flag_service import feature_flag_service
        if not feature_flag_service.sync_get_flag("compile_timeouts"):
            return settings.COMPILE_TIMEOUT_PRO
    except Exception:
        pass
    family = resolve_plan_family(user_plan)
    return {
        "free":  settings.COMPILE_TIMEOUT_FREE,
        "basic": settings.COMPILE_TIMEOUT_BASIC,
        "pro":   settings.COMPILE_TIMEOUT_PRO,
        "byok":  settings.COMPILE_TIMEOUT_BYOK,
        "team":  settings.COMPILE_TIMEOUT_PRO,
    }.get(family, settings.COMPILE_TIMEOUT_FREE)
