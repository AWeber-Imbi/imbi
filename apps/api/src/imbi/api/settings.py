"""API-specific settings extending imbi-common shared settings.

Import this module instead of imbi.common.settings in imbi-api code
to get access to the full Auth settings (with password policy, OAuth,
sessions, etc.) as well as Email and Storage settings.

Re-exports all shared settings for convenience.
"""

import os
import typing
import urllib.parse

import limits
import pydantic
import pydantic_settings

from imbi.common import llm, settings


def _parse_k8s_port(value: typing.Any) -> typing.Any:
    """Extract port from K8s service-discovery URLs.

    Kubernetes injects ``<SERVICE>_PORT=tcp://<ip>:<port>`` for every
    service, which collides with pydantic ``port: int`` fields when the
    env prefix matches. Detect that format and pull out the port number.
    """
    if isinstance(value, str):
        parsed = urllib.parse.urlparse(value)
        if parsed.scheme in ('tcp', 'udp') and parsed.port is not None:
            return parsed.port
    return value


# Re-export shared settings
Clickhouse = settings.Clickhouse
Postgres = settings.Postgres
base_settings_config = settings.base_settings_config


class ServerConfig(settings.ConfigFileSettings):
    """API server bind configuration."""

    # ``populate_by_name`` lets ``config.toml`` use the ``url`` and
    # ``ui_url`` field names in place of their aliases.
    model_config = settings.base_settings_config(env_prefix='IMBI_API_') | {
        'populate_by_name': True
    }
    config_section = 'server'
    environment: str = 'development'
    host: str = 'localhost'
    port: typing.Annotated[int, pydantic.BeforeValidator(_parse_k8s_port)] = (
        8000
    )
    cors_allowed_origins: list[str] = []  # noqa: RUF012
    # Comma-separated list (or '*') of trusted proxy IPs whose
    # X-Forwarded-* headers are honored. Must be set when deploying
    # behind a reverse proxy so rate limiting keys on the real client
    # IP rather than the proxy address. Empty disables the middleware.
    forwarded_allow_ips: str = ''
    # Largest request body, in bytes, before imbi-api answers 413.
    # Uploads have their own limit, from ``Storage.max_file_size``.
    max_request_body_bytes: int = 10 * 1024 * 1024
    # Public URL where the API is reachable from a browser, including
    # the path prefix it's mounted under (e.g.
    # ``https://imbi.example.com/api``). The path component drives
    # FastAPI route mounting and hypermedia link emission; the full
    # URL is used to build OAuth redirect URIs and any other absolute
    # URL handed to a third party. Falls back to
    # ``http://{host}:{port}`` (no prefix) when unset so dev-loopback
    # runs work out of the box. The /docs and /openapi.json endpoints
    # are always served at the root regardless of the prefix.
    url: str = pydantic.Field(default='', validation_alias='IMBI_API_URL')
    # Public URL of the Imbi UI (no path -- routes are appended by
    # callers).  Used to build deep links the API hands to third
    # parties: lifecycle plugins receive ``project_ui_url`` so they can
    # populate the equivalent of a GitHub repo ``homepage``.  Falls
    # back to the empty string, in which case ``project_ui_url`` is
    # ``None`` and plugins skip the homepage write.
    ui_url: str = pydantic.Field(default='', validation_alias='IMBI_UI_URL')

    @pydantic.field_validator('url', 'ui_url')
    @classmethod
    def _normalize_url(cls, value: str) -> str:
        return value.rstrip('/')

    @property
    def api_prefix(self) -> str:
        """Path prefix derived from the public URL's path component."""
        if not self.url:
            return ''
        return urllib.parse.urlparse(self.url).path.rstrip('/')

    @property
    def public_base_url(self) -> str:
        """Public base URL including the API prefix.

        Returns ``self.url`` directly when configured (already includes
        the prefix), otherwise the local host:port for dev-loopback.
        """
        return self.url or f'http://{self.host}:{self.port}'


