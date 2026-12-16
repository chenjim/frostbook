"""运行配置：从环境变量 / 根目录 .env 加载，启动时校验必填项。"""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

REQUIRED = [
    "LLM_BASE_URL",
    "LLM_API_KEY",
    "LLM_MODEL",
    "SMTP_HOST",
    "SMTP_PORT",
    "SMTP_USER",
    "SMTP_PASS",
    "SMTP_FROM",
    "SESSION_COOKIE_SECRET",
]


def load_dotenv(path: Path = ROOT / ".env") -> None:
    """标准库解析 .env（key=value 行，忽略注释），不覆盖已存在的环境变量。"""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        # 支持 `export KEY=val` 前缀
        if line.startswith("export "):
            line = line[7:].lstrip()
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        # 仅去除最外层一对匹配引号
        if len(value) >= 2 and ((value[0] == '"' and value[-1] == '"') or (value[0] == "'" and value[-1] == "'")):
            value = value[1:-1]
        if key and key not in os.environ:
            os.environ[key] = value


class Config:
    def __init__(self) -> None:
        missing = [k for k in REQUIRED if not os.environ.get(k)]
        if missing:
            raise RuntimeError(f"缺少必要环境变量: {', '.join(missing)}")
        self.llm_base_url = os.environ["LLM_BASE_URL"]
        self.llm_api_key = os.environ["LLM_API_KEY"]
        self.llm_model = os.environ["LLM_MODEL"]
        self.smtp_host = os.environ["SMTP_HOST"]
        self.smtp_port = int(os.environ["SMTP_PORT"])
        self.smtp_user = os.environ["SMTP_USER"]
        self.smtp_pass = os.environ["SMTP_PASS"]
        self.smtp_from = os.environ["SMTP_FROM"]
        self.secret = os.environ["SESSION_COOKIE_SECRET"]
        self.port = int(os.environ.get("PORT", "45680"))
        self.db_path = os.environ.get("DB_PATH", str(ROOT / "data" / "bookmarks.db"))
        self.max_bookmarks_per_user = int(os.environ.get("MAX_BOOKMARKS_PER_USER", "1000"))
        self.trash_retention_days = int(os.environ.get("TRASH_RETENTION_DAYS", "30"))
        self.trash_max_size = int(os.environ.get("TRASH_MAX_SIZE", "100"))
        # 图标磁盘缓存目录（多源回退抓取后的落盘位置）
        self.favicon_cache_dir = os.environ.get("FAVICON_CACHE_DIR", str(ROOT / "data" / "favicons"))
        # 外网代理（jina 抓取与 favicon 回退共用），默认直连；jina 被墙时必须设置
        self.favicon_proxy = os.environ.get("FAVICON_PROXY", "")
        # SSRF 防护：是否允许抓取内网/回环地址，默认 false
        self.fetch_allow_private = os.environ.get("FETCH_ALLOW_PRIVATE", "false").lower() in ("1", "true", "yes")
        # 死链检测：单请求超时（秒）与并发探测数
        self.check_timeout = float(os.environ.get("CHECK_TIMEOUT", "8"))
        self.check_concurrency = int(os.environ.get("CHECK_CONCURRENCY", "8"))
        # 死链检测请求 Referer（站点来源标识，仅影响探测请求头；默认不发送，按需在 .env 配置）
        self.check_referer = os.environ.get("CHECK_REFERER", "").strip()
        # 死链检测代理：直连失败（超时/连接/TLS）时走代理重试一次；默认沿用 FAVICON_PROXY
        self.check_proxy = (os.environ.get("CHECK_PROXY") or os.environ.get("FAVICON_PROXY") or "").strip()
        # 顶部通知栏文案，默认为空
        self.notice = os.environ.get("NOTICE", "")
        # 管理员邮箱集合（逗号分隔）；登录时邮箱命中则自动提升为 admin
        self.admin_emails: set[str] = {
            e.strip().lower()
            for e in os.environ.get("ADMIN_EMAILS", "").split(",")
            if e.strip()
        }
        # ── 语义搜索（embedding 向量）──
        # EMBEDDING_MODEL 非空即启用；BASE_URL/API_KEY 必须显式配置，不隐式复用 LLM 通道
        self.embedding_model = os.environ.get("EMBEDDING_MODEL", "").strip()
        self.embedding_base_url = os.environ.get("EMBEDDING_BASE_URL", "").strip()
        self.embedding_api_key = os.environ.get("EMBEDDING_API_KEY", "").strip()
        if self.embedding_model and (not self.embedding_base_url or not self.embedding_api_key):
            raise RuntimeError("配置 EMBEDDING_MODEL 时必须同时配置 EMBEDDING_BASE_URL 与 EMBEDDING_API_KEY")
        # ── Reranker 精排（可选）──
        # RERANKER_MODEL 非空即启用两阶段搜索（余弦召回 → rerank 精排）；
        # 网关需支持 Jina 风格 POST {base_url}/rerank；同样必须显式配置，不隐式复用 LLM 通道
        self.reranker_model = os.environ.get("RERANKER_MODEL", "").strip()
        self.reranker_base_url = os.environ.get("RERANKER_BASE_URL", "").strip()
        self.reranker_api_key = os.environ.get("RERANKER_API_KEY", "").strip()
        if self.reranker_model and (not self.reranker_base_url or not self.reranker_api_key):
            raise RuntimeError("配置 RERANKER_MODEL 时必须同时配置 RERANKER_BASE_URL 与 RERANKER_API_KEY")
        # ── 防刷限流参数 ──
        self.ip_send_interval = int(os.environ.get("IP_SEND_INTERVAL", "30"))
        self.ip_send_per_minute = int(os.environ.get("IP_SEND_PER_MINUTE", "5"))
        self.ip_send_per_hour = int(os.environ.get("IP_SEND_PER_HOUR", "30"))
        self.global_send_per_hour = int(os.environ.get("GLOBAL_SEND_PER_HOUR", "200"))
        self.global_send_per_day = int(os.environ.get("GLOBAL_SEND_PER_DAY", "1000"))


load_dotenv()


_config: Config | None = None


def get_config() -> Config:
    """懒加载单例，便于测试时先注入环境变量。"""
    global _config
    if _config is None:
        _config = Config()
    return _config