from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://tomato:REPLACE_DATABASE_PASSWORD@localhost:5432/tomato"
    redis_url: str = "redis://localhost:6379/0"
    dispatch_backend: str = "celery"
    db_pool_size: int = Field(default=16, ge=1, le=100)
    db_max_overflow: int = Field(default=8, ge=0, le=100)
    rate_limit_enabled: bool = True
    rate_limit_window_seconds: int = Field(default=60, ge=1, le=3600)
    rate_limit_per_minute: int = Field(default=600, ge=1)
    rate_limit_location_per_minute: int = Field(default=120, ge=1)
    rate_limit_support_per_minute: int = Field(default=30, ge=1)
    rate_limit_eval_per_minute: int = Field(default=120, ge=1)
    jwt_secret: str = "dev-only-change-this-secret"
    jwt_expire_minutes: int = 10080
    webhook_secret: str = "replace-with-a-private-webhook-secret"
    webhook_timestamp_tolerance_seconds: int = 300
    enable_eval_hooks: bool = Field(default=False, validation_alias=AliasChoices(
        "ENABLE_EVAL_HOOKS", "EVAL_ACTORS_ENABLED"))
    dispatch_radius_km: float = Field(default=8.0, gt=0)
    surge_dispatch_enabled: bool = False
    surge_max_radius_km: float = Field(default=12.0, gt=0)
    surge_demand_ratio: float = Field(default=1.5, ge=1)
    offer_ttl_seconds: int = Field(default=30, ge=30, le=30)
    dispatch_retry_base_seconds: int = 2
    dispatch_retry_max_seconds: int = 60
    dispatch_message_max_attempts: int = 5
    dispatch_reclaim_idle_ms: int = 15000
    location_offline_seconds: int = 60
    dispatch_candidate_limit: int = 1000
    location_cleanup_interval_seconds: int = 15
    eta_average_speed_kmh: float = Field(default=20.0, gt=0)
    eta_road_distance_factor: float = Field(default=1.25, gt=0)
    eta_pickup_handling_seconds: int = Field(default=300, ge=0)
    eta_minimum_seconds: int = Field(default=60, ge=0)
    sse_heartbeat_seconds: int = Field(default=15, ge=1)
    sse_event_queue_size: int = Field(default=64, ge=1)
    ai_enabled: bool = False
    ai_provider: str = "openai_compatible"
    ai_api_key: str | None = None
    ai_base_url: str = "https://generativelanguage.googleapis.com/v1beta/openai"
    ai_model: str = "gemini-3.5-flash-lite"
    ai_timeout_seconds: float = Field(default=12.0, gt=0, le=60)
    ai_max_tool_rounds: int = Field(default=4, ge=1, le=8)
    payment_delay_threshold_seconds: int = Field(default=300, ge=1)
    restaurant_acceptance_delay_seconds: int = Field(default=300, ge=1)
    preparation_delay_threshold_seconds: int = Field(default=1800, ge=1)
    no_rider_delay_threshold_seconds: int = Field(default=120, ge=1)
    pickup_delay_threshold_seconds: int = Field(default=600, ge=1)
    delivery_delay_threshold_seconds: int = Field(default=1200, ge=1)
    app_env: str = "development"

    @field_validator("database_url", mode="before")
    @classmethod
    def normalize_database_url(cls, value):
        if isinstance(value, str) and value.startswith(("postgres://", "postgresql://")):
            return "postgresql+psycopg://" + value.split("://", 1)[1]
        return value


settings = Settings()