class Auth(settings.Auth):  # type: ignore[misc]
    """Extended authentication settings for the API service.

    Inherits JWT and encryption configuration from imbi-common's Auth
    and adds password policy, session management, API key, MFA, rate
    limiting, and OAuth provider settings.
    """

    # Password Policy
    password_min_length: int = 12
    password_require_uppercase: bool = True
    password_require_lowercase: bool = True
    password_require_digit: bool = True
    password_require_special: bool = True

    # API Key Configuration. ``last_used_throttle_seconds`` is inherited from
    # imbi-common's Auth, since the API-key path that reads it is shared now;
    # this service's ``last_activity`` stamps use the same value.
    api_key_max_lifetime_days: int = 365

    # MFA Configuration (Phase 5)
    mfa_issuer_name: str = 'Imbi'
    mfa_totp_period: int = 30  # seconds
    mfa_totp_digits: int = 6

    # Rate Limiting Configuration (Phase 5)
    rate_limit_login: str = '5/minute'
    rate_limit_token_refresh: str = '10/minute'
    rate_limit_oauth_init: str = '3/minute'

    @pydantic.field_validator(
        'rate_limit_login', 'rate_limit_token_refresh', 'rate_limit_oauth_init'
    )
    @classmethod
    def _validate_rate_limit(cls, value: str) -> str:
        # slowapi logs a bad limit string and then applies no limit, so
        # refuse to start instead of serving an unthrottled auth endpoint.
        limits.parse_many(value)
        return value

    # OAuth Behavior
    # Auto-link an incoming OAuth identity to an existing user when the
    # email matches. Safe for verified-email IdPs (Google, GitHub, most
    # OIDC). Disable for deployments that require an admin to manually
    # link OAuth identities to local accounts.
    oauth_auto_link_by_email: bool = True
    oauth_auto_create_users: bool = True

    # OAuth2 Authorization Server (MCP login)
    # Allow OAuth clients to self-register via RFC 7591 dynamic client
    # registration at /auth/register. Disable to require clients to be
    # provisioned out of band.
    dcr_enabled: bool = True


class Email(settings.ConfigFileSettings):
    """Email sending configuration."""

    model_config = settings.base_settings_config(env_prefix='IMBI_EMAIL_')
    config_section = 'email'

    # Feature flags
    enabled: bool = True
    dry_run: bool = False

    # SMTP Configuration
    smtp_host: str = 'localhost'
    smtp_port: int = 587
    smtp_use_tls: bool = True
    smtp_use_ssl: bool = False
    smtp_username: str | None = None
    smtp_password: str | None = None
    smtp_timeout: int = 30

    # Sender Configuration
    from_email: pydantic.EmailStr = 'noreply@imbi.example.com'
    from_name: str = 'Imbi'
    reply_to: pydantic.EmailStr | None = None

    # Retry Configuration
    max_retries: int = 3
    initial_retry_delay: float = 1.0
    max_retry_delay: float = 60.0
    retry_backoff_factor: float = 2.0

    @pydantic.model_validator(mode='after')
    def configure_mailpit_defaults(self) -> Email:
        """Auto-configure for Mailpit in development."""
        if os.getenv('ENVIRONMENT', 'development').lower() != 'development':
            return self
        if self.smtp_host == 'localhost' and self.smtp_port == 587:
            mailpit_port = os.getenv('MAILPIT_SMTP_PORT')
            if mailpit_port:
                self.smtp_port = int(mailpit_port)
                if not os.getenv('IMBI_EMAIL_SMTP_USE_TLS'):
                    self.smtp_use_tls = False
        return self


class Slack(settings.ConfigFileSettings):
    """Slack configuration for the ``slack`` workflow step.

    The ``SLACK_`` prefix matches imbi-slackbot, so one
    ``SLACK_BOT_TOKEN`` serves both.
    """

    model_config = settings.base_settings_config(env_prefix='SLACK_')
    config_section = 'slack'

    #: The bot token (``xoxb-...``). Empty: the step is not configured.
    bot_token: pydantic.SecretStr = pydantic.SecretStr('')


class Storage(settings.ConfigFileSettings):
    """S3-compatible object storage configuration."""

    model_config = settings.base_settings_config(env_prefix='S3_')
    config_section = 'storage'

    endpoint_url: str | None = None  # None = real AWS S3
    access_key: str | None = None
    secret_key: str | None = None
    bucket: str = 'imbi-uploads'
    region: str = 'us-east-1'
    create_bucket_on_init: bool = True

    # Upload constraints
    max_file_size: int = 50 * 1024 * 1024  # 50 MB
    allowed_content_types: list[str] = [  # noqa: RUF012
        'image/jpeg',
        'image/png',
        'image/gif',
        'image/webp',
        'image/svg+xml',
        'application/pdf',
    ]

    # Thumbnail settings
    thumbnail_max_size: int = 256
    thumbnail_quality: int = 85


