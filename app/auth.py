"""邮箱验证码登录、会话与鉴权依赖。"""
import re
import secrets
import threading
import time
from datetime import timedelta

from fastapi import HTTPException, Request
from sqlmodel import Session as DbSession, select

from . import mailer
from .config import get_config
from .db import EmailCode, Session as SessionModel, User, engine, purge_user, utcnow

COOKIE_NAME = "session"
CODE_TTL = timedelta(minutes=5)
SESSION_TTL = timedelta(days=30)
# cookie 有效期与服务端 session 对齐，确保浏览器持久化（否则为会话 cookie，关闭即丢）
SESSION_COOKIE_MAX_AGE = int(SESSION_TTL.total_seconds())
SEND_INTERVAL = 30      # 同邮箱重发间隔（秒）
MAX_ATTEMPTS = 5        # 验证码错误次数上限
LOCK_SECONDS = 600      # 锁定时长（秒）
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

# ── 限流参数（可通过环境变量覆盖，启动时读取一次） ──
_IP_SEND_INTERVAL = 30          # 同 IP 发送最小间隔（秒）
_IP_SEND_PER_MINUTE = 5         # 同 IP 每分钟上限
_IP_SEND_PER_HOUR = 30          # 同 IP 每小时上限
_GLOBAL_PER_HOUR = 200          # 全局每小时上限
_GLOBAL_PER_DAY = 1000          # 全局每天上限

def _load_rate_limits() -> None:
    """从环境变量加载限流参数（仅在 config 就绪后调用一次）。"""
    global _IP_SEND_INTERVAL, _IP_SEND_PER_MINUTE, _IP_SEND_PER_HOUR
    global _GLOBAL_PER_HOUR, _GLOBAL_PER_DAY
    try:
        c = get_config()
        _IP_SEND_INTERVAL = c.ip_send_interval
        _IP_SEND_PER_MINUTE = c.ip_send_per_minute
        _IP_SEND_PER_HOUR = c.ip_send_per_hour
        _GLOBAL_PER_HOUR = c.global_send_per_hour
        _GLOBAL_PER_DAY = c.global_send_per_day
    except Exception:
        pass

_rate_limits_loaded = False

# ── 内存限频/锁定：单进程场景足够（nginx 已做 IP 级限流） ──
_login_guard: dict[str, tuple[int, float]] = {}  # email -> (错误次数, 锁定截止)
_send_guard: dict[str, float] = {}               # email -> 最近发送时间
_ip_send: dict[str, list[float]] = {}            # IP -> [时间戳...]
_global_send: list[float] = []                   # 所有发送时间戳
_guard_lock = threading.Lock()


def _get_client_ip(request: Request) -> str:
    """提取客户端真实 IP（尊重 nginx X-Forwarded-For）。"""
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    if request.client:
        return request.client.host
    return "unknown"


def _prune_timestamps(timestamps: list[float], window: float) -> None:
    """清理超过 window 秒的过期时间戳（原地修改）。"""
    cutoff = time.time() - window
    while timestamps and timestamps[0] < cutoff:
        timestamps.pop(0)


