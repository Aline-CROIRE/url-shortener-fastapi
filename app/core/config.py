"""App settings, read from environment variables and the .env file."""

from functools import lru_cache
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from limits import parse as parse_rate_limit
from pydantic import Field, SecretStr, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict
from sqlalchemy.engine import make_url

# 32 random characters: far too many combinations to guess the key offline
MIN_SECRET_KEY_LENGTH = 32
# Redis address schemes (rediss = Redis over TLS)
REDIS_SCHEMES = ("redis://", "rediss://")
# Storages the rate limits can use
RATE_LIMIT_STORAGE_SCHEMES = ("memory://", *REDIS_SCHEMES)


def to_sync_url(database_url: str) -> str:
    """Return the same database address with the synchronous psycopg driver."""
    url = make_url(database_url).set(drivername="postgresql+psycopg")
    return url.render_as_string(hide_password=False)


def redis_target(url: str) -> tuple[str, int, str]:
    """Return (host, port, DB number) of a Redis URL; no number means DB "0"."""
    parts = urlsplit(url)
    return (parts.hostname or "", parts.port or 6379, parts.path.strip("/") or "0")


def normalize_host(host: str) -> str:
    """Return a host name in the one form used for comparing hosts.

    Lowercase, no trailing dot ("Short.Test." -> "short.test"), and international
    names in their ASCII "xn--" form, which is how HttpUrl stores them.
    """
    host = host.strip().lower().rstrip(".")
    try:
        return host.encode("idna").decode("ascii")
    except UnicodeError:
        return host


def normalize_origin(origin: str) -> str:
    """Return a CORS origin the way browsers send it: "scheme://host[:port]", lowercase.

    "*" (every site) is kept as it is.

    Raises:
        ValueError: If it is not an http(s) origin (no scheme, or a path/query in it).
    """
    origin = origin.strip().rstrip("/").lower()
    if origin == "*":
        return origin
    parts = urlsplit(origin)
    is_origin = (
        parts.scheme in ("http", "https")
        and bool(parts.hostname)
        and not (parts.path or parts.query or parts.fragment or parts.username)
    )
    if not is_origin:
        raise ValueError(
            f"CORS_ALLOWED_ORIGINS entries must look like https://app.example.com: {origin!r}"
        )
    return origin


