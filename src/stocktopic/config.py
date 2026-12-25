from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from pathlib import Path

UNIFIED_OPENAI_MODEL = "gpt-5.6-sol"


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    value = raw.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise RuntimeError(f"Invalid boolean environment variable: {name}")


def load_dotenv(path: Path = Path(".env")) -> None:
    """Small dotenv loader so production does not depend on python-dotenv."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


@dataclass(frozen=True, slots=True)
class Settings:
    tushare_token: str
    db_path: Path
    archive_dir: Path
    tushare_mcp_url: str = ""
    tushare_rt_k_enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 8765
    market_timezone: str = "Asia/Shanghai"
    quote_interval_minutes: int = 5
    cluster_interval_minutes: int = 5
    anomaly_display_min_severity: float = 68.0
    anomaly_discovery_min_severity: float = 65.0
    maximum_candidates_per_run: int = 0
    # Kept for service compatibility: this is now the local early-discovery floor.
    minimum_limit_touches: int = 2
    formal_limit_touches: int = 4
    novelty_lookback_trade_days: int = 60
    novelty_confidence_threshold: float = 70.0
    catalyst_confidence_threshold: float = 65.0
    minimum_expected_duration_days: int = 3
    leader_upside_threshold_pct: float = 30.0
    catalyst_refresh_hours: str = "08:40,15:30"
    stale_after_seconds: int = 120
    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    openai_model: str = UNIFIED_OPENAI_MODEL
    # Legacy task-model fields remain for compatibility with health/debug consumers.
    # Runtime routing is intentionally unified on gpt-5.6-sol.
    openai_catalyst_model: str = UNIFIED_OPENAI_MODEL
    openai_admission_model: str = UNIFIED_OPENAI_MODEL
    openai_cluster_model: str = UNIFIED_OPENAI_MODEL
    openai_timeout_seconds: float = 120.0
    wecom_bot_webhook: str = ""
    feishu_bot_webhook: str = field(default="", repr=False)
    feishu_bot_secret: str = field(default="", repr=False)
    admin_username: str = "admin"
    admin_password: str = ""
    app_api_token: str = ""
    session_cookie_days: int = 400
    public_base_url: str = "https://stock.bnken.com"
    log_level: str = "INFO"

    ccw_api_key: str = field(default="", repr=False)
    ccw_base_url: str = "https://api.codingchangeworld.com/api/v1/page"
    ccw_radar_enabled: bool = False
    ccw_backup_enabled: bool = False
    ccw_allow_http: bool = False
    ccw_overview_enabled: bool = False
    ccw_limit_pool_enabled: bool = False
    radar_enabled: bool = True
    board_quotes_enabled: bool = False
    board_fallback_enabled: bool = True
    board_source: str = "eastmoney_https"
    dcag_plan: str = field(default="", repr=False)

    @classmethod
    def from_env(cls, require_secrets: bool = True) -> Settings:
        load_dotenv()
        token = os.getenv("TUSHARE_TOKEN", "").strip()
        mcp_url = os.getenv("TUSHARE_MCP_URL", "").strip()
        if require_secrets and not (mcp_url or token):
            raise RuntimeError(
                "Missing required environment variable: TUSHARE_MCP_URL or TUSHARE_TOKEN"
            )
        board_source = os.getenv("STOCKTOPIC_BOARD_SOURCE", "eastmoney_https").strip()
        if board_source not in {"eastmoney_https", "dcag_tcp"}:
            raise RuntimeError("Invalid STOCKTOPIC_BOARD_SOURCE")
        db_path = Path(os.getenv("STOCKTOPIC_DB_PATH", "./data/stocktopic.sqlite3"))
        archive_dir = Path(os.getenv("STOCKTOPIC_ARCHIVE_DIR", "./data/archive"))
        admin_password = os.getenv("ADMIN_PASSWORD", "").strip()
        app_api_token = os.getenv("APP_API_TOKEN", "").strip()
        openai_model = UNIFIED_OPENAI_MODEL
        early_limit_touches = max(2, int(os.getenv("EARLY_LIMIT_TOUCHES", "2")))
        # MINIMUM_LIMIT_TOUCHES=4 existed in previous installs. Preserve it as a
        # backwards-compatible formal threshold instead of letting it block the new
        # 2-3 stock observation layer.
        formal_limit_touches = max(
            4,
            int(
                os.getenv(
                    "FORMAL_LIMIT_TOUCHES",
                    os.getenv("MINIMUM_LIMIT_TOUCHES", "4"),
                )
            ),
        )
        if require_secrets and not admin_password:
            raise RuntimeError("Missing required environment variable: ADMIN_PASSWORD")
        if require_secrets and not app_api_token:
            raise RuntimeError("Missing required environment variable: APP_API_TOKEN")
        return cls(
            tushare_token=token,
            ccw_api_key=os.getenv("CCW_API_KEY", "").strip(),
            ccw_base_url=os.getenv(
                "CCW_BASE_URL", "https://api.codingchangeworld.com/api/v1/page"
            ).strip().rstrip("/"),
            ccw_radar_enabled=_env_bool("CCW_RADAR_ENABLED", False),
            ccw_backup_enabled=_env_bool("CCW_BACKUP_ENABLED", False),
            ccw_allow_http=_env_bool("CCW_ALLOW_HTTP", False),
            ccw_limit_pool_enabled=_env_bool("CCW_LIMIT_POOL_ENABLED", True),
            ccw_overview_enabled=_env_bool("CCW_OVERVIEW_ENABLED", False),
            board_source=board_source,
            dcag_plan=os.getenv("STOCKTOPIC_DCAG_PLAN", ""),
            board_fallback_enabled=_env_bool("STOCKTOPIC_BOARD_FALLBACK", True),
            board_quotes_enabled=_env_bool("STOCKTOPIC_BOARD_QUOTES", False),
            radar_enabled=_env_bool("STOCKTOPIC_RADAR_ENABLED", True),
            db_path=db_path,
            archive_dir=archive_dir,
            tushare_mcp_url=mcp_url,
            tushare_rt_k_enabled=(
                _env_bool("TUSHARE_RT_K_ENABLED", True)
                and not _env_bool("STOCKTOPIC_BOARD_QUOTES", False)
                and _env_bool("STOCKTOPIC_RT_K_OPT_IN", False)
            ),
            host=os.getenv("STOCKTOPIC_HOST", "127.0.0.1"),
            port=int(os.getenv("STOCKTOPIC_PORT", "8765")),
            anomaly_display_min_severity=float(os.getenv("ANOMALY_DISPLAY_MIN_SEVERITY", "68")),
            anomaly_discovery_min_severity=float(os.getenv("ANOMALY_DISCOVERY_MIN_SEVERITY", "65")),
            maximum_candidates_per_run=int(os.getenv("MAXIMUM_CANDIDATES_PER_RUN", "0")),
            minimum_limit_touches=early_limit_touches,
            formal_limit_touches=formal_limit_touches,
            novelty_lookback_trade_days=int(os.getenv("NOVELTY_LOOKBACK_TRADE_DAYS", "60")),
            novelty_confidence_threshold=float(os.getenv("NOVELTY_CONFIDENCE_THRESHOLD", "70")),
            catalyst_confidence_threshold=float(os.getenv("CATALYST_CONFIDENCE_THRESHOLD", "65")),
            minimum_expected_duration_days=int(os.getenv("MINIMUM_EXPECTED_DURATION_DAYS", "3")),
            leader_upside_threshold_pct=float(os.getenv("LEADER_UPSIDE_THRESHOLD_PCT", "30")),
            catalyst_refresh_hours=os.getenv(
                "CATALYST_REFRESH_HOURS", "08:40,15:30"
            ).strip(),
            openai_api_key=os.getenv("OPENAI_API_KEY", "").strip(),
            openai_base_url=(
                os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1").strip()
                or "https://api.openai.com/v1"
            ),
            openai_model=openai_model,
            openai_catalyst_model=openai_model,
            openai_admission_model=openai_model,
            openai_cluster_model=openai_model,
            openai_timeout_seconds=max(
                30.0,
                min(300.0, float(os.getenv("OPENAI_TIMEOUT_SECONDS", "120"))),
            ),
            wecom_bot_webhook=os.getenv("WECOM_BOT_WEBHOOK", "").strip(),
            feishu_bot_webhook=os.getenv("FEISHU_BOT_WEBHOOK", "").strip(),
            feishu_bot_secret=os.getenv("FEISHU_BOT_SECRET", "").strip(),
            admin_username=os.getenv("ADMIN_USERNAME", "admin").strip(),
            admin_password=admin_password,
            app_api_token=app_api_token,
            session_cookie_days=max(
                1,
                min(400, int(os.getenv("SESSION_COOKIE_DAYS", "400"))),
            ),
            public_base_url=os.getenv("PUBLIC_BASE_URL", "https://stock.bnken.com")
            .strip()
            .rstrip("/"),
            log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
        )

    def ensure_directories(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.archive_dir.mkdir(parents=True, exist_ok=True)

    def validate_integrations(self) -> list[str]:
        warnings: list[str] = []
        if not (self.tushare_mcp_url or self.tushare_token):
            warnings.append("TUSHARE_MCP_URL or TUSHARE_TOKEN missing: market data disabled")
        if not self.openai_api_key:
            warnings.append("OPENAI_API_KEY missing: AI naming and news explanation disabled")
        if not self.feishu_bot_webhook:
            warnings.append("Feishu group robot webhook not configured: push disabled")
        return warnings


def generate_secret() -> str:
    return secrets.token_urlsafe(32)
