"""
Centralized settings for the Voice-Clone Lipsync Pipeline.

Loads from environment variables / .env via pydantic-settings so no API
keys are ever hardcoded in source.
"""

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # ElevenLabs
    elevenlabs_api_key: str
    elevenlabs_target_voice_id: str

    # Sync Labs (added Day 2-3, declared here now so config stays centralized)
    sync_labs_api_key: str | None = None

    # General
    log_level: str = "INFO"

    # Orchestration (Day 4)
    jobs_output_dir: str = "job_outputs"
    incoming_dir: str = "incoming"
    incoming_poll_interval_seconds: int = 30
    # Empty by default (no cross-origin frontend yet) - restrictive per
    # enterprise standard. Override in .env as a JSON array once a
    # frontend needs to call this API cross-origin.
    cors_allowed_origins: list[str] = []

    # API hardening (Day 6)
    # If set, POST /jobs requires this exact value in the X-API-Key
    # header. None by default so local dev/testing keeps working without
    # extra setup - set it in .env before exposing this server beyond
    # localhost. This is a shared-secret check, not real auth (no
    # per-user identity, no rotation) - adequate for a single-operator
    # tool, not a substitute for real auth on a multi-tenant deployment.
    pipeline_api_key: str | None = None

    # Public demo frontend (Phase 1)
    # Admin key required to generate invite codes via POST /demo/admin/codes.
    # None by default - the code-generation endpoint refuses all requests
    # until this is set, so it's never accidentally open on a fresh deploy.
    demo_admin_key: str | None = None

    # Public demo frontend (Phase 2) - Stripe Checkout for a visitor with
    # no invite code. All three below are None/default until explicitly
    # set - POST /demo/checkout refuses to create a session if the Stripe
    # keys aren't configured, same "refuse rather than silently misbehave"
    # pattern as demo_admin_key.
    stripe_secret_key: str | None = None
    stripe_publishable_key: str | None = None
    # Optional - only needed if the Stripe webhook endpoint is wired up
    # (used for audit logging in Phase 2; payment is actually verified by
    # retrieving the Checkout Session directly at redemption time, not by
    # trusting the webhook alone, so this being unset does not break the
    # paid-access flow itself).
    stripe_webhook_secret: str | None = None
    # Price for one demo run, in whole US dollars. $5 is a placeholder -
    # Umair should set this deliberately, not just accept the default.
    demo_price_usd: int = 5
    # Base URL Stripe redirects back to after Checkout. Must be a real
    # publicly-reachable URL once this is deployed (e.g.
    # https://lipsync.datawebify.com) - localhost only works for Umair's
    # own local testing in Stripe test mode.
    public_base_url: str = "http://localhost:8000"

    # Long-form video + brief alignment (Phase 3 extension)
    # Whisper transcription (Groq, OpenAI-compatible endpoint) used by the
    # brief-alignment gate. None = the gate reports "skipped" rather than
    # passing silently.
    groq_api_key: str | None = None
    groq_whisper_model: str = "whisper-large-v3"
    # Per-segment cap for long-form jobs. 20s matches the Sync Labs free
    # tier; raise it to your plan's real per-generation limit.
    longform_max_segment_seconds: float = 20.0
    longform_min_segment_seconds: float = 3.0
    # Brief-alignment thresholds (word error rate / script coverage).
    alignment_max_wer: float = 0.25
    alignment_min_coverage: float = 0.85
    # Cross-segment consistency tolerances.
    consistency_max_loudness_spread_lu: float = 3.0
    consistency_max_fps_delta: float = 0.5

    # LLM used by the creative brief agent
    anthropic_api_key: str | None = None
    anthropic_model: str = "claude-sonnet-5-5"

    # Operations hub (brief agent feedback memory, approvals, metrics)
    hub_data_dir: str = "hub_data"
    # Webhook connectors must be public https by default (SSRF guard). Set
    # true only for local development against a localhost receiver.
    # The hub endpoints spend money (model and lipsync calls) and expose
    # outputs, so they refuse all requests unless PIPELINE_API_KEY is set.
    # Set this true only for local development without a key.
    hub_allow_open_access: bool = False
    hub_allow_private_webhooks: bool = False
    hub_webhook_timeout_seconds: float = 10.0
    # Price inputs for the ROI cost lines. None means the cost is reported as
    # "not configured", never estimated. Take real prices from your own plans.
    llm_price_input_per_mtok_usd: float | None = None
    llm_price_output_per_mtok_usd: float | None = None
    lipsync_price_per_generation_usd: float | None = None
    web_search_price_per_1000_usd: float | None = None
    # Voice for the script-to-speech read in the brief-to-video path. Empty means
    # the target voice. A synthetic read is not a human performance.
    script_read_voice_id: str | None = None

    # Reject an upload once its body exceeds this many bytes, checked
    # while streaming to disk (not just Content-Length, which a client
    # can lie about). 100MB covers real short-form video/audio with
    # headroom without letting an unbounded upload fill the disk.
    max_upload_bytes: int = 100 * 1024 * 1024


settings = Settings()  # type: ignore[call-arg]