class IggyConnectors(pydantic_settings.BaseSettings):
    """Bearer keys the Iggy connectors runtime authenticates with.

    ``IMBI_IGGY_CONNECTORS_API_KEYS`` accepts a comma-separated list so a
    rotation can overlap: both the outgoing and the incoming key are
    accepted while the connectors deployment is rolled. Empty is not a
    permissive default -- the endpoint answers 503, because its response
    carries the ClickHouse credentials.
    """

    model_config = settings.base_settings_config(
        env_prefix='IMBI_IGGY_CONNECTORS_'
    )

    api_keys: typing.Annotated[list[str], pydantic_settings.NoDecode] = []

    @pydantic.field_validator('api_keys', mode='before')
    @classmethod
    def _split_keys(cls, value: object) -> object:
        if isinstance(value, str):
            return [key.strip() for key in value.split(',') if key.strip()]
        return value


class InternalServices(pydantic_settings.BaseSettings):
    """Internal base URLs of sibling services, for health probing.

    Set per-deployment (cluster service URLs in compose/k8s). Empty
    values mark a service as not deployed -- the dashboard status check
    skips probing it.
    """

    model_config = settings.base_settings_config(env_prefix='IMBI_INTERNAL_')

    assistant_url: str = ''
    gateway_url: str = ''
    mcp_url: str = ''
    scheduler_url: str = ''
    slackbot_url: str = ''
    workflows_url: str = ''

    @pydantic.field_validator(
        'assistant_url',
        'gateway_url',
        'mcp_url',
        'scheduler_url',
        'slackbot_url',
        'workflows_url',
    )
    @classmethod
    def _strip_slash(cls, value: str) -> str:
        return value.rstrip('/')


class AIProviders(pydantic_settings.BaseSettings):
    """The AI Provider of each Imbi service (WIF plan 4.6).

    An Anthropic AI Provider that uses workload identity, as
    ``<org-slug>/<provider-slug>``: providers belong to an organization.
    ``api`` is the client of imbi-api itself. ``assistant`` and
    ``slackbot`` are the providers of the environment level of the model
    calls of those services (``POST /ai/v1/messages``, #1046). Empty:
    imbi-api uses ``ANTHROPIC_API_KEY``.

    ``assistant_model`` and ``slackbot_model`` are the configured models
    of the two services (``IMBI_ASSISTANT_MODEL``,
    ``IMBI_SLACKBOT_MODEL``). At the environment level, imbi-api calls
    only that model for each service. The defaults are the defaults of
    the services.
    """

    model_config = settings.base_settings_config(
        env_prefix='IMBI_AI_PROVIDER_'
    )

    api: str = ''
    assistant: str = ''
    slackbot: str = ''
    assistant_model: str = pydantic.Field(
        default='claude-sonnet-4-6', validation_alias='IMBI_ASSISTANT_MODEL'
    )
    slackbot_model: str = pydantic.Field(
        default='claude-sonnet-4-6', validation_alias='IMBI_SLACKBOT_MODEL'
    )

    def for_service(self, slug: str) -> str:
        """The provider of the service account ``slug``, or ``''``."""
        return {
            'imbi-assistant': self.assistant,
            'imbi-slackbot': self.slackbot,
        }.get(slug, '')

    def model_for_service(self, slug: str) -> str:
        """The configured model of the service account ``slug``, or
        ``''``."""
        return {
            'imbi-assistant': self.assistant_model,
            'imbi-slackbot': self.slackbot_model,
        }.get(slug, '')


class HarnessEgressProxy(pydantic_settings.BaseSettings):
    """The key of the egress proxy token (egress proxy plan 5.1).

    ``IMBI_HARNESS_EGRESS_PROXY_SECRET`` is the HS256 key that a claim
    signs the proxy token with. It is not the API JWT secret. Empty: no
    claim gets a proxy token.
    """

    model_config = settings.base_settings_config(
        env_prefix='IMBI_HARNESS_EGRESS_PROXY_'
    )

    secret: pydantic.SecretStr = pydantic.SecretStr('')


