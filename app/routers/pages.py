"""页面路由：首页 / 登录 / 登出 / 导航页。"""
from datetime import date
from pathlib import Path
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlmodel import Session as DbSession, select

from ..auth import COOKIE_NAME, SESSION_COOKIE_MAX_AGE, is_https, login, logout, request_code
from ..cache import cache
from ..config import get_config
from ..db import Bookmark, Category, ImportJob, User, engine
from .. import defaults, embeddings

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent.parent / "templates"))


def _login_redirect(email: str = "", step: str = "1", error: str = "", notice: str = "") -> RedirectResponse:
    params = {k: v for k, v in {"email": email, "step": step, "error": error, "notice": notice}.items() if v}
    return RedirectResponse("/login?" + urlencode(params), status_code=303)


@router.get("/robots.txt", include_in_schema=False)
def robots():
    return PlainTextResponse(
        "User-agent: *\nAllow: /\nAllow: /login\nAllow: /about\nDisallow: /api/\nSitemap: /sitemap.xml\n",
        media_type="text/plain",
    )


@router.get("/sitemap.xml", include_in_schema=False)
def sitemap(request: Request):
    base = str(request.base_url).rstrip("/")
    lastmod = date.today().isoformat()
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>{base}/</loc><lastmod>{lastmod}</lastmod><priority>1.0</priority></url>
  <url><loc>{base}/about</loc><lastmod>{lastmod}</lastmod><priority>0.8</priority></url>
  <url><loc>{base}/login</loc><lastmod>{lastmod}</lastmod><priority>0.8</priority></url>
</urlset>"""
    return Response(content=xml, media_type="application/xml")


@router.get("/")
def index(request: Request):
    from ..auth import _resolve_user

    user = _resolve_user(request)
    if user:
        # 已登录：首页即个人导航页
        return templates.TemplateResponse(
            request, "index.html",
            {"user": user.email, "is_admin": user.is_admin, "notice": get_config().notice, "default": False,
             "embedding_enabled": embeddings.enabled(), **dashboard_data(user)},
        )
    # 未登录：展示系统默认书签（只读），提示登录导入管理自己的书签
    return templates.TemplateResponse(
        request, "index.html",
        {"user": None, "notice": get_config().notice, "default": True, "embedding_enabled": False,
         "default_title": defaults.DEFAULT_TITLE, "default_description": defaults.DEFAULT_DESCRIPTION,
         "default_keywords": defaults.DEFAULT_KEYWORDS, "default_og_title": defaults.DEFAULT_OG_TITLE,
         "default_og_description": defaults.DEFAULT_OG_DESCRIPTION,
         "groups": defaults.default_groups(), "uncategorized": [],
         "categories": defaults.default_categories(), "job": None},
    )


@router.get("/about")
def about(request: Request):
    from ..auth import _resolve_user

    user = _resolve_user(request)
    return templates.TemplateResponse(
        request, "about.html", {"user": user.email if user else None, "is_admin": user.is_admin if user else False}
    )


@router.get("/login")
def login_page(request: Request):
    return templates.TemplateResponse(
        request, "login.html",
        {"email": request.query_params.get("email", ""), "step": request.query_params.get("step", "1"),
         "error": request.query_params.get("error", ""), "notice": request.query_params.get("notice", "")},
    )


@router.post("/login")
async def login_submit(request: Request):
    form = await request.form()
    # AJAX（登录页 JS 用 X-Requested-With 标记）返回 JSON，否则走重定向
    is_ajax = request.headers.get("x-requested-with", "").lower() == "xmlhttprequest"
    email = form.get("email", "").strip()
    action = form.get("action", "")
    if action == "send_code":
        try:
            request_code(email, request)
            return {"ok": True} if is_ajax else _login_redirect(email=email, step="2", notice="验证码已发送")
        except ValueError as exc:
            return {"ok": False, "error": str(exc)} if is_ajax else _login_redirect(email=email, error=str(exc))
    try:
        user, token = login(email, form.get("code", "").strip())
    except ValueError as exc:
        return {"ok": False, "error": str(exc)} if is_ajax else _login_redirect(email=email, error=str(exc))
    response = JSONResponse({"ok": True}) if is_ajax else RedirectResponse("/", status_code=303)
    response.set_cookie(COOKIE_NAME, token, max_age=SESSION_COOKIE_MAX_AGE, httponly=True, samesite="lax", secure=is_https(request), path="/")
    return response


@router.post("/logout")
def logout_submit(request: Request):
    logout(request.cookies.get(COOKIE_NAME))
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(COOKIE_NAME, path="/")
    return response


def dashboard_data(user: User) -> dict:
    """导航页数据（分组 + 未分类 + 导入进度），按用户缓存 60s；分组/书签均按 sort_order 排序。回收站不计入。"""
    key = f"dashboard:{user.id}"
    cached = cache.get(key)
    if cached is not None:
        return cached
    with DbSession(engine) as db:
        categories = db.exec(
            select(Category).where(Category.user_id == user.id).order_by(Category.sort_order, Category.id)
        ).all()
        bookmarks = db.exec(
            select(Bookmark).where(Bookmark.user_id == user.id, Bookmark.deleted_at.is_(None)).order_by(Bookmark.category_id, Bookmark.sort_order, Bookmark.id)
        ).all()
        name_by_id = {c.id: c.name for c in categories}
        order_by_name = {c.name: c.sort_order for c in categories}
        grouped: dict[str, dict] = {}
        for b in bookmarks:
            cat_name = name_by_id.get(b.category_id) if b.category_id else None
            g = grouped.setdefault(cat_name or "", {"id": b.category_id, "bookmarks": []})
            g["bookmarks"].append({**_bookmark_dict(b), "_so": b.sort_order})
        # 组内按 sort_order 重排（防止全局排序交叉）
        for g in grouped.values():
            g["bookmarks"].sort(key=lambda x: x.get("_so", 0))
            for bm in g["bookmarks"]:
                bm.pop("_so", None)
        job = db.exec(
            select(ImportJob)
            .where(ImportJob.user_id == user.id, ImportJob.status.in_(["pending", "processing", "done", "failed"]))
            .order_by(ImportJob.created_at.desc())
        ).first()
    # 分组按 category.sort_order 排序，未分类置底
    groups = [{"name": k, "id": v["id"], "bookmarks": v["bookmarks"]} for k, v in grouped.items() if k]
    groups.sort(key=lambda g: order_by_name.get(g["name"], 9999))
    data = {
        "groups": groups,
        "uncategorized": grouped.get("", {}).get("bookmarks", []),
        "categories": [c.name for c in categories],
        "job": {"id": job.id, "status": job.status, "total": job.total, "processed": job.processed, "job_type": job.job_type} if job else None,
    }
    cache.set(key, data)
    return data


def invalidate_dashboard(user_id: int) -> None:
    cache.invalidate(f"dashboard:{user_id}")


def _bookmark_dict(b: Bookmark) -> dict:
    return {"id": b.id, "title": b.title, "url": b.url, "icon": b.icon, "description": b.description}