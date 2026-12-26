from __future__ import annotations

from functools import lru_cache
from typing import List

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Application
    app_name: str = "Tomato Live"
    app_version: str = "1.0.0"
    app_env: str = "development"
    log_level: str = "INFO"
    cors_origins: str = "*"

    # Database & Redis
    database_url: str = "postgresql://tomato:tomato@localhost:5432/tomato_live"
    redis_url: str = "redis://localhost:6379/0"
    celery_broker_url: str = "redis://localhost:6379/1"
    celery_result_backend: str = "redis://localhost:6379/2"

    db_pool_size: int = 20
    db_max_overflow: int = 20
    db_pool_recycle_seconds: int = 1800

    # Authentication & Security
    jwt_secret: str = "change-me-in-production-at-least-32-bytes-secret"
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 1440
    bcrypt_rounds: int = 10

    # Evaluation Hook
    enable_eval_endpoints: bool = False

    # Payment Webhook
    payment_webhook_secret: str = ""
    webhook_timestamp_tolerance_seconds: int = 300

    # Location & Dispatch
    rider_offline_seconds: int = 60
    offer_expiry_seconds: int = 30
    dispatch_radius_km: float = 5.0
    surge_max_radius_km: float = 15.0
    enable_surge_dispatch: bool = True
    enable_route_batching: bool = False
    batch_max_pickup_distance_km: float = 2.0
    batch_max_detour_km: float = 3.0
    dispatch_max_retries: int = 20
    dispatch_base_backoff_seconds: float = 2.0
    dispatch_max_backoff_seconds: float = 30.0
    dispatch_geo_limit: int = 25
    default_delivery_fee_paise: int = 0

    # ETA & Delay Classification
    average_rider_speed_kmh: float = 20.0
    pickup_buffer_minutes: float = 4.0
    road_distance_multiplier: float = 1.25
    prep_delay_threshold_minutes: float = 15.0
    wait_rider_delay_threshold_minutes: float = 5.0
    pickup_delay_threshold_minutes: float = 10.0
    delivery_delay_buffer_minutes: float = 5.0

    # SSE Tracking
    sse_heartbeat_seconds: float = 15.0
    sse_queue_maxsize: int = 100

    # AI Support / LLM
    llm_provider: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    llm_base_url: str = ""
    llm_timeout_seconds: float = 15.0

    # Celery Beat intervals (fast defaults for Docker; tunable for free Redis tiers)
    beat_outbox_interval_seconds: float = 1.0
    beat_expire_interval_seconds: float = 1.0
    beat_reconcile_interval_seconds: float = 3.0
    beat_cleanup_interval_seconds: float = 10.0
    beat_heartbeat_interval_seconds: float = 5.0
    beat_counters_interval_seconds: float = 30.0
    celery_worker_concurrency: int = 2

    # Rate Limiting (Bonus)
    enable_rate_limiting: bool = True
    rate_limit_default_per_minute: int = 600
    rate_limit_location_per_minute: int = 120
    rate_limit_orders_per_minute: int = 300
    rate_limit_support_per_minute: int = 60

    @field_validator("database_url", mode="before")
    @classmethod
    def normalize_database_url(cls, value: str) -> str:
        if not value:
            return value
        if value.startswith("postgres://"):
            return "postgresql+psycopg2://" + value[len("postgres://") :]
        if value.startswith("postgresql://"):
            return "postgresql+psycopg2://" + value[len("postgresql://") :]
        return value

    @property
    def cors_origin_list(self) -> List[str]:
        if self.cors_origins.strip() == "*":
            return ["*"]
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def effective_celery_broker_url(self) -> str:
        return self.celery_broker_url or self.redis_url

    @property
    def effective_celery_result_backend(self) -> str:
        return self.celery_result_backend or self.redis_url


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()


settings = get_settings()