def is_https(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    return "https" in request.headers.get("x-forwarded-proto", "").lower()


def request_code(email: str, request: Request) -> None:
    """校验邮箱格式与发送频率，生成验证码并发送。响应统一，防邮箱枚举。"""
    global _rate_limits_loaded
    if not _rate_limits_loaded:
        _load_rate_limits()
        _rate_limits_loaded = True

    email = email.strip().lower()
    if not EMAIL_RE.match(email):
        raise ValueError("邮箱格式非法")

    client_ip = _get_client_ip(request)
    now = time.time()

    with _guard_lock:
        # 1. 同邮箱 30 秒间隔
        last = _send_guard.get(email, 0)
        if now - last < SEND_INTERVAL:
            raise ValueError("发送过于频繁，请稍后再试")

        # 2. 同 IP 最近 N 秒内有发送记录
        ip_ts = _ip_send.setdefault(client_ip, [])
        if ip_ts and now - ip_ts[-1] < _IP_SEND_INTERVAL:
            raise ValueError("发送过于频繁，请稍后再试")

        # 3. 同 IP 每分钟上限（按 60 秒窗口统计，不能复用小时窗口的裁剪结果）
        ip_ts_minute = [t for t in ip_ts if now - t < 60]
        if len(ip_ts_minute) >= _IP_SEND_PER_MINUTE:
            raise ValueError("发送过于频繁，请稍后再试")

        # 4. 同 IP 每小时上限（清理 1 小时前的记录后统计）
        _prune_timestamps(ip_ts, 3600)
        if len(ip_ts) >= _IP_SEND_PER_HOUR:
            raise ValueError("发送过于频繁，请稍后再试")

        # 5. 全局每小时 / 每天上限
        _prune_timestamps(_global_send, 86400)
        hour_count = sum(1 for t in _global_send if now - t < 3600)
        if hour_count >= _GLOBAL_PER_HOUR:
            raise ValueError("系统发送量已达上限，请稍后再试")
        if len(_global_send) >= _GLOBAL_PER_DAY:
            raise ValueError("系统今日发送量已达上限，请稍后再试")

        # ── 通过所有检查，记录本次发送 ──
        _send_guard[email] = now
        ip_ts.append(now)
        _global_send.append(now)

    code = f"{secrets.randbelow(1_000_000):06d}"
    with DbSession(engine) as db:
        db.add(EmailCode(email=email, code=code, expires_at=utcnow() + CODE_TTL))
        db.commit()
    mailer.send_code(email, code)


def login(email: str, code: str) -> tuple[User, str]:
    """校验验证码；通过后删除已用验证码（防重放），自动建号并签发 session token。

    返回 (user, token)；cookie 由路由层设置。
    """
    email = email.strip().lower()
    now = time.time()
    with _guard_lock:
        attempts, locked_until = _login_guard.get(email, (0, 0))
        if now < locked_until:
            raise ValueError("尝试次数过多，请稍后再试")
    with DbSession(engine) as db:
        record = db.exec(
            select(EmailCode).where(EmailCode.email == email).order_by(EmailCode.created_at.desc())
        ).first()
        if record is None or record.code != code or record.expires_at < utcnow():
            _record_failure(email)
            raise ValueError("验证码错误或已过期")
        for c in db.exec(select(EmailCode).where(EmailCode.email == email)).all():
            db.delete(c)
        user = db.exec(select(User).where(User.email == email)).first()
        if user is not None and user.deleted_at is not None:
            # 遗留软删账号：自愈式物理清除，邮箱按「未注册」重新建号
            purge_user(db, user)
            user = None
        if user is None:
            user = User(email=email)
            db.add(user)
            db.flush()
        elif user.disabled:
            # 被禁用的账号拒绝登录
            db.rollback()
            raise ValueError("账号已被禁用，请联系管理员")
        # 命中管理员白名单则提升为 admin（幂等）
        from .config import get_config

        if email in get_config().admin_emails and not user.is_admin:
            user.is_admin = True
            db.add(user)
        token = secrets.token_urlsafe(32)
        db.add(SessionModel(user_id=user.id, token=token, expires_at=utcnow() + SESSION_TTL))
        db.commit()
        user_id = user.id
    with _guard_lock:
        _login_guard.pop(email, None)
    return _load_user(user_id), token


def logout(token: str | None) -> None:
    """删除 Session 记录；cookie 清理由路由层负责。"""
    if not token:
        return
    with DbSession(engine) as db:
        rec = db.exec(select(SessionModel).where(SessionModel.token == token)).first()
        if rec:
            db.delete(rec)
            db.commit()


def get_api_user(request: Request) -> User:
    """API 路由依赖：未登录返回 401。"""
    user = _resolve_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="未登录")
    return user


def get_admin_user(request: Request) -> User:
    """Admin 路由依赖：未登录 401，非 admin 403。"""
    user = _resolve_user(request)
    if user is None:
        raise HTTPException(status_code=401, detail="未登录")
    if not user.is_admin:
        raise HTTPException(status_code=403, detail="无管理员权限")
    return user


def _resolve_user(request: Request) -> User | None:
    token = request.cookies.get(COOKIE_NAME)
    if not token:
        return None
    with DbSession(engine) as db:
        rec = db.exec(select(SessionModel).where(SessionModel.token == token)).first()
        if rec is None or rec.expires_at < utcnow():
            if rec:
                db.delete(rec)
                db.commit()
            return None
        user = db.get(User, rec.user_id)
        # 被禁用或已（软）删除：立即失效其所有 session
        if user is None or user.disabled or user.deleted_at is not None:
            for s in db.exec(select(SessionModel).where(SessionModel.user_id == rec.user_id)).all():
                db.delete(s)
            db.commit()
            return None
        return user


def _load_user(user_id: int) -> User:
    with DbSession(engine) as db:
        user = db.get(User, user_id)
        db.expunge(user)
        return user


def _record_failure(email: str) -> None:
    with _guard_lock:
        attempts, locked_until = _login_guard.get(email, (0, 0))
        attempts += 1
        if attempts >= MAX_ATTEMPTS:
            _login_guard[email] = (0, time.time() + LOCK_SECONDS)
        else:
            _login_guard[email] = (attempts, locked_until)