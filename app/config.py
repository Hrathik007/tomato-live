from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://tomato:REPLACE_DATABASE_PASSWORD@localhost:5432/tomato"
    redis_url: str = "redis://localhost:6379/0"
    jwt_secret: str = "dev-only-change-this-secret"
    jwt_expire_minutes: int = 10080
    webhook_secret: str = "REDACTED_EVALUATOR_WEBHOOK_SECRET"
    eval_actors_enabled: bool = False
    dispatch_radius_km: float = 8.0
    offer_ttl_seconds: int = 30
    location_offline_seconds: int = 60
    app_env: str = "development"


settings = Settings()

