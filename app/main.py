"""FastAPI 应用入口：注册路由、静态资源，启动时初始化数据库与清理。"""
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlparse

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.staticfiles import StaticFiles
from sqlmodel import Session as DbSession, select

from .config import get_config
from .db import Bookmark, EmailCode, ImportJob, engine, init_db, utcnow
from .routers import admin, api, pages

STATIC_DIR = Path(__file__).resolve().parent / "static"


class CachedStaticFiles(StaticFiles):
    """静态资源 24h 浏览器缓存；StaticFiles 自带 ETag/Last-Modified，过期后走轻量 304。"""

    def file_response(self, full_path, stat_result, scope, status_code=200):
        resp = super().file_response(full_path, stat_result, scope, status_code)
        resp.headers["Cache-Control"] = "public, max-age=86400"
        return resp


def _cleanup_expired_trash(db: DbSession) -> int:
    """清理超期与超量回收站，返回删除条数。幂等，可在任意 DbSession 中调用。"""
    from datetime import timedelta

    from .config import get_config

    deleted = 0
    # 超期：deleted_at 早于 retention 天数的彻底删除
    try:
        days = get_config().trash_retention_days
    except Exception:
        days = 30
    cutoff = utcnow() - timedelta(days=days)
    for bm in db.exec(select(Bookmark).where(Bookmark.deleted_at.is_not(None), Bookmark.deleted_at < cutoff)).all():
        db.delete(bm)
        deleted += 1
    # 超量：按用户 FIFO 裁剪至 TRASH_MAX_SIZE
    try:
        trash_max = get_config().trash_max_size
    except Exception:
        trash_max = 100
    from sqlalchemy import func as _func

    rows = db.exec(select(Bookmark.user_id).where(Bookmark.deleted_at.is_not(None)).distinct()).all()
    user_ids = [r[0] if isinstance(r, (tuple, list)) else r for r in rows]
    for uid in user_ids:
        cnt = db.exec(select(_func.count()).select_from(Bookmark).where(Bookmark.user_id == uid, Bookmark.deleted_at.is_not(None))).one()
        if cnt > trash_max:
            excess = cnt - trash_max
            oldest = db.exec(
                select(Bookmark).where(Bookmark.user_id == uid, Bookmark.deleted_at.is_not(None)).order_by(Bookmark.deleted_at.asc(), Bookmark.id.asc()).limit(excess)
            ).all()
            for o in oldest:
                db.delete(o)
                deleted += 1
    return deleted


def cleanup_startup() -> None:
    """启动清理：删除过期验证码；遗留 pending/processing 任务标记 failed；清理超期/超量回收站。"""
    with DbSession(engine) as db:
        for code in db.exec(select(EmailCode).where(EmailCode.expires_at < utcnow())).all():
            db.delete(code)
        for job in db.exec(select(ImportJob).where(ImportJob.status.in_(["pending", "processing"]))).all():
            job.status = "failed"
            job.finished_at = utcnow()
            db.add(job)
        _cleanup_expired_trash(db)
        db.commit()


def _trash_cleanup_loop(interval_sec: int = 3600) -> None:
    """后台周期性清理超期/超量回收站（每小时一次），异常自愈。"""
    import time

    while True:
        try:
            time.sleep(interval_sec)
            with DbSession(engine) as db:
                n = _cleanup_expired_trash(db)
                if n:
                    db.commit()
                else:
                    db.rollback()
        except Exception:
            # 后台任务不影响主进程，短暂退避后重试
            try:
                time.sleep(60)
            except Exception:
                break


def migrate_icons() -> None:
    """存量图标归一化：统一为本地代理端点（迁移旧 Google URL、去 www 前缀）。幂等，分批提交。"""
    from .importers import favicon_url

    BATCH = 200
    with DbSession(engine) as db:
        bookmarks = db.exec(select(Bookmark)).all()
        changed = 0
        for idx, b in enumerate(bookmarks, 1):
            icon = favicon_url(b.url) if b.url else None
            if b.icon != icon:
                b.icon = icon
                db.add(b)
                changed += 1
            if idx % BATCH == 0 and changed:
                db.commit()
        if changed:
            db.commit()


def _prefetch_default_favicons() -> None:
    """启动后台预取首页默认书签 favicon，未登录首页也能显示图标（daemon）。"""
    from .defaults import default_groups
    from .favicons import get_favicon

    for group in default_groups():
        for b in group["bookmarks"]:
            url = b["url"]
            if not url:
                continue
            from urllib.parse import urlparse

            host = urlparse(url).hostname
            if not host:
                continue
            try:
                get_favicon(host, allow_network=True)
            except Exception:
                continue


@asynccontextmanager
async def lifespan(app: FastAPI):
    get_config()
    init_db()
    cleanup_startup()
    migrate_icons()
    # 启动后台周期性回收站清理（daemon，不阻塞退出）
    import threading

    threading.Thread(target=_trash_cleanup_loop, daemon=True).start()
    # 后台预取默认书签 favicon（daemon），未登录首页即可显示图标
    threading.Thread(target=_prefetch_default_favicons, daemon=True).start()
    yield


app = FastAPI(title="清霜书签", lifespan=lifespan)
app.mount("/static", CachedStaticFiles(directory=str(STATIC_DIR)), name="static")
app.include_router(pages.router)
app.include_router(api.router)
app.include_router(admin.router)


@app.middleware("http")
async def https_forwarded(request: Request, call_next):
    """信任 nginx 反代的 x-forwarded-proto，修正 scheme（SEO canonical/og 与 sitemap 用 https）。"""
    proto = request.headers.get("x-forwarded-proto", "")
    if "https" in proto.lower():
        request.scope["scheme"] = "https"
    return await call_next(request)


@app.middleware("http")
async def csrf_protect(request: Request, call_next):
    """CSRF 防护：对状态变更请求校验 Origin/Referer 与 Host 同源。

    仅当请求携带 Origin/Referer 时校验；均缺失时放行以兼容 curl/测试客户端。
    """
    if request.method in ("POST", "PUT", "DELETE", "PATCH"):
        path = request.url.path
        if path.startswith("/api/") or path.startswith("/admin/api/") or path in ("/login", "/logout"):
            origin = request.headers.get("origin", "")
            referer = request.headers.get("referer", "")
            target = origin or referer
            if target:
                host = request.headers.get("host", "")
                parsed = urlparse(target)
                target_host = parsed.netloc or parsed.path  # Origin 为 scheme+host，Referer 含路径
                # 去除端口后比较，避免 45680 端口差异误判
                def _strip_port(h: str) -> str:
                    return h.split(":")[0].lower()
                if _strip_port(target_host) != _strip_port(host):
                    if path.startswith("/api/") or path.startswith("/admin/api/"):
                        return JSONResponse({"detail": "CSRF 校验失败"}, status_code=403)
                    from fastapi.responses import RedirectResponse

                    return RedirectResponse("/login", status_code=303)
    return await call_next(request)