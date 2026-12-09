from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class AppSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    app_name: str = Field(default="Travel Planner Multi-Agent")
    app_version: str = Field(default="2.1.0")
    app_env: str = Field(default="dev")
    log_level: str = Field(default="INFO")

    mcp_12306_http_url: str = Field(default="")
    amap_maps_api_key: str = Field(default="")
    amap_key: str = Field(default="")

    llm_base_url: str = Field(default="")
    llm_api_key: str = Field(default="")
    llm_model: str = Field(default="deepseek-chat")

    api_key_enabled: bool = Field(default=False)
    api_key_value: str = Field(default="")

    # 登录凭证有效期（天），过期后前端回到登录页
    token_ttl_days: int = Field(default=7)
    # 令牌签名密钥；APP_ENV=prod 时缺失会启动失败
    token_secret: str = Field(default="")
    # 游客账号保留天数，启动与每日任务会清理更早的游客
    guest_retention_days: int = Field(default=7)
    # CORS 允许的来源，逗号分隔；留空表示只允许同源
    cors_allow_origins: str = Field(default="")
    # 健康检查里展示的提交号，由部署脚本注入
    git_commit: str = Field(default="")

    redis_url: str = Field(default="")
    redis_prefix: str = Field(default="travel:session:")

    mysql_host: str = Field(default="127.0.0.1")
    mysql_port: int = Field(default=3306)
    mysql_user: str = Field(default="root")
    mysql_password: str = Field(default="")
    mysql_database: str = Field(default="travel_agent")
    mysql_charset: str = Field(default="utf8mb4")

    rate_limit_enabled: bool = Field(default=False)
    rate_plan_per_minute: int = Field(default=5)
    rate_plan_per_day: int = Field(default=50)
    rate_auth_per_hour: int = Field(default=10)
    stream_max_per_ip: int = Field(default=2)
    # 每日全站 token 上限（输入+输出），超过后拒绝新的规划请求
    daily_token_budget: int = Field(default=2_000_000)
    # 成本估算单价（元 / 1K tokens），用于 /admin/stats
    llm_input_price_per_1k: float = Field(default=0.0)
    llm_output_price_per_1k: float = Field(default=0.0)
    # 仅当请求头带有该标记时才信任 X-Forwarded-For（由 nginx 注入）
    proxy_trust_header: str = Field(default="X-Proxy-Trust")
    proxy_trust_value: str = Field(default="nginx")
    rate_limit_requests: int = Field(default=30)
    rate_limit_window_seconds: int = Field(default=60)
    rate_limit_whitelist: str = Field(default="127.0.0.1,::1,testclient")


settings = AppSettings()
