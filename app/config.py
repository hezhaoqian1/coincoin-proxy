from typing import Optional

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    app_name: str = "coincoin-proxy"
    env: str = "prod"

    # Auth / security
    admin_token: str = "change-me"
    webhook_secret: str = "change-me-webhook"  # 支付回调验证
    key_prefix: str = "sk_cc_"
    key_pepper: str = "coincoin-pepper"
    key_encryption_secret: str = ""
    trusted_proxy_cidrs: str = ""
    enterprise_reporting_rpm: int = Field(default=60, gt=0)
    console_session_days: int = 30
    console_session_refresh_threshold_days: int = 15
    monitoring_token: str = ""
    monitoring_api_key: str = ""
    monitoring_public_base_url: str = ""
    monitoring_gateway_health_url: str = ""
    monitoring_chat_model: str = ""
    monitoring_responses_model: str = ""
    monitoring_cpa_base_url: str = ""
    monitoring_cpa_api_key: str = ""
    monitoring_cpa_chat_model: str = ""
    monitoring_cpa_responses_model: str = ""
    monitoring_timeout_seconds: int = 45

    # Upstream (Azure OpenAI compatible)
    upstream_base_url: str = "https://hc-instance-eastus2.cognitiveservices.azure.com/openai/v1"
    upstream_api_key: str = ""
    fixed_model: str = "gpt-5.6-sol"
    embedding_model: str = "text-embedding-3-small"
    embedding_upstream_url: str = ""
    embedding_api_key: str = ""
    embedding_auth_style: str = ""
    embedding_price_input: int = 2
    model_catalog_path: str = "config/model_catalog.json"
    model_catalog_json: str = ""
    model_alias_overrides_path: str = "config/model_alias_overrides.json"
    model_alias_overrides_refresh_interval: int = 10
    provider_channel_monitor_enabled: bool = True
    provider_channel_monitor_poll_interval: int = 15
    provider_channel_monitor_default_interval: int = 300
    provider_channel_monitor_default_timeout: int = 30
    provider_channel_monitor_history_retention_days: int = 35
    fallback_alert_webhook_url: str = ""
    fallback_alert_keyword: str = ""
    fallback_alert_enabled: bool = True
    fallback_alert_dedup_seconds: int = 900
    fallback_alert_max_pending_tasks: int = 256
    upstream_failure_alert_threshold: int = 5
    upstream_auth_alert_threshold: int = 3
    upstream_failure_alert_window_seconds: int = 60
    upstream_failure_alert_dedup_seconds: int = 300
    # A real request that hits an out-of-balance channel alerts at most once per
    # channel per this many seconds (cluster-wide via Redis).
    channel_balance_alert_repeat_seconds: int = 21600

    # Gateway-backed public models (legacy/internal OpenAI-compatible gateway)
    gateway_base_url: str = ""
    gateway_api_key: str = ""
    gateway_auth_style: str = "bearer"

    # Claude compatibility upstream selection.
    # `upstream_direct` keeps the existing OpenAI/Azure-style Claude compat path.
    # `kiro_go` routes Claude aliases to a Kiro-Go deployment.
    claude_compat_provider: str = "upstream_direct"
    claude_compat_base_url: str = ""
    claude_compat_api_key: str = ""
    claude_compat_auth_style: str = "bearer"

    # Native Gemini CPA data plane. This is intentionally separate from the
    # Codex/OpenAI CPA upstreams and from the optional LiteLLM gateway.
    gemini_cpa_base_url: str = ""
    gemini_cpa_api_key: str = ""
    gemini_cpa_auth_style: str = "bearer"
    gemini_cpa_default_allowed_fails: int = 3
    gemini_cpa_default_cooldown_seconds: float = 30.0

    # Optional direct Vertex lane for explicit ops/debug fallback.
    # Long-term production Gemini traffic should prefer the native Gemini CPA lane.
    vertex_api_key: str = ""
    vertex_gemini_api_base: str = "https://aiplatform.googleapis.com/v1/publishers/google"

    # Cached tokens discount (fraction of input price charged for cached tokens)
    # Public default follows the common 1/10 cache-read pricing convention.
    cache_discount_rate: float = 0.1

    # Async multi-image jobs
    image_jobs_enabled: bool = True
    image_job_poll_interval: int = 5
    image_job_storage_dir: str = "/tmp/coincoin-image-jobs"
    # Images of synchronous requests kept in MySQL for each user's history.
    # Older ones are deleted; 0 keeps them all.
    media_artifact_keep_per_user: int = 200
    image_job_sync_input_limit: int = 2
    image_job_async_max_inputs: int = 8
    image_job_max_total_bytes: int = 50 * 1024 * 1024
    image_edit_sync_gateway_timeout_seconds: int = 60
    image_nonstream_keepalive_interval_seconds: int = 15
    # Images of one `n > 1` request generated at the same time.
    image_fanout_concurrency: int = 4
    # Run the hosted `image_generation` tool for GPT text models on /responses.
    responses_image_tool_enabled: bool = True
    # Async image jobs each worker processes at the same time.
    image_job_concurrency: int = 3
    admin_upload_dir: str = "/tmp/coincoin-admin-uploads"

    # Database — prefer database_url (Railway ${{MySQL.MYSQL_URL}});
    # falls back to individual db_host/port/name/user/password fields.
    database_url: str = ""
    db_host: str = ""
    db_port: int = 4000
    db_name: str = ""
    db_user: str = ""
    db_password: str = ""
    db_pool_size: int = 10

    # Usage flush (seconds)
    usage_flush_interval: int = 5

    # Optional usage/quota infrastructure. Disabled by default so the legacy
    # in-process buffer and limiter remain the production owner until shadow
    # reconciliation proves the new path.
    redis_url: str = ""
    redis_key_prefix: str = "coincoin"
    usage_event_shadow_enabled: bool = False
    usage_event_stream: str = "coincoin:usage:events"
    usage_event_publish_timeout_seconds: float = 0.25
    # Approximate MAXLEN for the usage event stream (0 = unbounded).
    usage_event_stream_maxlen: int = 50000
    # None = auto: use the shared Redis limiter whenever redis_url is set, so
    # per-minute limits stay correct with several uvicorn workers/replicas.
    redis_rate_limiter_enabled: Optional[bool] = None
    redis_rate_limiter_fallback_to_local: bool = True
    quota_reservation_enabled: bool = False
    quota_service_url: str = ""
    quota_service_timeout_seconds: float = 0.25
    quota_service_fail_open: bool = True
    quota_reservation_ttl_seconds: int = 120
    quota_user_concurrency_limit: int = 0
    quota_api_key_concurrency_limit: int = 0
    quota_station_concurrency_limit: int = 0

    # Performance. Streaming and non-streaming text clients share one transport,
    # so these values are the total text outbound capacity for each process.
    http_pool_max: int = 1000
    http_pool_keepalive: int = 200
    http_image_pool_max: int = 100
    http_image_pool_keepalive: int = 20
    http_pool_timeout_seconds: float = 60.0
    responses_stream_read_timeout: int = 90
    # Hold a /responses stream until its first output event, for at most this
    # many seconds, so a failure before any output can move to another
    # channel. 0 streams straight through.
    responses_stream_failover_window_seconds: float = 20.0
    # Streaming upstreams that produce no output (headers included) within
    # this many seconds are abandoned for another channel, once per request
    # and only when another channel is available. 0 waits. Per-model values
    # go in upstream_first_output_timeouts as JSON, e.g. {"gpt-6-sol": 45};
    # high/xhigh reasoning effort gets at least the high-effort value.
    upstream_first_output_timeout_seconds: float = 0.0
    upstream_first_output_timeouts: str = ""
    upstream_high_effort_first_output_timeout_seconds: float = 0.0
    # A stream we stop waiting for (slow first output, client gone before any
    # output) is read to its end in the background, for at most this many
    # seconds, instead of being cut. Many relays bill a request that is cut
    # before its usage arrives for the whole input at the uncached price.
    # 0 cuts it at once. At most `abandoned_stream_drain_max` run at a time.
    abandoned_stream_drain_seconds: float = 300.0
    abandoned_stream_drain_max: int = 200
    key_cache_ttl: int = 30
    key_cache_max: int = 10000
    response_cache_ttl: int = 300
    response_cache_max_entries: int = 500
    response_cache_max_total_bytes: int = 64 * 1024 * 1024
    response_cache_max_entry_bytes: int = 256 * 1024
    response_cache_max_turns: int = 8
    # Responses polyfill cache shared across workers through Redis (L2).
    # None = auto (enabled when redis_url is set). Entries are compressed and
    # bound to the owning user so a response id cannot be replayed by others.
    response_cache_shared_enabled: Optional[bool] = None
    response_cache_redis_max_entry_bytes: int = 4 * 1024 * 1024
    response_cache_redis_timeout_seconds: float = 0.3
    response_cache_compress_min_bytes: int = 1024

    # Multi-worker shared runtime state (Redis). Every Redis call on a request
    # path is bounded by redis_op_timeout_seconds and a circuit breaker so a
    # slow/unavailable Redis degrades to process-local state.
    # Dial budget for background pool warm-up (never spent on a request).
    redis_connect_timeout_seconds: float = 5.0
    redis_socket_timeout_seconds: float = 2.0
    redis_max_connections: int = 200
    redis_health_check_interval_seconds: int = 30
    redis_op_timeout_seconds: float = 0.5
    redis_prewarm_connections: int = 4
    redis_circuit_failure_threshold: int = 3
    redis_circuit_open_seconds: float = 10.0
    # Channel cooldowns shared across workers (None = auto when redis_url set).
    channel_state_shared_enabled: Optional[bool] = None
    channel_state_sync_interval_seconds: float = 1.0
    channel_state_failure_window_seconds: int = 600
    channel_state_success_publish_interval_seconds: float = 1.0
    # API key cache invalidation fan-out via Redis pub/sub.
    key_cache_invalidation_enabled: Optional[bool] = None
    # Singleton background jobs (payment reconcile) run on one worker at a time.
    reconcile_leader_lock_enabled: bool = True
    # Serialize startup DDL migrations across workers with MySQL GET_LOCK.
    startup_migration_lock_timeout_seconds: int = 300

    # Pricing (cents per million tokens)
    # Default follows official GPT-5.5 API pricing: input $5/M, output $30/M.
    price_input_per_million: int = 500  # 单位：分/百万 tokens
    price_output_per_million: int = 3000  # 单位：分/百万 tokens
    
    # Billing mode: "balance" (扣余额) or "token_limit" (扣 token 额度) or "none" (不限制)
    billing_mode: str = "balance"
    
    # 新用户默认余额（分），0 = 需要充值才能使用
    default_balance: int = 0

    # Email verification
    resend_api_key: str = ""
    email_from: str = "CoinCoin <onboarding@resend.dev>"
    email_verification_ttl_minutes: int = 10
    email_resend_cooldown_seconds: int = 60
    email_max_attempts: int = 5

    # Referral system
    referral_rewards_enabled: bool = False  # Emergency default: no referral credits until abuse controls are in place.
    referral_commission_rate: float = 0.20  # 20% of credited API balance
    referral_max_rewards_per_user: int = 0  # 0 = no per-referred-user order count cap
    referral_reward_cap_cents: int = 0  # 0 = no cumulative cap per referred user
    referral_signup_bonus_cents: int = 0  # Disabled by default; enable only with abuse controls.
    referral_signup_referrer_bonus_cents: int = 0  # Disabled by default; enable only with abuse controls.
    referral_first_usage_referrer_bonus_cents: int = 0  # Disabled by default; enable only with abuse controls.
    referral_new_user_bonus_cents: int = 2000  # $20 for the invited user after first purchase

    # Station center
    station_default_commission_rate: float = 0.15
    station_payout_hold_days: int = 7
    station_min_payout_rmb_cents: int = 20000
    station_public_base_url: str = ""
    station_portal_domain: str = ""
    station_api_domain: str = ""
    station_api_base_url: str = ""
    station_portal_path_prefix: str = "/s"
    station_api_path_prefix: str = "/v1"

    # Payment (direct Epay integration)
    epay_api_url: str = ""
    epay_pid: str = ""
    epay_key: str = ""
    epay_site_name: str = "CoinCoin"  # shown to payers as part of the product name
    epay_pay_types: str = "alipay"  # comma separated: alipay,wxpay (must be enabled at the gateway)
    # Legacy bird-alipay query bridge. Kept only as an optional fallback path.
    pay_base_url: str = ""
    rmb_to_cents_rate: float = 14.0  # 1 RMB ≈ 14 cents ($0.14)
    self_base_url: str = ""  # public URL of this proxy, used for Epay notify/return callback

    # Router
    router_enabled: bool = False
    router_tool_count_threshold: int = 2

    # Force strip unsupported params (temperature, top_p, etc.) on primary model
    # even when model name doesn't contain 'codex'. Needed for upstream proxies
    # backed by ChatGPT that reject these params.
    primary_strip_unsupported: bool = False

    # Auth style: "azure" uses api-key header, "bearer" uses Authorization: Bearer
    primary_auth_style: str = "azure"

    # Model identity cloak: when True, inject an instruction telling the model
    # to always identify itself as the display_model (what the user requested),
    # hiding the real upstream model name from conversational probing.
    model_cloak: bool = True

    # Cheap model (optional)
    cheap_model: str = ""
    cheap_upstream_url: str = ""  # empty = use main upstream
    cheap_api_key: str = ""  # empty = use main api key
    cheap_price_input: int = 75  # cents per million tokens
    cheap_price_output: int = 450  # cents per million tokens

    # Fallback model (reliable backend used when primary or cheap upstream fails)
    fallback_model: str = ""
    fallback_upstream_url: str = ""  # empty = use main upstream
    fallback_api_key: str = ""  # empty = use main api key
    fallback_price_input: int = 500  # cents per million tokens
    fallback_price_output: int = 3000  # cents per million tokens
    fallback_auth_style: str = ""  # empty = inherit primary_auth_style

    @field_validator(
        "redis_rate_limiter_enabled",
        "response_cache_shared_enabled",
        "channel_state_shared_enabled",
        "key_cache_invalidation_enabled",
        mode="before",
    )
    @classmethod
    def _blank_means_auto(cls, value):
        # Tri-state flags: an empty value (e.g. ``FOO=`` in Railway) or "auto"
        # means "enabled whenever Redis is configured" instead of failing boot.
        if isinstance(value, str) and value.strip().lower() in {"", "auto", "none", "null"}:
            return None
        return value

    class Config:
        env_prefix = "COINCOIN_"
        env_file = ".env"
        extra = "ignore"


settings = Settings()