class Settings(BaseSettings):
    """All app settings; each field can be set by an environment variable of the same name."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )
    app_name: str = "URL Shortener"
    app_version: str = "0.1.0"
    environment: Literal["development", "production", "testing"] = "development"
    debug: bool = False
    # ---------- OpenTelemetry tracing (standard OTEL_* names) ----------
    # Where traces go, over OTLP/HTTP, e.g. http://jaeger:4318. Empty = tracing OFF
    otel_exporter_otlp_endpoint: str = ""
    # Shown in the tracing UI as "<name>-api" and "<name>-worker"
    otel_service_name: str = "url-shortener"
    # Share of new traces kept: 1.0 = all (development), e.g. 0.1 = 10% under heavy load
    otel_traces_sampler_ratio: float = Field(default=1.0, ge=0.0, le=1.0)
    # Protects GET /metrics: Prometheus must send "Authorization: Bearer <token>".
    # Not set = open (fine when /metrics is only reachable on an internal network)
    metrics_token: SecretStr | None = None
    # "json": one JSON object per line (production, log collectors); "text": for reading by eye
    log_format: Literal["json", "text"] = "json"
    base_url: str = "http://localhost:8000"
    # Other host names this shortener answers on (BASE_URL's host is always included).
    # Short links may never point to them: the link would redirect to itself. A
    # comma-separated list in the environment: OWN_HOSTS=sho.rt,www.sho.rt
    # NoDecode: read the text as it is (not as JSON); split_own_hosts splits it.
    own_hosts: Annotated[list[str], NoDecode] = Field(default_factory=list)
    # CORS: the web pages (origins) whose JavaScript may call this API from a browser,
    # e.g. CORS_ALLOWED_ORIGINS=http://localhost:5173,https://app.example.com
    # Empty (default) = no CORS headers at all: browsers block every other site.
    cors_allowed_origins: Annotated[list[str], NoDecode] = Field(default_factory=list)
    # Let browsers send cookies with cross-site calls. Off: our tokens travel in the
    # Authorization header, which needs no credentials mode. Never together with "*".
    cors_allow_credentials: bool = False
    # PostgreSQL address: postgresql+asyncpg://<user>:<password>@<host>:<port>/<database>
    database_url: str = "postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/url_shortener"
    # Optional read-only replica for GET endpoints. Empty = reads use the primary
    database_replica_url: str = ""
    # A separate database used only by pytest, so tests never touch real data
    test_database_url: str = (
        "postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/url_shortener_test"
    )
    # True = print every SQL statement in the logs (handy for learning and debugging)
    db_echo: bool = False
    # Redis cache for redirects. Empty = no cache (the app works without Redis)
    redis_url: str = ""
    # How long a redirect stays cached at most (15 minutes)
    cache_ttl_seconds: int = Field(default=900, ge=1)
    # Celery's job queue (the "broker"). Another Redis DB number than the cache
    # (/1, cache /0): clearing the cache can never delete queued jobs.
    celery_broker_url: str = "redis://127.0.0.1:6379/1"
    # MaxMind GeoLite2-City file for click locations (used by the Celery worker).
    # Empty = no lookup: clicks are saved with an "Unknown" country and city.
    geoip_database_path: str = ""
    # ---------- URL Preview Service (Module 9) ----------
    # "off": no previews. "sync": POST /api/v1/urls/ asks the Preview Service before
    # answering (at most preview_timeout_seconds). "async": the URL is answered at once
    # with preview_status "pending"; an event in the outbox, RabbitMQ and the preview
    # worker fill the preview in the background (Module 9, Phase 9b)
    preview_mode: Literal["off", "sync", "async"] = "off"
    # How the Preview Service is found: "static" = PREVIEW_SERVICE_URL; "consul" = ask
    # Consul for healthy instances (PREVIEW_SERVICE_URL is then only the fallback)
    preview_discovery: Literal["static", "consul"] = "static"
    # Where the Preview Service listens, e.g. http://preview:8001
    preview_service_url: str = ""
    # Consul (service discovery, Module 9 Phase 7), e.g. http://consul:8500
    consul_url: str = ""
    # Consul ACL token (production); empty = none
    consul_token: SecretStr = SecretStr("")
    # The name the Preview Service registers under
    preview_consul_service: str = "preview"
    # Seconds a list of healthy instances is reused before Consul is asked again
    preview_discovery_cache_seconds: float = Field(default=10, gt=0, le=300)
    # The most a user waits for a preview while creating a URL; then the URL is
    # created anyway with preview_status = "failed"
    preview_timeout_seconds: float = Field(default=3.0, gt=0, le=30)
    # Retries for TEMPORARY failures only (502/503/504, refused or dropped connection),
    # always inside preview_timeout_seconds. Attempts = tries in total (1 = no retry)
    preview_retry_attempts: int = Field(default=3, ge=1, le=5)
    # Backoff: wait a random time between 0 and base x 2^n, never more than max
    preview_retry_base_seconds: float = Field(default=0.1, gt=0, le=5)
    preview_retry_max_seconds: float = Field(default=1.0, gt=0, le=10)
    # Circuit breakers (one for the Preview Service, one per website): after this
    # many failures in a row inside the window, previews are skipped at once for
    # open_seconds, then ONE trial call decides. State in Redis (REDIS_URL)
    preview_breaker_failures: int = Field(default=5, ge=1, le=100)
    preview_breaker_window_seconds: float = Field(default=60, gt=0, le=3600)
    preview_breaker_open_seconds: float = Field(default=30, gt=0, le=3600)
    # ---------- messaging (RabbitMQ, Module 9 Phase 9b) ----------
    # RabbitMQ for PREVIEW_MODE=async, e.g. amqp://user:password@rabbitmq:5672/
    # Used by the outbox relay and the preview worker (the app itself never connects)
    rabbitmq_url: SecretStr = SecretStr("")
    # The relay: seconds between looks at an empty outbox, and events per transaction
    outbox_poll_seconds: float = Field(default=1.0, gt=0, le=60)
    outbox_batch_size: int = Field(default=100, ge=1, le=1000)
    # The worker: nobody waits for it, so a preview may take the Preview Service's
    # whole 10 s (and a bit), not the user-facing preview_timeout_seconds
    preview_worker_timeout_seconds: float = Field(default=15.0, gt=0, le=60)
    # Messages handled at once per worker (RabbitMQ prefetch)
    preview_worker_prefetch: int = Field(default=10, ge=1, le=100)
    # A message whose Preview Service is down waits retry_seconds in the retry queue,
    # then comes back; after max_attempts it is marked failed and dead-lettered
    preview_job_max_attempts: int = Field(default=5, ge=1, le=20)
    preview_job_retry_seconds: float = Field(default=10.0, gt=0, le=3600)
    # ---------- click events + analytics read model (Kafka, Module 9 Phase 10) ----------
    # True: every saved click also writes a click.recorded event to the outbox (same
    # transaction); the Kafka relay publishes it and the analytics consumer builds the
    # read model behind GET /api/v1/analytics/{code}/daily
    analytics_events: bool = False
    # Kafka brokers, comma-separated, e.g. kafka:9092 (needed for analytics_events)
    kafka_bootstrap_servers: str = ""
    kafka_clicks_topic: str = "url.clicks"
    # ---------- production sizing (see app/core/capacity.py for the math) ----------
    # Gunicorn worker processes. Empty = 2 x CPU cores + 1. The standard name
    # (Uvicorn and most hosting platforms read WEB_CONCURRENCY too).
    web_concurrency: int | None = Field(default=None, ge=1)
    # Database connections kept open per web worker, plus extra ones for busy moments
    db_pool_size: int = Field(default=3, ge=1)
    db_max_overflow: int = Field(default=2, ge=0)
    # Seconds a request waits for a free pooled connection before it fails
    db_pool_timeout: float = Field(default=10, gt=0)
    # PostgreSQL's max_connections (SHOW max_connections); Gunicorn refuses to start
    # if the workers could need more
    db_max_connections: int = Field(default=100, ge=20)
    # AnyIO's thread pool per web worker: blocking calls run here (track_click_task.delay,
    # reading the metrics files). Threads mostly WAIT (network, disk), so 40 is cheap.
    # Password hashing has its own small pool (app/services/password_work.py).
    thread_pool_size: int = Field(default=40, ge=1)
    # Port of the Celery worker's own Prometheus metrics (served by its main process)
    worker_metrics_port: int = Field(default=9808, ge=1, le=65535)
    # Celery worker processes (the --concurrency of the celery-worker container)
    celery_concurrency: int = Field(default=2, ge=1)

    # ---------- JWT (Module 7) ----------
    # Signs and checks every token. REQUIRED, no default: a default would be written in
    # the code, so everyone could read it and forge tokens. Missing or shorter than 32
    # characters -> Settings() raises and the app refuses to start.
    # SecretStr: printed as '**********'; read it with .get_secret_value()
    jwt_secret_key: SecretStr
    # Token lifetimes (not secret, so they have defaults)
    access_token_minutes: int = Field(default=15, ge=1)
    refresh_token_days: int = Field(default=7, ge=1)
    # Login attempts allowed per client ("5/minute", "20/hour", ...)
    login_rate_limit: str = "5/minute"
    # New accounts allowed per client: each costs a slow hash and could be spam
    register_rate_limit: str = "10/hour"
    # Refreshes (and, apart, logouts) allowed per client. A real app refreshes about
    # once every ACCESS_TOKEN_MINUTES, so this only stops floods (OWASP API4)
    refresh_rate_limit: str = "30/minute"
    # Short URLs one USER may create: stops mass creation of spam or phishing links
    create_url_rate_limit: str = "30/minute"
    # FAILED logins allowed per account (email), from any address: stops a botnet
    login_account_rate_limit: str = "10/hour"
    # Where the rate-limit counters live. Empty = REDIS_URL when set (shared by every
    # worker, kept across restarts), else memory:// (per worker). "redis://..." or
    # "rediss://..." (TLS) or "memory://".
    rate_limit_storage_uri: str = ""

    @field_validator("jwt_secret_key")
    @classmethod
    def check_jwt_secret_key_length(cls, key: SecretStr) -> SecretStr:
        """Refuse a JWT secret shorter than 32 characters (in every environment).

        Raises:
            ValueError: If the key is too short to resist offline guessing.
        """
        if len(key.get_secret_value()) < MIN_SECRET_KEY_LENGTH:
            raise ValueError(
                f"JWT_SECRET_KEY must be at least {MIN_SECRET_KEY_LENGTH} characters. Create one "
                'with: python -c "import secrets; print(secrets.token_urlsafe(48))"'
            )
        return key

    @field_validator("own_hosts", mode="before")
    @classmethod
    def split_own_hosts(cls, value: Any) -> Any:
        """Accept "a.com, b.com" (the environment) as well as a list; normalise each host."""
        hosts = value.split(",") if isinstance(value, str) else value
        if not isinstance(hosts, list):
            return value  # pydantic reports the wrong type
        return [normalize_host(str(host)) for host in hosts if str(host).strip(" .")]

    @field_validator("cors_allowed_origins", mode="before")
    @classmethod
    def split_cors_origins(cls, value: Any) -> Any:
        """Accept "a, b" (the environment) as well as a list; check and normalise each origin."""
        origins = value.split(",") if isinstance(value, str) else value
        if not isinstance(origins, list):
            return value  # pydantic reports the wrong type
        return [normalize_origin(str(origin)) for origin in origins if str(origin).strip(" /")]

    @field_validator(
        "login_rate_limit",
        "register_rate_limit",
        "refresh_rate_limit",
        "create_url_rate_limit",
        "login_account_rate_limit",
    )
    @classmethod
    def check_rate_limit(cls, value: str, info: ValidationInfo) -> str:
        """Refuse a rate limit that cannot be read, or one that allows no login at all.

        A typo must stop the app at startup, not switch the protection off silently.

        Raises:
            ValueError: If the value is not like "5/minute" with at least 1 attempt.
        """
        try:
            limit = parse_rate_limit(value)
        except ValueError:
            limit = None
        if limit is None or limit.amount < 1:
            name = (info.field_name or "rate_limit").upper()
            raise ValueError(f'{name} must look like "5/minute" (at least 1), not {value!r}')
        return value

    @field_validator("rate_limit_storage_uri")
    @classmethod
    def check_rate_limit_storage(cls, value: str) -> str:
        """Refuse a storage the rate limits cannot use (a typo must stop the app).

        Raises:
            ValueError: If it is not empty, memory://, redis://... or rediss://...
        """
        if value and not value.startswith(RATE_LIMIT_STORAGE_SCHEMES):
            raise ValueError(
                "RATE_LIMIT_STORAGE_URI must be empty, memory://, redis://... or "
                f"rediss://..., not {value!r}"
            )
        return value

    @field_validator("metrics_token", mode="before")
    @classmethod
    def empty_token_means_none(cls, value: Any) -> Any:
        """Read "METRICS_TOKEN=" (empty) as "no token", not as an empty secret."""
        return None if value == "" else value

    @field_validator("celery_broker_url")
    @classmethod
    def check_broker_url(cls, value: str) -> str:
        """Refuse a broker that is not Redis (a typo must stop the app and the worker).

        Raises:
            ValueError: If it does not start with redis:// or rediss://.
        """
        if not value.startswith(REDIS_SCHEMES):
            raise ValueError(f"CELERY_BROKER_URL must start with redis:// or rediss://: {value!r}")
        return value

    @model_validator(mode="after")
    def check_cache_and_broker_use_different_dbs(self) -> "Settings":
        """Refuse a broker in the same Redis DB as the cache.

        Raises:
            ValueError: If both point to the same server and DB number.
        """
        if self.redis_url and redis_target(self.redis_url) == redis_target(self.celery_broker_url):
            raise ValueError(
                "REDIS_URL and CELERY_BROKER_URL must use a different Redis DB "
                "(e.g. .../0 for the cache, .../1 for the broker)"
            )
        return self

    @model_validator(mode="after")
    def check_cors_star_without_credentials(self) -> "Settings":
        """Refuse "every site" together with credentials.

        Raises:
            ValueError: If CORS_ALLOWED_ORIGINS has "*" and CORS_ALLOW_CREDENTIALS is on.
        """
        if self.cors_allow_credentials and "*" in self.cors_allowed_origins:
            raise ValueError(
                'CORS_ALLOWED_ORIGINS="*" cannot be used with credentials: any website '
                "could then call the API as the logged-in user. List the origins instead."
            )
        return self

    @model_validator(mode="after")
    def check_preview_service_url(self) -> "Settings":
        """Refuse a preview mode that has nowhere to send its requests.

        Raises:
            ValueError: If PREVIEW_MODE is not "off" and the chosen discovery has no
                address: CONSUL_URL for "consul", PREVIEW_SERVICE_URL for "static".
        """
        if self.preview_mode == "off":
            return self
        if self.preview_mode == "async" and not self.rabbitmq_url.get_secret_value():
            raise ValueError("PREVIEW_MODE=async needs RABBITMQ_URL (e.g. amqp://rabbitmq:5672/)")
        if self.preview_discovery == "consul" and not self.consul_url:
            raise ValueError("PREVIEW_DISCOVERY=consul needs CONSUL_URL (e.g. http://consul:8500)")
        if self.preview_discovery == "static" and not self.preview_service_url:
            raise ValueError(
                f"PREVIEW_MODE={self.preview_mode} needs PREVIEW_SERVICE_URL "
                "(e.g. http://preview:8001)"
            )
        return self

    @model_validator(mode="after")
    def check_kafka_for_analytics_events(self) -> "Settings":
        """Refuse click events with no Kafka to send them to (the outbox would only grow).

        Raises:
            ValueError: If ANALYTICS_EVENTS is true and KAFKA_BOOTSTRAP_SERVERS is empty.
        """
        if self.analytics_events and not self.kafka_bootstrap_servers:
            raise ValueError(
                "ANALYTICS_EVENTS=true needs KAFKA_BOOTSTRAP_SERVERS (e.g. kafka:9092)"
            )
        return self

    @model_validator(mode="after")
    def check_preview_retry_waits(self) -> "Settings":
        """Refuse a first wait longer than the longest wait allowed.

        Raises:
            ValueError: If PREVIEW_RETRY_BASE_SECONDS > PREVIEW_RETRY_MAX_SECONDS.
        """
        if self.preview_retry_base_seconds > self.preview_retry_max_seconds:
            raise ValueError(
                "PREVIEW_RETRY_BASE_SECONDS must not be larger than PREVIEW_RETRY_MAX_SECONDS"
            )
        return self

    @model_validator(mode="after")
    def check_production_shares_rate_limits(self) -> "Settings":
        """Refuse per-worker rate-limit counters in production.

        In memory, every Gunicorn worker counts alone: with 2 workers "5 logins per
        minute" is really 10. Production must count in Redis, shared by all workers.

        Raises:
            ValueError: If ENVIRONMENT=production and the counters would be in memory.
        """
        if self.environment == "production" and self.rate_limit_storage == "memory://":
            raise ValueError(
                "In production the rate limits must be shared by every worker: set "
                "REDIS_URL (or RATE_LIMIT_STORAGE_URI=redis://...), not memory://"
            )
        return self

    @property
    def sync_database_url(self) -> str:
        """Return DATABASE_URL with the synchronous psycopg driver (for the Celery worker)."""
        return to_sync_url(self.database_url)

    @property
    def rate_limit_storage(self) -> str:
        """Return where the rate-limit counters live (see rate_limit_storage_uri)."""
        return self.rate_limit_storage_uri or self.redis_url or "memory://"

    @property
    def own_host_names(self) -> frozenset[str]:
        """Every host name of this shortener: BASE_URL's host plus OWN_HOSTS."""
        base_host = urlsplit(self.base_url).hostname
        names = {normalize_host(base_host)} if base_host else set()
        return frozenset(names | set(self.own_hosts))


@lru_cache
def get_settings() -> Settings:
    """Return the settings, created once and then reused."""
    return Settings()