class WorkflowHttp(pydantic_settings.BaseSettings):
    """The requests of workflow HTTP request steps.

    ``IMBI_WORKFLOW_HTTP_ALLOW_PRIVATE_ADDRESSES=true`` lets a request
    go to an address that is not public, such as an internal API.
    """

    model_config = settings.base_settings_config(
        env_prefix='IMBI_WORKFLOW_HTTP_'
    )

    allow_private_addresses: bool = False


class DriftClassifier(pydantic_settings.BaseSettings):
    """The drift classifier (ADR 0033).

    ``IMBI_DRIFT_CLASSIFIER_MODEL`` is the slug or id of a TypeSafe
    decision model in the AI model catalog. Empty: the classifier is
    off and its operations find no work.
    ``IMBI_DRIFT_CLASSIFIER_MIN_PROBABILITY`` is the lowest probability
    of an ``ecosystem`` answer that clears a commit.
    """

    model_config = settings.base_settings_config(
        env_prefix='IMBI_DRIFT_CLASSIFIER_'
    )

    model: str = pydantic.Field(
        default='',
        description=(
            'Slug or id of the TypeSafe decision model the drift '
            'classifier asks. Unset: the classifier is off. See '
            '[Drift](../user-guide/drift.md).'
        ),
    )
    min_probability: float = pydantic.Field(
        default=0.9,
        ge=0.0,
        le=1.0,
        description=(
            'Lowest probability of an `ecosystem` answer that clears a '
            'commit of drift'
        ),
    )


class Purge(pydantic_settings.BaseSettings):
    """The purge of the data of deleted organizations, projects, and
    documents."""

    model_config = settings.base_settings_config(env_prefix='IMBI_PURGE_')

    grace_days: int = pydantic.Field(
        default=30,
        ge=0,
        description=(
            'Days that the analytics data of a deleted organization stays '
            'before the `org-purge` maintenance operation deletes it. The '
            '`orphan-purge` operation uses the same days for deleted '
            'projects and documents, from the first run that finds them. '
            'See [Maintenance](../admin/maintenance.md).'
        ),
    )


# Module-level singletons for extended settings
_auth_settings: Auth | None = None
_server_config: ServerConfig | None = None
_storage_settings: Storage | None = None
_internal_services: InternalServices | None = None
_iggy_connectors: IggyConnectors | None = None
_ai_providers: AIProviders | None = None
_anthropic_settings: llm.AnthropicSettings | None = None
_harness_egress_proxy: HarnessEgressProxy | None = None
_slack_settings: Slack | None = None
_drift_classifier: DriftClassifier | None = None
_purge: Purge | None = None
_workflow_http: WorkflowHttp | None = None


def get_auth_settings() -> Auth:
    """Get the singleton extended Auth settings instance.

    Returns the API-specific Auth settings which include password
    policy, OAuth, sessions, etc. in addition to JWT configuration.

    Returns:
        The singleton Auth settings instance.

    """
    global _auth_settings
    if _auth_settings is None:
        _auth_settings = Auth()
    return _auth_settings


def get_server_config() -> ServerConfig:
    """Get the singleton ServerConfig instance.

    Every consumer (route mounting, CORS, forwarded IPs, OAuth URLs,
    cookie paths) reads this one instance, so they agree.
    """
    global _server_config
    if _server_config is None:
        _server_config = ServerConfig()
    return _server_config


def get_storage_settings() -> Storage:
    """Get the singleton Storage settings instance."""
    global _storage_settings
    if _storage_settings is None:
        _storage_settings = Storage()
    return _storage_settings


def get_slack_settings() -> Slack:
    """Get the singleton Slack settings instance."""
    global _slack_settings
    if _slack_settings is None:
        _slack_settings = Slack()
    return _slack_settings


def get_internal_services() -> InternalServices:
    """Get the singleton InternalServices settings instance."""
    global _internal_services
    if _internal_services is None:
        _internal_services = InternalServices()
    return _internal_services


