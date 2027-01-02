"""Application configuration settings.

This module defines the :class:`Settings` class which centralizes
configuration for the FastAPI Bookings project. Settings are loaded
from environment variables where available and fall back to sensible
defaults otherwise. See the documentation for details on how these
values are used throughout the application.
"""

# BaseSettings moved to pydantic_settings in Pydantic v2
try:
    from pydantic_settings import BaseSettings, SettingsConfigDict
except ImportError:
    # Fallback for environments with Pydantic v1
    from pydantic import BaseSettings
    SettingsConfigDict = dict
from typing import List, Optional
from pydantic import AliasChoices, Field, model_validator


class Settings(BaseSettings):
    """Application configuration.

    Values can be overridden using environment variables. When
    referencing settings in other modules, import the global ``settings``
    instance defined at the bottom of this file.
    """

    # Environment and project
    APP_ENV: str = Field("development", description="Application environment")
    PROJECT_NAME: str = Field("FastAPI Bookings", description="Project name")

    # Database
    DATABASE_URL: str = Field(
        "sqlite:///./fastapi_bookings.db",
        description="Database connection URL",
    )
    ASYNC_DATABASE_URL: str | None = Field(
        None,
        description="Async database connection URL (defaults to asyncpg/aiosqlite converted from DATABASE_URL)",
    )
    DB_POOL_SIZE: int = Field(10, description="PostgreSQL connection pool size")
    DB_MAX_OVERFLOW: int = Field(20, description="PostgreSQL connection pool max overflow")
    DB_POOL_TIMEOUT: int = Field(30, description="PostgreSQL connection pool timeout seconds")
    DB_POOL_RECYCLE: int = Field(1800, description="PostgreSQL connection recycle seconds (30m)")

    # Redis
    REDIS_URL: str = Field(
        "redis://127.0.0.1:6380/0",
        description="Redis connection URL for caching, rate limiting, and ephemeral state",
    )

    @property
    def async_database_url(self) -> str:
        """Derive the async database connection string."""
        if self.ASYNC_DATABASE_URL:
            return self.ASYNC_DATABASE_URL
        url = self.DATABASE_URL
        if url.startswith("postgresql+psycopg2://"):
            return url.replace("postgresql+psycopg2://", "postgresql+asyncpg://", 1)
        if url.startswith("postgresql://"):
            return url.replace("postgresql://", "postgresql+asyncpg://", 1)
        if url.startswith("postgres://"):
            return url.replace("postgres://", "postgresql+asyncpg://", 1)
        if url.startswith("sqlite:///"):
            return url.replace("sqlite:///", "sqlite+aiosqlite:///", 1)
        if url.startswith("sqlite://"):
            return url.replace("sqlite://", "sqlite+aiosqlite://", 1)
        return url

    # Verification request source accounting. Forwarded headers are ignored
    # unless the socket peer is explicitly included in these CIDR ranges.
    PHONE_VERIFICATION_TRUSTED_PROXIES: str = ""
    PHONE_VERIFICATION_SOURCE_LIMIT: int = 100

    # Security
    SECRET_KEY: str = Field(
        "changeme",
        description="Secret key used to sign JWT tokens",
    )
    ACCESS_TOKEN_EXPIRE_MINUTES: int = Field(
        60 * 24 * 7,
        description="Number of minutes an access token is valid",
    )
    LOCAL_AUTH_BYPASS: bool = Field(
        False,
        description="Allow the local-development admin authentication bypass. Never enable in production.",
    )
    # Public API key for client tokens
    PUBLIC_API_KEY: str = Field(
        "local-public-key-change-me",
        description="API key used by the public widget to obtain a token",
    )
    GOOGLE_CLIENT_ID: Optional[str] = Field(
        None,
        description="Google OAuth2 Client ID for SSO and Google Calendar 2-way sync",
    )
    GOOGLE_CLIENT_SECRET: Optional[str] = Field(
        None,
        description="Google OAuth2 Client Secret for Google Calendar 2-way sync",
    )
    GOOGLE_CALENDAR_REDIRECT_URI: Optional[str] = Field(
        None,
        description="Explicit OAuth2 redirect URI for Google Calendar callback (defaults to {PUBLIC_BASE_URL}/api/integrations/google-calendar/callback)",
    )
    GOOGLE_CALENDAR_SYNC_WORKER_ENABLED: bool = Field(
        True,
        description="Legacy compatibility setting; Google Calendar inbound sync is disabled and this value is ignored",
    )

    GOOGLE_CALENDAR_OUTBOUND_DURABLE_ENABLED: bool = Field(
        False,
        description="Enable the staged PostgreSQL Google booking-update worker; default is paused",
    )

    # Logto Identity Configuration (WP1)
    LOGTO_ENDPOINT: str = Field(
        "",
        description="Logto instance endpoint URL (e.g. https://auth.example.com)",
    )
    LOGTO_APP_ID: str = Field(
        "",
        description="Logto application client ID",
    )
    LOGTO_APP_SECRET: str = Field(
        "",
        description="Logto application client secret",
    )
    LOGTO_API_RESOURCE: str = Field(
        "",
        description="Logto API resource indicator / audience (e.g. https://api.fastapibookings.com)",
    )
    LOGTO_M2M_APP_ID: str = Field(
        "",
        description="Logto M2M App ID for Management API",
    )
    LOGTO_M2M_APP_SECRET: str = Field(
        "",
        description="Logto M2M App Secret for Management API",
    )
    LOGTO_JWKS_URI: Optional[str] = Field(
        None,
        description="Custom JWKS URI for Logto public keys (defaults to {LOGTO_ENDPOINT}/oidc/jwks)",
    )
    LOGTO_ISSUER: Optional[str] = Field(
        None,
        description="Expected Logto token issuer (defaults to {LOGTO_ENDPOINT}/oidc)",
    )
    LOGTO_CACHE_TTL_SECONDS: int = Field(
        3600,
        description="In-memory cache TTL for JWKS public keys in seconds",
    )
    LOGTO_PUBLIC_KEYS_JSON: Optional[str] = Field(
        None,
        description="Optional pre-configured JWKS or public keys JSON for offline/test environments",
    )

    # Flexprice Billing Settings (WP2)
    FLEXPRICE_API_BASE_URL: str = Field(
        "http://localhost:8085/v1",
        validation_alias=AliasChoices("FLEXPRICE_API_BASE_URL", "FLEXPRICE_API_URL"),
        description="Flexprice API base URL (port 8085 dedicated to avoid collision with SigNoz on port 8080)",
    )
    FLEXPRICE_API_KEY: str = Field(
        "test-flexprice-api-key",
        description="Flexprice API key",
    )
    SMS_USAGE_DISPATCH_ENABLED: bool = Field(
        False, description="Allow the dedicated worker to submit confirmed SMS usage to Flexprice",
    )
    FLEXPRICE_WEBHOOK_SECRET: str = Field(
        "test-flexprice-webhook-secret",
        description="Flexprice Webhook secret for HMAC signature verification",
    )
    FLEXPRICE_PORTAL_RETURN_URL: str = Field(
        "https://app.bookings.local/admin/billing",
        description="Return URL for hosted billing portal redirect",
    )
    FLEXPRICE_SANDBOX_PORTAL_URL: Optional[str] = Field(
        None,
        description="Optional fallback or sandbox portal URL for local development/test environments",
    )


    # Frontend
    PUBLIC_BASE_URL: Optional[str] = Field(
        None,
        description="Canonical public base URL for customer-facing booking and arrival links",
    )
    FRONTEND_ORIGINS: str = Field(
        "",
        description="Comma separated list of allowed origins for CORS",
    )
    WIDGET_SCRIPT_URL: str = Field(
        "/static/booking-widget.js",
        description="URL used in generated booking-form embed metadata",
    )

    # ClickSend SMS/MMS Settings
    CLICKSEND_API_USERNAME: str = Field("", description="ClickSend API username")
    CLICKSEND_API_KEY: str = Field("", description="ClickSend API key")

    # Stripe Settings
    STRIPE_PUBLISHABLE_KEY: str = Field("", description="Stripe Publishable Key")
    STRIPE_SECRET_KEY: str = Field("", description="Stripe Secret Key")
    STRIPE_WEBHOOK_SECRET: str = Field("", description="Stripe Webhook Secret")

    # Firebase Settings
    FIREBASE_CREDENTIALS_JSON: str = Field("", description="Firebase Service Account JSON string or filepath")

    # Mapbox Settings
    MAPBOX_ACCESS_TOKEN: str = Field("", description="Mapbox Access Token")

    # OpenAI Settings
    OPENAI_API_KEY: str = Field("", description="OpenAI API Key")
    OPENAI_EMBEDDING_MODEL: str = Field(
        "text-embedding-3-small",
        description="Configured model name for 1536-dimensional semantic embeddings.",
    )
    BUSINESS_ASSISTANT_TEXT_MODEL: str = Field(
        "",
        description="Configured model name for the bounded internal text conversation.",
    )
    BUSINESS_ASSISTANT_MAX_HISTORY_MESSAGES: int = Field(
        20,
        ge=2,
        le=100,
        description="Maximum persisted conversation messages supplied to one text turn.",
    )
    BUSINESS_ASSISTANT_MAX_OUTPUT_TOKENS: int = Field(
        600,
        ge=64,
        le=2_000,
        description="Maximum output tokens for one internal text turn.",
    )
    BUSINESS_ASSISTANT_TURN_TIMEOUT_SECONDS: float = Field(
        30.0,
        ge=1.0,
        le=120.0,
        description="Maximum provider request duration for one internal text turn.",
    )
    BUSINESS_ASSISTANT_MAX_TOOL_ROUNDS: int = Field(
        20,
        ge=0,
        le=50,
        description="Maximum server-authorised read-tool rounds in one internal text turn.",
    )
    BUSINESS_ASSISTANT_REALTIME_MODEL: str = Field(
        "",
        description="Configured model name for the server-negotiated realtime voice session.",
    )
    BUSINESS_ASSISTANT_REALTIME_SDP_MAX_BYTES: int = Field(
        100_000,
        ge=1_024,
        le=500_000,
        description="Maximum accepted SDP offer or answer size for the internal realtime voice session.",
    )
    UI_AGENT_LIVE_MODEL: str = Field(
        "gpt-live-1.1",
        description="Configured model name for the UI Agent GPT-Live WebRTC voice session.",
    )

    BUSINESS_ASSISTANT_ROLLOUT_STAGE: str = Field(
        "enabled",
        description="Rollout stage for native Business Assistant: disabled, internal_synthetic, owner_staging, enabled",
    )
    BUSINESS_ASSISTANT_SYNTHETIC_TENANT_IDS: List[int] = Field(
        default_factory=list,
        description="Allowlisted tenant IDs for synthetic test stage",
    )
    BUSINESS_ASSISTANT_ALLOWLISTED_TENANT_IDS: List[int] = Field(
        default_factory=list,
        description="Allowlisted tenant IDs for staging / preview access",
    )

    # Cal.com Settings
    CALCOM_API_KEY: str = Field("", description="Cal.com API key")
    CALCOM_BASE_URL: str = Field("https://api.cal.com/v1", description="Cal.com API base URL")

    # OSRM Settings
    OSRM_BASE_URL: str = Field("https://router.project-osrm.org", description="OSRM routing base URL")

    # Outbox settings
    OUTBOX_POLL_INTERVAL: float = Field(5.0, description="Outbox worker polling interval in seconds")
    OUTBOX_MAX_RETRIES: int = Field(5, ge=1, le=100, description="Maximum attempts snapshotted on new outbox events")
    OUTBOX_LEASE_SECONDS: int = Field(120, ge=30, description="Generic outbox claim lease duration")
    OUTBOX_SHUTDOWN_GRACE_SECONDS: float = Field(30.0, ge=0.1, description="Worker in-flight shutdown grace period")
    OUTBOX_BATCH_SIZE: int = Field(20, ge=1, le=100, description="Maximum events handled per poll")
    OUTBOX_RETRY_BASE_SECONDS: float = Field(5.0, ge=0.1, description="Initial outbox retry delay")
    OUTBOX_RETRY_MAX_SECONDS: float = Field(300.0, ge=1.0, description="Maximum outbox retry delay")
    OUTBOX_RETRY_JITTER_RATIO: float = Field(0.2, ge=0.0, le=1.0, description="Bounded outbox retry jitter")

    # Realtime Voice Assistant Settings
    VOICE_ASSISTANT_TRANSPORT: str = Field(
        "xai_grok_voice",
        description="Default voice assistant transport: 'xai_grok_voice' or 'direct_gpt_live'",
    )

    # xAI Grok Voice Realtime Settings
    XAI_API_KEY: str = Field("", description="xAI API key for Grok voice and realtime")
    XAI_REALTIME_AGENT_ID: str = Field(
        "agent_YosGQC2yvTXwpdi7",
        description="xAI Realtime agent ID for WebSocket voice assistant",
    )
    XAI_REALTIME_URL: str = Field(
        "wss://api.x.ai/v1/realtime",
        description="xAI Realtime WebSocket base URL",
    )

    # OpenTelemetry / observability
    OTEL_EXPORTER_OTLP_ENDPOINT: str = Field(
        "http://localhost:4318", description="OTLP exporter base endpoint URL"
    )
    OTEL_SDK_DISABLED: bool = Field(
        False, description="Set to True to disable OTel SDK"
    )
    OTEL_ALLOW_PII: bool = Field(
        False, description="Allow PII in telemetry exports. Defaults strictly to False."
    )

    # Codex Control Centre Bridge Settings
    CODEX_CONTROL_CENTRE_URL: str = Field(
        "http://127.0.0.1:4500",
        description="Codex Control Centre API base URL",
    )
    CODEX_CONTROL_CENTRE_TOKEN: str = Field(
        "local_secret",
        description="Codex Control Centre API secret token",
    )

    # Knowledge Bounded Retrieval & Cache Settings (Specs 48, 49)
    KNOWLEDGE_FACTS_LIMIT: int = Field(5, description="Maximum factual knowledge items in bounded context (Spec 48)")
    KNOWLEDGE_BEHAVIOUR_LIMIT: int = Field(3, description="Maximum behavioural guidance items in bounded context (Spec 48)")
    KNOWLEDGE_EXAMPLES_LIMIT: int = Field(2, description="Maximum style examples in bounded context (Spec 48)")
    KNOWLEDGE_CACHE_TTL_SECONDS: int = Field(300, description="Redis knowledge retrieval cache TTL seconds (Spec 49)")

    # Curator Worker Settings
    CURATOR_WORKER_ENABLED: bool = Field(True, description="Enable background curator worker")
    CURATOR_WORKER_INTERVAL_SECONDS: float = Field(5.0, description="Curator worker polling interval in seconds")
    WEB_ARRIVAL_ALERT_LOOP_ENABLED: bool = Field(
        False,
        description="Enable the background arrival alert chime loop inside web processes. Keep False in multi-worker production where sms-worker owns arrival alerts.",
    )

    # Sandbox Lifecycle Simulation Runner Settings
    SIMULATION_RUNNER_ENABLED: bool = Field(
        True,
        description="Enable background sandbox lifecycle simulation runner",
    )
    SIMULATION_RUNNER_POLL_SECONDS: float = Field(
        2.0,
        ge=0.5,
        le=30.0,
        description="Polling interval in seconds for the sandbox simulation runner",
    )
    SIMULATION_MAX_STEP_SIM_SECONDS: int = Field(
        300,
        ge=30,
        le=900,
        description="Maximum simulated seconds advanced per runner tick (default 5 simulated minutes)",
    )
    SIMULATION_WATCHER_TOKEN: str = Field(
        "",
        description="Shared secret token for the local closed-loop simulation repair watcher (sandbox-only, fail-closed if empty)",
    )

    # Autonomous Appointment Monitoring Workflow Worker Settings
    APPOINTMENT_WORKFLOW_WORKER_ENABLED: bool = Field(
        False,
        description="Opt-in flag to enable the background autonomous appointment monitoring workflow worker",
    )
    APPOINTMENT_WORKFLOW_INTERVAL_SECONDS: float = Field(
        60.0,
        ge=5.0,
        description="Appointment workflow monitor polling interval in seconds",
    )

    # Web Push (VAPID) & Anonymized Arrival WebRTC Settings
    VAPID_PUBLIC_KEY: str = Field("", description="Base64url-encoded VAPID public key for Web Push notifications")
    VAPID_PRIVATE_KEY: str = Field("", description="VAPID private key (PEM or raw base64url) for Web Push signing")
    VAPID_SUBJECT: str = Field("", description="VAPID subject URI (e.g. mailto:ops@example.com)")
    ARRIVAL_WEBRTC_ICE_SERVERS_JSON: str = Field(
        "",
        description="Optional JSON array of RTCIceServer configurations for anonymized arrival audio calls",
    )
    WEBRTC_STUN_URLS: str = Field(
        "",
        description="Comma-separated STUN server URLs for Arrival WebRTC audio calls",
    )
    WEBRTC_TURN_URLS: str = Field(
        "",
        description="Comma-separated TURN server URLs for Arrival WebRTC audio calls",
    )
    WEBRTC_TURN_USERNAME: str = Field(
        "",
        description="Optional TURN username for Arrival WebRTC relay",
    )
    WEBRTC_TURN_PASSWORD: str = Field(
        "",
        description="Optional TURN credential/password for Arrival WebRTC relay (never exposed in admin GET)",
    )
    WEBRTC_FORCE_RELAY: bool = Field(
        False,
        description="Force ICE relay-only transport for Arrival WebRTC calls",
    )

    # Android Companion APK OTA Metadata
    ANDROID_APP_VERSION_CODE: int = Field(
        1,
        ge=1,
        description="Latest Android companion APK versionCode for OTA updates",
    )
    ANDROID_APP_VERSION_NAME: str = Field(
        "1.0.0",
        description="Latest Android companion APK versionName for OTA updates",
    )
    ANDROID_APP_DOWNLOAD_URL: str = Field(
        "",
        description="HTTPS URL for downloading the latest Android companion APK",
    )
    ANDROID_APP_RELEASE_NOTES: str = Field(
        "",
        description="Optional release notes for the latest Android companion APK",
    )
    ANDROID_APP_SHA256: str = Field(
        "",
        description="Optional SHA-256 hex digest of the Android companion APK",
    )

    @model_validator(mode="after")
    def validate_production_security(self) -> "Settings":
        if self.BUSINESS_ASSISTANT_ROLLOUT_STAGE not in ("disabled", "internal_synthetic", "owner_staging", "enabled"):
            raise ValueError(
                f"Invalid BUSINESS_ASSISTANT_ROLLOUT_STAGE: '{self.BUSINESS_ASSISTANT_ROLLOUT_STAGE}'. "
                "Must be one of 'disabled', 'internal_synthetic', 'owner_staging', 'enabled'."
            )
        if self.OUTBOX_SHUTDOWN_GRACE_SECONDS >= self.OUTBOX_LEASE_SECONDS:
            raise ValueError("OUTBOX_SHUTDOWN_GRACE_SECONDS must be shorter than OUTBOX_LEASE_SECONDS")
        if self.APP_ENV in ("production", "prod"):
            if self.LOCAL_AUTH_BYPASS:
                raise ValueError("LOCAL_AUTH_BYPASS must not be enabled in production")
            if self.SECRET_KEY == "changeme":
                raise ValueError("SECRET_KEY must not be 'changeme' in production environment")
            if self.PUBLIC_API_KEY == "local-public-key-change-me":
                raise ValueError("PUBLIC_API_KEY must not be 'local-public-key-change-me' in production environment")
            if self.DATABASE_URL.startswith("sqlite"):
                raise ValueError("SQLite database is not allowed in production environment")
            if self.FLEXPRICE_WEBHOOK_SECRET in ("", "test-flexprice-webhook-secret"):
                raise ValueError("FLEXPRICE_WEBHOOK_SECRET must not be empty or 'test-flexprice-webhook-secret' in production environment")
            if self.FLEXPRICE_API_KEY in ("", "test-flexprice-api-key"):
                raise ValueError("FLEXPRICE_API_KEY must not be empty or 'test-flexprice-api-key' in production environment")
            if self.CODEX_CONTROL_CENTRE_TOKEN in ("", "local_secret"):
                raise ValueError("CODEX_CONTROL_CENTRE_TOKEN must not be empty or 'local_secret' in production environment")
            if self.FLEXPRICE_SANDBOX_PORTAL_URL and self.FLEXPRICE_SANDBOX_PORTAL_URL.strip():
                raise ValueError("FLEXPRICE_SANDBOX_PORTAL_URL must not be set in production environment")
        return self

    model_config = SettingsConfigDict(
        case_sensitive=True,
        env_file=".env",
        extra="ignore",
    )


settings = Settings()
