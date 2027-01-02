from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    PROJECT_NAME: str = "LEL Store"
    API_V1_STR: str = "/api/v1"

    # Runtime environment: "development" | "staging" | "production".
    # Security-sensitive fallbacks (mock payments, unsigned webhooks, test
    # endpoints) are only permitted outside production.
    ENVIRONMENT: str = "development"

    # CORS
    ALLOWED_ORIGINS: list[str]

    # Database
    DATABASE_URL: str

    # JWT Authentication
    SECRET_KEY: str
    REFRESH_SECRET_KEY: str
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7
    ALGORITHM: str

    # Application-level encryption for sensitive PII (seller ID numbers).
    # Comma-separated Fernet keys allow rotation: the first key encrypts new
    # values, and all listed keys are tried when decrypting old values.
    PII_ENCRYPTION_KEY: str = ""

    # Google Sign-In
    GOOGLE_CLIENT_ID: str = ""

    # Cloudflare Turnstile (bot protection on registration).
    # Empty = verification skipped (local dev). Set in production.
    TURNSTILE_SECRET_KEY: str = ""

    # Mobile signup exemption: the native app cannot render the Turnstile
    # widget, so it sends X-App-Platform + X-App-Key instead. Empty =
    # no exemption (mobile password signup keeps requiring Turnstile).
    MOBILE_APP_KEY: str = ""

    # Vision provider keys (LangChain reads GOOGLE_API_KEY / GEMINI_API_KEY,
    # OPENAI_API_KEY, ANTHROPIC_API_KEY from the environment; declaring them
    # here keeps Settings validation from rejecting the .env file).
    GOOGLE_API_KEY: str = ""
    GEMINI_API_KEY: str = ""
    OPENAI_API_KEY: str = ""
    ANTHROPIC_API_KEY: str = ""

    # Redis Configuration
    REDIS_URL: str = "redis://localhost:6379/0"
    REDIS_PASSWORD: str = ""

    # Celery Configuration - Use REDIS_URL for both broker and backend
    CELERY_BROKER_URL: str = ""
    CELERY_RESULT_BACKEND: str = ""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        # Set Celery URLs from REDIS_URL if not explicitly provided
        if not self.CELERY_BROKER_URL:
            self.CELERY_BROKER_URL = self.REDIS_URL
        if not self.CELERY_RESULT_BACKEND:
            self.CELERY_RESULT_BACKEND = self.REDIS_URL

    # Email Configuration
    SMTP_HOST: str = "smtp.gmail.com"
    SMTP_PORT: int = 587
    SMTP_USERNAME: str = ""
    SMTP_PASSWORD: str = ""
    SMTP_USE_TLS: bool = True
    SMTP_USE_SSL: bool = False
    FROM_EMAIL: str = ""
    FROM_NAME: str = "LEL Store"

    # Email verification settings
    EMAIL_VERIFICATION_EXPIRE_MINUTES: int = 15
    PASSWORD_RESET_EXPIRE_MINUTES: int = 30

    # Flutterwave Configuration (v3 Direct API — full replacement for Paystack).
    # FLUTTERWAVE_SECRET_KEY signs server-side calls (never expose publicly).
    # FLUTTERWAVE_PUBLIC_KEY is safe for client-side reference only.
    # FLUTTERWAVE_ENCRYPTION_KEY is required for direct card charges (3DES).
    # FLUTTERWAVE_SECRET_HASH verifies inbound webhooks (verif-hash header).
    FLUTTERWAVE_SECRET_KEY: str = ""
    FLUTTERWAVE_PUBLIC_KEY: str = ""
    FLUTTERWAVE_ENCRYPTION_KEY: str = ""
    FLUTTERWAVE_SECRET_HASH: str = ""
    FLUTTERWAVE_BASE_URL: str = "https://api.flutterwave.com/v3"

    # Deprecated Paystack keys — kept only so pre-migration .env files still
    # parse. Unused by the Flutterwave integration; remove after cutover.
    PAYSTACK_SECRET_KEY: str = ""
    PAYSTACK_PUBLIC_KEY: str = ""
    PAYSTACK_WEBHOOK_SECRET: str = ""

    # Frontend URL — used for deep links in emails (e.g. "View Order" CTA)
    # and as the base for the email logo image.
    FRONTEND_URL: str = "https://lelstore.com"

    # Image search (provider-agnostic LangChain vision).
    # VISION_PROVIDER: LangChain provider prefix used with init_chat_model,
    # e.g. "google_genai" (default, needs GOOGLE_API_KEY or GEMINI_API_KEY),
    # "openai" (needs OPENAI_API_KEY + langchain-openai installed),
    # "anthropic" (needs ANTHROPIC_API_KEY + langchain-anthropic installed).
    VISION_PROVIDER: str = "google_genai"
    VISION_MODEL: str = "gemini-3.1-flash-lite"
    VISION_TIMEOUT: int = 30
    IMAGE_SEARCH_MAX_MB: int = 5
    IMAGE_SEARCH_CACHE_TTL: int = 86400  # 24h, keyed by image SHA256

    # Carts reserve stock as items are added; a cart idle this many days is
    # emptied and its stock released by the daily `release_stale_carts` task.
    STALE_CART_DAYS: int = 7
    # Seller payouts call Flutterwave Transfers only when this is true (and
    # keys are set). Keep false in development and tests: no real payouts.
    PAYOUT_TRANSFERS_ENABLED: bool = False

    # Security email — set to False to stop sending a "New Sign-In" email on
    # every login (useful when users authenticate frequently from mobile).
    SEND_LOGIN_EMAIL: bool = True

    # Seller KYC document storage. Files are private: there is no static mount,
    # and downloads go through authenticated endpoints only. A relative path is
    # resolved against the backend project root.
    KYC_STORAGE_DIR: str = "private/kyc"
    KYC_MAX_FILE_MB: int = 10

    # Dispute and customer-report evidence (phase 10). Private, like KYC.
    CASE_STORAGE_DIR: str = "private/cases"
    CASE_MAX_FILE_MB: int = 5
    CASE_MAX_FILES_PER_PARTY: int = 5

    # Logging Configuration
    LOG_LEVEL: str = "INFO"
    JSON_LOGS: bool = False
    LOG_TO_FILE: bool = False  # Disabled file-based logging
    LOG_TO_CONSOLE: bool = True

    model_config = SettingsConfigDict(env_file=".env", case_sensitive=True)


settings = Settings()