def get_iggy_connectors_settings() -> IggyConnectors:
    """Get the singleton IggyConnectors settings instance."""
    global _iggy_connectors
    if _iggy_connectors is None:
        _iggy_connectors = IggyConnectors()
    return _iggy_connectors


def get_ai_providers() -> AIProviders:
    """Get the singleton AIProviders settings instance."""
    global _ai_providers
    if _ai_providers is None:
        _ai_providers = AIProviders()
    return _ai_providers


def get_anthropic_settings() -> llm.AnthropicSettings:
    """Get the singleton AnthropicSettings instance."""
    global _anthropic_settings
    if _anthropic_settings is None:
        _anthropic_settings = llm.AnthropicSettings()
    return _anthropic_settings


def get_drift_classifier_settings() -> DriftClassifier:
    """Get the singleton DriftClassifier settings instance."""
    global _drift_classifier
    if _drift_classifier is None:
        _drift_classifier = DriftClassifier()
    return _drift_classifier


def get_purge_settings() -> Purge:
    """Get the singleton Purge settings instance."""
    global _purge
    if _purge is None:
        _purge = Purge()
    return _purge


def get_harness_egress_proxy() -> HarnessEgressProxy:
    """Get the singleton HarnessEgressProxy settings instance."""
    global _harness_egress_proxy
    if _harness_egress_proxy is None:
        _harness_egress_proxy = HarnessEgressProxy()
    return _harness_egress_proxy


def get_workflow_http() -> WorkflowHttp:
    """Get the singleton WorkflowHttp settings instance."""
    global _workflow_http
    if _workflow_http is None:
        _workflow_http = WorkflowHttp()
    return _workflow_http


def clear_caches() -> None:
    """Reset the module-level singletons.

    Test-only escape hatch — production code should call the getters,
    which lazily initialize once per process.
    """
    global _auth_settings, _server_config, _storage_settings
    global _internal_services, _iggy_connectors, _ai_providers
    global _harness_egress_proxy, _slack_settings, _anthropic_settings
    global _drift_classifier, _purge, _workflow_http
    _auth_settings = None
    _server_config = None
    _storage_settings = None
    _internal_services = None
    _iggy_connectors = None
    _ai_providers = None
    _harness_egress_proxy = None
    _slack_settings = None
    _anthropic_settings = None
    _drift_classifier = None
    _purge = None
    _workflow_http = None


def scheduler_schema() -> str:
    """Return the schema of the imbi-scheduler tables.

    ``IMBI_SCHEDULER_SCHEMA`` names it, as in imbi-scheduler. Read on
    each call, so that a test can change it.
    """
    return os.environ.get('IMBI_SCHEDULER_SCHEMA', 'scheduler')


def oauth_callback_url(provider_slug: str, base_url: str | None = None) -> str:
    """Build the public OAuth callback URL for a provider slug.

    Appends the canonical ``/auth/oauth/{slug}/callback`` route to
    *base_url* when given (the request's trusted public base, for
    multi-host deployments), otherwise to ``IMBI_API_URL`` (or the local
    host:port fallback).
    """
    base = (
        base_url
        if base_url is not None
        else get_server_config().public_base_url
    )
    return f'{base.rstrip("/")}/auth/oauth/{provider_slug}/callback'


class APIConfiguration(settings.Configuration):  # type: ignore[misc]
    """Extended configuration for the API service.

    Adds ServerConfig, Email, Storage, and Slack settings to the shared
    Configuration.
    """

    server: ServerConfig = pydantic.Field(default_factory=ServerConfig)
    auth: Auth = pydantic.Field(default_factory=Auth)  # pyright: ignore[reportIncompatibleVariableOverride]
    email: Email = pydantic.Field(default_factory=Email)
    storage: Storage = pydantic.Field(default_factory=Storage)
    slack: Slack = pydantic.Field(default_factory=Slack)


# Alias so `from imbi.api import settings; settings.Configuration`
# returns the API-extended type with email/storage sections.
Configuration = APIConfiguration


def load_config() -> APIConfiguration:
    """Load configuration from config.toml files with environment overrides.

    Includes the API-specific sections (``[server]``, ``[email]``,
    ``[storage]``, ``[slack]``). An environment variable overrides the
    same key in a config file.

    """
    return APIConfiguration()
