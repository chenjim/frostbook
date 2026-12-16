"""API 路由：书签 CRUD、快速添加、导入/进度、导出。均需登录，未登录返回 401。"""
import threading
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel
from sqlalchemy import func
from sqlmodel import Session as DbSession, select

from .. import embeddings
from ..auth import COOKIE_NAME, get_api_user
from ..checker import get_broken, get_check, start_check
from ..config import get_config
from ..db import Bookmark, BookmarkEmbedding, Category, ImportJob, User, engine, purge_user, utcnow
from ..favicons import HOST_RE, PLACEHOLDER, content_type, get_favicon
from ..importers import (
    MAX_CATEGORY,
    MAX_IMPORT_BYTES,
    BookmarkItem,
    _favicon_host,
    _normalize_host,
    clean_items,
    export_html,
    export_json,
    favicon_url,
    parse_bookmarks,
    truncate_by_width,
)
from ..llm import (
    MAX_DESC,
    run_classify_job,
    run_describe_bookmark,
    run_describe_job,
    run_quick_complete,
    run_reorganize_job,
    session_id_for,
    suggest_categories,
)
from .pages import invalidate_dashboard

router = APIRouter(prefix="/api")


@router.get("/favicon/{host}")
def favicon(host: str, request: Request):
    """站点图标代理：分级回退 full→base，成功落盘本地缓存；未命中返回占位图。

    软鉴权：已登录用户触发外网抓取；未登录仅读缓存（未命中直接占位，零外网流量，
    杜绝刷流量放大），首页默认书签图标由登录用户访问/启动预取填充缓存。
    真实图标浏览器缓存 30 天（favicon 基本不变），占位图缓存 6h（给 24h 失败记忆后的重试留通道）。
    """
    from ..auth import _resolve_user

    host = _favicon_host(host)
    if not HOST_RE.match(host):
        raise HTTPException(400, "无效域名")
    allow_network = _resolve_user(request) is not None
    data = get_favicon(host, allow_network=allow_network)
    if data is None:
        return Response(content=PLACEHOLDER, media_type="image/svg+xml",
                        headers={"Cache-Control": "public, max-age=21600"})
    return Response(content=data, media_type=content_type(data),
                    headers={"Cache-Control": "public, max-age=2592000, immutable"})


def _validate_scheme(url: str) -> str:
    """URL 白名单：仅 http/https（前后端双重校验，防 javascript: 等 XSS）。"""
    url = url.strip()
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise HTTPException(400, "URL 仅支持 http/https")
    if len(url) > 2048:
        raise HTTPException(400, "URL 过长")
    return url


def _get_or_create_category(db: DbSession, user_id: int, name: str) -> Category:
    name = name.strip()
    if not name:
        raise HTTPException(400, "分类名不能为空")
    cat = db.exec(select(Category).where(Category.user_id == user_id, Category.name == name)).first()
    if cat is not None:
        return cat
    max_so = db.exec(
        select(func.max(Category.sort_order)).where(Category.user_id == user_id)
    ).one()
    next_so = 0 if max_so is None else max_so + 1
    cat = Category(user_id=user_id, name=name, sort_order=next_so)
    db.add(cat)
    try:
        db.flush()
    except Exception as e:
        # 并发同名创建触发 UniqueConstraint，回滚后复用已存在记录
        from sqlalchemy.exc import IntegrityError

        if isinstance(e, IntegrityError) or "UNIQUE constraint" in str(e):
            db.rollback()
            existing = db.exec(select(Category).where(Category.user_id == user_id, Category.name == name)).first()
            if existing is not None:
                return existing
        raise
    return cat


def _next_bookmark_sort(db: DbSession, user_id: int, category_id: int | None) -> int:
    if category_id is None:
        max_so = db.exec(
            select(func.max(Bookmark.sort_order)).where(
                Bookmark.user_id == user_id, Bookmark.category_id.is_(None), Bookmark.deleted_at.is_(None)
            )
        ).one()
    else:
        max_so = db.exec(
            select(func.max(Bookmark.sort_order)).where(
                Bookmark.user_id == user_id, Bookmark.category_id == category_id, Bookmark.deleted_at.is_(None)
            )
        ).one()
    return (max_so + 1) if max_so is not None else 0


def _reindex_bookmarks(db: DbSession, user_id: int, category_id: int | None, ordered_ids: list[int]) -> None:
    for idx, bid in enumerate(ordered_ids):
        bm = db.get(Bookmark, bid)
        if bm:
            bm.sort_order = idx
            db.add(bm)


def _ensure_bookmark_limit(db: DbSession, user_id: int, add: int = 1) -> None:
    """每用户上限 1000 条，仅统计未删除书签，超限 400。"""
    limit = get_config().max_bookmarks_per_user
    current = db.exec(select(func.count()).select_from(Bookmark).where(Bookmark.user_id == user_id, Bookmark.deleted_at.is_(None))).one()
    if current + add > limit:
        raise HTTPException(400, f"书签数量已达上限（{limit} 条），当前 {current} 条")


def _bookmark_full(db: DbSession, bm: Bookmark) -> dict:
    """新增/编辑接口的返回体：前端据此做局部 DOM 更新（不整页刷新）。"""
    cat_name = None
    if bm.category_id is not None:
        cat = db.get(Category, bm.category_id)
        cat_name = cat.name if cat else None
    return {"id": bm.id, "title": bm.title, "url": bm.url, "icon": bm.icon,
            "category_id": bm.category_id, "category": cat_name, "description": bm.description}


def _assert_no_running_job(db: DbSession, user_id: int) -> None:
    """防重：用户已有进行中后台任务（pending/processing）时拒绝再触发。

    重启残留任务已在启动时清理（db._fail_stale_jobs），此处命中的一定是真实在跑的任务。
    """
    running = db.exec(
        select(func.count())
        .select_from(ImportJob)
        .where(ImportJob.user_id == user_id, ImportJob.status.in_(["pending", "processing"]))
    ).one()
    if running:
        raise HTTPException(400, "已有后台任务进行中，请等它完成后再试")


@router.post("/bookmarks")
def create_bookmark(
    title: str = Form(""),
    url: str = Form(...),
    category: str = Form(""),
    description: str = Form(""),
    user: User = Depends(get_api_user),
):
    """新增书签（完整表单：标题、URL、分类、可选描述）。返回完整书签数据供前端局部更新。"""
    title = truncate_by_width(title.strip())
    url = _validate_scheme(url)
    category_name = category.strip()[:10]
    desc = description.strip()[:MAX_DESC]
    with DbSession(engine) as db:
        existing = db.exec(select(Bookmark).where(Bookmark.user_id == user.id, Bookmark.url == url)).first()
        if existing:
            if existing.deleted_at is not None:
                raise HTTPException(400, "该书签已在回收站，请先还原或彻底删除")
            raise HTTPException(400, "该书签已存在")
        _ensure_bookmark_limit(db, user.id, 1)
        category_id = _get_or_create_category(db, user.id, category_name).id if category_name else None
        bm = Bookmark(user_id=user.id, category_id=category_id, title=title or urlparse(url).hostname or url,
                      url=url, icon=favicon_url(url), description=desc or None,
                      sort_order=_next_bookmark_sort(db, user.id, category_id))
        db.add(bm)
        db.commit()
        data = _bookmark_full(db, bm)
        bm_id = bm.id
    invalidate_dashboard(user.id)
    if embeddings.enabled():
        # 后台补描述（meta 优先、LLM 兜底），完成后在 run_describe_bookmark 内链式重建向量
        threading.Thread(target=run_describe_bookmark, args=(bm_id,), daemon=True).start()
    return {"ok": True, "bookmark": data}


@router.post("/bookmarks/quick")
def quick_add(
    url: str = Form(...),
    user: User = Depends(get_api_user),
):
    """快速添加：仅 URL。立即落库（标题=域名，quick_status=pending），后台线程抓正文 + LLM 补全，秒回。"""
    url = _validate_scheme(url)
    with DbSession(engine) as db:
        existing = db.exec(select(Bookmark).where(Bookmark.user_id == user.id, Bookmark.url == url)).first()
        if existing:
            if existing.deleted_at is not None:
                raise HTTPException(400, "该书签已在回收站，请先还原或彻底删除")
            raise HTTPException(400, "该书签已存在")
        _ensure_bookmark_limit(db, user.id, 1)
        bm = Bookmark(user_id=user.id, title=urlparse(url).hostname or url,
                      url=url, icon=favicon_url(url), sort_order=_next_bookmark_sort(db, user.id, None),
                      quick_status="pending")
        db.add(bm)
        db.commit()
        db.refresh(bm)
        bm_id = bm.id
        data = _bookmark_full(db, bm)
    invalidate_dashboard(user.id)
    threading.Thread(target=run_quick_complete, args=(bm_id,), daemon=True).start()
    return {"ok": True, "pending": True, "bookmark": data}


@router.get("/bookmarks/{bookmark_id}/quick-status")
def quick_status(bookmark_id: int, user: User = Depends(get_api_user)):
    """快速添加补全状态：done=完成/无需补全（附最新书签数据），pending=补全中。不存在或已删除返回 404。"""
    with DbSession(engine) as db:
        bm = db.get(Bookmark, bookmark_id)
        if bm is None or bm.user_id != user.id or bm.deleted_at is not None:
            raise HTTPException(404, "书签不存在")
        pending = bm.quick_status == "pending"
        return {"status": "pending" if pending else "done",
                "bookmark": None if pending else _bookmark_full(db, bm)}


class CategoryOrderReq(BaseModel):
    order: list[int]


class BookmarkOrderReq(BaseModel):
    category_id: int | None = None
    order: list[int]


class BookmarkMoveReq(BaseModel):
    bookmark_id: int
    to_category_id: int | None = None
    to_index: int = 0


@router.put("/categories/order")
def reorder_categories(req: CategoryOrderReq, user: User = Depends(get_api_user)):
    """拖动重排分类（未分类不参与），order 为全量 category id 有序列表。"""
    with DbSession(engine) as db:
        cats = db.exec(select(Category).where(Category.user_id == user.id)).all()
        id_set = {c.id for c in cats}
        if set(req.order) != id_set:
            raise HTTPException(400, "分类 order 与现有分类不匹配")
        for idx, cid in enumerate(req.order):
            cat = db.get(Category, cid)
            if cat:
                cat.sort_order = idx
                db.add(cat)
        db.commit()
    invalidate_dashboard(user.id)
    return {"ok": True}


@router.put("/bookmarks/order")
def reorder_bookmarks(req: BookmarkOrderReq, user: User = Depends(get_api_user)):
    """同分组内重排书签，category_id=None 表示未分类。"""
    with DbSession(engine) as db:
        if req.category_id is not None:
            cat = db.get(Category, req.category_id)
            if cat is None or cat.user_id != user.id:
                raise HTTPException(404, "分类不存在")
        if req.category_id is None:
            cur = db.exec(select(Bookmark).where(Bookmark.user_id == user.id, Bookmark.category_id.is_(None), Bookmark.deleted_at.is_(None))).all()
        else:
            cur = db.exec(select(Bookmark).where(Bookmark.user_id == user.id, Bookmark.category_id == req.category_id, Bookmark.deleted_at.is_(None))).all()
        cur_ids = {b.id for b in cur}
        if set(req.order) != cur_ids:
            raise HTTPException(400, "书签 order 与该分组现有书签不匹配")
        _reindex_bookmarks(db, user.id, req.category_id, req.order)
        db.commit()
    invalidate_dashboard(user.id)
    return {"ok": True}


@router.put("/bookmarks/move")
def move_bookmark(req: BookmarkMoveReq, user: User = Depends(get_api_user)):
    """跨分组拖动书签（含组内移动），to_index 越界自动截断到末尾。"""
    with DbSession(engine) as db:
        bm = db.get(Bookmark, req.bookmark_id)
        if bm is None or bm.user_id != user.id or bm.deleted_at is not None:
            raise HTTPException(404, "书签不存在")
        to_cat = req.to_category_id
        if to_cat is not None:
            cat = db.get(Category, to_cat)
            if cat is None or cat.user_id != user.id:
                raise HTTPException(404, "目标分类不存在")
        from_cat = bm.category_id
        def _group_ids(cat_id: int | None) -> list[int]:
            if cat_id is None:
                rows = db.exec(
                    select(Bookmark).where(Bookmark.user_id == user.id, Bookmark.category_id.is_(None), Bookmark.deleted_at.is_(None)).order_by(Bookmark.sort_order, Bookmark.id)
                ).all()
            else:
                rows = db.exec(
                    select(Bookmark).where(Bookmark.user_id == user.id, Bookmark.category_id == cat_id, Bookmark.deleted_at.is_(None)).order_by(Bookmark.sort_order, Bookmark.id)
                ).all()
            return [r.id for r in rows]
        if from_cat == to_cat:
            ids = _group_ids(from_cat)
            if req.bookmark_id in ids:
                ids.remove(req.bookmark_id)
            idx = max(0, min(req.to_index, len(ids)))
            ids.insert(idx, req.bookmark_id)
            _reindex_bookmarks(db, user.id, to_cat, ids)
        else:
            old_ids = _group_ids(from_cat)
            if req.bookmark_id in old_ids:
                old_ids.remove(req.bookmark_id)
            _reindex_bookmarks(db, user.id, from_cat, old_ids)
            new_ids = _group_ids(to_cat)
            idx = max(0, min(req.to_index, len(new_ids)))
            new_ids.insert(idx, req.bookmark_id)
            bm.category_id = to_cat
            db.add(bm)
            db.flush()
            _reindex_bookmarks(db, user.id, to_cat, new_ids)
        db.commit()
    invalidate_dashboard(user.id)
    return {"ok": True}


@router.put("/bookmarks/{bookmark_id}")
def update_bookmark(
    bookmark_id: int,
    title: str = Form(""),
    url: str = Form(...),
    category: str = Form(""),
    description: str = Form(""),
    user: User = Depends(get_api_user),
):
    title = truncate_by_width(title.strip())
    url = _validate_scheme(url)
    category_name = category.strip()[:10]
    desc = description.strip()[:MAX_DESC]
    with DbSession(engine) as db:
        bm = db.get(Bookmark, bookmark_id)
        if bm is None or bm.user_id != user.id or bm.deleted_at is not None:
            raise HTTPException(404, "书签不存在")
        dup = db.exec(select(Bookmark).where(Bookmark.user_id == user.id, Bookmark.url == url)).first()
        if dup and dup.id != bm.id:
            if dup.deleted_at is not None:
                raise HTTPException(400, "该书签已在回收站，请先还原或彻底删除")
            raise HTTPException(400, "该书签已存在")
        new_cat_id = _get_or_create_category(db, user.id, category_name).id if category_name else None
        if new_cat_id != bm.category_id:
            bm.sort_order = _next_bookmark_sort(db, user.id, new_cat_id)
        bm.title = title or url
        if url != bm.url:
            # URL 变更后站点图标随之更新，避免卡片沿用旧站点的 favicon
            bm.icon = favicon_url(url)
        bm.url = url
        bm.category_id = new_cat_id
        # 描述随表单整体提交：留空即清除（与「手动编辑视为用户已确认」语义一致）
        bm.description = desc or None
        # 手动编辑视为用户已确认内容：清掉快速添加的 pending 标记，
        # 否则后台 LLM 补全会在之后覆盖用户刚填的标题/分类
        if bm.quick_status == "pending":
            bm.quick_status = None
        bm.updated_at = utcnow()
        db.add(bm)
        db.commit()
        data = _bookmark_full(db, bm)
    invalidate_dashboard(user.id)
    embeddings.schedule_embed_bookmark(bookmark_id)
    return {"ok": True, "bookmark": data}


@router.put("/categories/{category_id}")
def rename_category(category_id: int, name: str = Form(...), user: User = Depends(get_api_user)):
    """重命名分类：该分类下所有书签跟随，组名不与用户已有分类重复。"""
    name = name.strip()
    if not name:
        raise HTTPException(400, "分类名不能为空")
    if len(name) > MAX_CATEGORY:
        raise HTTPException(400, f"分类名过长（最多 {MAX_CATEGORY} 字）")
    with DbSession(engine) as db:
        cat = db.get(Category, category_id)
        if cat is None or cat.user_id != user.id:
            raise HTTPException(404, "分类不存在")
        dup = db.exec(select(Category).where(Category.user_id == user.id, Category.name == name)).first()
        if dup and dup.id != cat.id:
            raise HTTPException(400, "分类名已存在")
        cat.name = name
        db.add(cat)
        db.commit()
    invalidate_dashboard(user.id)
    return {"ok": True}


@router.delete("/account")
def delete_account(user: User = Depends(get_api_user)):
    """删除自己的账号：物理删除全部数据（书签/分类/导入任务/session/验证码），不可恢复；并清除 cookie。"""
    with DbSession(engine) as db:
        me = db.get(User, user.id)
        if me is None:
            raise HTTPException(404, "账号不存在")
        purge_user(db, me)
        db.commit()
    invalidate_dashboard(user.id)
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(COOKIE_NAME, path="/")
    return resp


@router.delete("/bookmarks")
def clear_bookmarks(user: User = Depends(get_api_user)):
    """清空当前用户的全部书签与分类（物理删除，含回收站），不可恢复。"""
    with DbSession(engine) as db:
        for emb in db.exec(select(BookmarkEmbedding).where(BookmarkEmbedding.user_id == user.id)).all():
            db.delete(emb)
        for bm in db.exec(select(Bookmark).where(Bookmark.user_id == user.id)).all():
            db.delete(bm)
        for cat in db.exec(select(Category).where(Category.user_id == user.id)).all():
            db.delete(cat)
        db.commit()
    invalidate_dashboard(user.id)
    return {"ok": True}


@router.delete("/bookmarks/{bookmark_id}")
def delete_bookmark(bookmark_id: int, user: User = Depends(get_api_user)):
    """软删：移入回收站（deleted_at 置为当前时间），30 天后自动彻底删除；回收站最多 100 条，满时 FIFO 删除最旧。"""
    with DbSession(engine) as db:
        bm = db.get(Bookmark, bookmark_id)
        if bm is None or bm.user_id != user.id or bm.deleted_at is not None:
            raise HTTPException(404, "书签不存在")
        # 回收站上限 100：满时先硬删最旧的
        try:
            trash_max = get_config().trash_max_size
        except Exception:
            trash_max = 100
        trash_count = db.exec(select(func.count()).select_from(Bookmark).where(Bookmark.user_id == user.id, Bookmark.deleted_at.is_not(None))).one()
        if trash_count >= trash_max:
            oldest = db.exec(
                select(Bookmark).where(Bookmark.user_id == user.id, Bookmark.deleted_at.is_not(None)).order_by(Bookmark.deleted_at.asc(), Bookmark.id.asc()).limit(trash_count - trash_max + 1)
            ).all()
            for o in oldest:
                db.delete(o)
            db.flush()
        cat_id = bm.category_id
        bm.deleted_at = utcnow()
        db.add(bm)
        db.flush()
        # 语义向量随行删除：回收站中的书签不参与语义搜索
        emb = db.exec(select(BookmarkEmbedding).where(BookmarkEmbedding.bookmark_id == bookmark_id)).first()
        if emb:
            db.delete(emb)
        # 软删后重排原组，保证 sort_order 连续（仅统计未删除）
        if cat_id is None:
            remain = db.exec(
                select(Bookmark).where(Bookmark.user_id == user.id, Bookmark.category_id.is_(None), Bookmark.deleted_at.is_(None)).order_by(Bookmark.sort_order, Bookmark.id)
            ).all()
        else:
            remain = db.exec(
                select(Bookmark).where(Bookmark.user_id == user.id, Bookmark.category_id == cat_id, Bookmark.deleted_at.is_(None)).order_by(Bookmark.sort_order, Bookmark.id)
            ).all()
        for idx, r in enumerate(remain):
            r.sort_order = idx
            db.add(r)
        db.commit()
    invalidate_dashboard(user.id)
    return {"ok": True}


@router.post("/import")
async def import_bookmarks(file: UploadFile = File(...), user: User = Depends(get_api_user)):
    """上传书签文件（HTML/JSON），落库后启动后台分类；单文件 ≤ 1MB，超限 413；每用户上限 1000 条。"""
    content = await file.read()
    if len(content) > MAX_IMPORT_BYTES:
        raise HTTPException(413, "文件超过 1MB 限制")
    items = clean_items(parse_bookmarks(content))
    new_count = 0
    job_id: int | None = None
    with DbSession(engine) as db:
        # 去重后若仍超限则截断，仅入库剩余配额（回收站不计入配额）
        current = db.exec(select(func.count()).select_from(Bookmark).where(Bookmark.user_id == user.id, Bookmark.deleted_at.is_(None))).one()
        limit = get_config().max_bookmarks_per_user
        remaining = limit - current
        if remaining <= 0 and items:
            raise HTTPException(400, f"书签数量已达上限（{limit} 条），当前 {current} 条")
        # 预计算各分类的下一 sort_order，避免同批内重复
        next_sort_cache: dict[int | None, int] = {}
        def _next_cached(cat_id: int | None) -> int:
            if cat_id not in next_sort_cache:
                next_sort_cache[cat_id] = _next_bookmark_sort(db, user.id, cat_id)
            val = next_sort_cache[cat_id]
            next_sort_cache[cat_id] = val + 1
            return val
        for it in items:
            if new_count >= remaining:
                break
            exists = db.exec(select(Bookmark).where(Bookmark.user_id == user.id, Bookmark.url == it.url)).first()
            if exists:
                continue
            category_id = None
            if it.category:
                category_id = _get_or_create_category(db, user.id, it.category).id
            db.add(Bookmark(user_id=user.id, category_id=category_id, title=it.title or urlparse(it.url).hostname or it.url,
                            url=it.url, icon=favicon_url(it.url), sort_order=_next_cached(category_id)))
            new_count += 1
        if new_count:
            job = ImportJob(user_id=user.id, total=new_count)
            db.add(job)
            db.commit()
            db.refresh(job)
            job_id = job.id
        else:
            db.commit()
    invalidate_dashboard(user.id)
    if job_id:
        threading.Thread(target=run_classify_job, args=(job_id,), daemon=True).start()
    return {"ok": True, "new": new_count, "job_id": job_id}


@router.get("/import/jobs/{job_id}")
def import_job(job_id: int, user: User = Depends(get_api_user)):
    with DbSession(engine) as db:
        job = db.get(ImportJob, job_id)
        if job is None or job.user_id != user.id:
            raise HTTPException(404, "任务不存在")
        return {"status": job.status, "total": job.total, "processed": job.processed}


# ── 自动整理（全量重分类）──


@router.post("/reorganize/suggest")
def suggest_reorganize(user: User = Depends(get_api_user)):
    """推荐分类方案（保留现有 + LLM 推荐新分类）。"""
    with DbSession(engine) as db:
        existing = [
            c.name
            for c in db.exec(
                select(Category).where(Category.user_id == user.id).order_by(Category.sort_order, Category.id)
            ).all()
        ]
        bookmarks = db.exec(
            select(Bookmark).where(Bookmark.user_id == user.id, Bookmark.deleted_at.is_(None))
        ).all()
        total = len(bookmarks)
        if total == 0:
            return {"existing": existing, "suggested": [], "total_bookmarks": 0}
        titles = [b.title for b in bookmarks]
    suggested = suggest_categories(titles, existing, session_id_for(user.email))
    return {"existing": existing, "suggested": suggested, "total_bookmarks": total}


class ReorganizeReq(BaseModel):
    categories: list[str]


@router.post("/reorganize/start")
def start_reorganize(req: ReorganizeReq, user: User = Depends(get_api_user)):
    """启动全量重分类：清空现有分类 + 按用户方案重新归类。"""
    if not req.categories:
        raise HTTPException(400, "分类列表不能为空")
    if len(req.categories) > 20:
        raise HTTPException(400, "分类数量不能超过 20 个")
    # 去重 + 截断
    categories = []
    seen = set()
    for name in req.categories:
        name = name.strip()[:MAX_CATEGORY]
        if name and name not in seen:
            categories.append(name)
            seen.add(name)
    if not categories:
        raise HTTPException(400, "有效分类不能为空")
    with DbSession(engine) as db:
        total = db.exec(
            select(func.count()).select_from(Bookmark).where(
                Bookmark.user_id == user.id, Bookmark.deleted_at.is_(None)
            )
        ).one()
        if total == 0:
            raise HTTPException(400, "没有书签可以整理")
        _assert_no_running_job(db, user.id)
        job = ImportJob(user_id=user.id, total=total, status="pending", job_type="reorganize")
        db.add(job)
        db.commit()
        db.refresh(job)
        job_id = job.id
    invalidate_dashboard(user.id)
    threading.Thread(target=run_reorganize_job, args=(job_id, categories), daemon=True).start()
    return {"ok": True, "job_id": job_id}


# ── 语义搜索（embedding 向量 + 本地余弦）──


class SemanticSearchReq(BaseModel):
    q: str
    limit: int = 20


@router.post("/bookmarks/describe")
def start_describe(user: User = Depends(get_api_user)):
    """启动补描述后台任务（为缺描述的书签生成一句话描述，供 AI 搜索）；不缺描述时不起任务。"""
    with DbSession(engine) as db:
        total = db.exec(
            select(func.count())
            .select_from(Bookmark)
            .where(
                Bookmark.user_id == user.id,
                Bookmark.deleted_at.is_(None),
                (Bookmark.description.is_(None)) | (Bookmark.description == ""),
            )
        ).one()
        if total == 0:
            return {"ok": True, "job_id": None, "message": "描述已齐全"}
        _assert_no_running_job(db, user.id)
    job = ImportJob(user_id=user.id, total=total, status="pending", job_type="describe")
    with DbSession(engine) as db:
        db.add(job)
        db.commit()
        db.refresh(job)
        job_id = job.id
    threading.Thread(target=run_describe_job, args=(job_id,), daemon=True).start()
    return {"ok": True, "job_id": job_id}


@router.post("/search/semantic")
def semantic_search(req: SemanticSearchReq, user: User = Depends(get_api_user)):
    """AI 语义搜索：query 向量化后与本人书签向量算余弦，按相似度倒序返回。

    unindexed 为未向量化的书签数，undescribed 为缺描述的书签数，前端据此提示建索引/补描述。
    """
    if not embeddings.enabled():
        raise HTTPException(400, "语义搜索未启用")
    q = req.q.strip()
    if not q:
        raise HTTPException(400, "搜索词不能为空")
    try:
        results = embeddings.semantic_search(user.id, q, req.limit)
    except Exception:
        raise HTTPException(502, "语义搜索失败，请稍后重试")
    with DbSession(engine) as db:
        cat_ids = {b.category_id for b, _ in results if b.category_id}
        cats = db.exec(select(Category).where(Category.id.in_(cat_ids))).all() if cat_ids else []
        name_by_id = {c.id: c.name for c in cats}
        undescribed = db.exec(
            select(func.count())
            .select_from(Bookmark)
            .where(
                Bookmark.user_id == user.id,
                Bookmark.deleted_at.is_(None),
                (Bookmark.description.is_(None)) | (Bookmark.description == ""),
            )
        ).one()
    total, indexed = embeddings.index_stats(user.id)
    return {
        "results": [
            {"id": b.id, "title": b.title, "url": b.url, "icon": b.icon,
             "description": b.description or "",
             "category": name_by_id.get(b.category_id) or "", "score": round(s, 4)}
            for b, s in results
        ],
        "unindexed": max(0, total - indexed),
        "undescribed": undescribed,
    }


@router.post("/embeddings/reindex")
def reindex_embeddings(user: User = Depends(get_api_user)):
    """启动语义索引后台任务（补建/重建缺失或过期的向量）；已全部索引时不起任务。"""
    if not embeddings.enabled():
        raise HTTPException(400, "语义搜索未启用")
    total, indexed = embeddings.index_stats(user.id)
    if total == 0:
        raise HTTPException(400, "没有书签可以索引")
    if total == indexed:
        return {"ok": True, "job_id": None, "message": "已全部索引"}
    with DbSession(engine) as db:
        _assert_no_running_job(db, user.id)
    job = ImportJob(user_id=user.id, total=total, status="pending", job_type="embed")
    with DbSession(engine) as db:
        db.add(job)
        db.commit()
        db.refresh(job)
        job_id = job.id
    threading.Thread(target=embeddings.run_embed_job, args=(job_id,), daemon=True).start()
    return {"ok": True, "job_id": job_id}


@router.get("/export")
def export(user: User = Depends(get_api_user), format: str = "html"):
    """导出当前用户全部书签（含分类），回收站不导出。html(Netscape) / json，默认 html。"""
    if format not in ("html", "json"):
        raise HTTPException(400, "format 仅支持 html / json")
    with DbSession(engine) as db:
        bookmarks = db.exec(select(Bookmark).where(Bookmark.user_id == user.id, Bookmark.deleted_at.is_(None))).all()
        cat_ids = {b.category_id for b in bookmarks if b.category_id}
        cats = db.exec(select(Category).where(Category.id.in_(cat_ids))).all() if cat_ids else []
        name_by_id = {c.id: c.name for c in cats}
    items = [
        BookmarkItem(title=b.title, url=b.url, category=name_by_id.get(b.category_id),
                     icon=b.icon)
        for b in bookmarks
    ]
    if format == "html":
        body, media, ext = export_html(items), "text/html", "html"
    else:
        body, media, ext = export_json(items), "application/json", "json"
    date = datetime.now().strftime("%Y%m%d")
    filename = f"bookmarks_{date}.{ext}"
    return Response(
        content=body,
        media_type=media,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ── 死链检测 ──
# 后端代理扫描：并发 HEAD/GET 探测（SSRF 前置校验，内网自动跳过），结果存于内存任务状态

@router.post("/check")
def start_link_check(user: User = Depends(get_api_user)):
    """启动死链扫描（扫描当前用户全部未删除书签）；已有任务进行中返回 400。"""
    if not start_check(user.id):
        raise HTTPException(400, "扫描已在进行中，请稍候")
    return {"ok": True}


@router.get("/check")
def link_check_status(user: User = Depends(get_api_user)):
    """扫描进度快照：{status, total, processed, broken_count, skipped}。"""
    return get_check(user.id)


@router.get("/check/broken")
def link_check_broken(user: User = Depends(get_api_user)):
    """失效书签列表（仅当前用户，含分类名与状态 token）。"""
    return {"items": get_broken(user.id)}


# ── 回收站 ──
# 注意：字面量路由需置于参数路由之前，避免 /trash/{id} 误匹配

@router.get("/trash")
def list_trash(user: User = Depends(get_api_user)):
    """回收站列表（30 天内删除的书签），按删除时间倒序。"""
    with DbSession(engine) as db:
        rows = db.exec(
            select(Bookmark).where(Bookmark.user_id == user.id, Bookmark.deleted_at.is_not(None)).order_by(Bookmark.deleted_at.desc())
        ).all()
        cat_ids = {r.category_id for r in rows if r.category_id}
        cats = db.exec(select(Category).where(Category.id.in_(cat_ids))).all() if cat_ids else []
        name_by_id = {c.id: c.name for c in cats}
        return {
            "items": [
                {"id": r.id, "title": r.title, "url": r.url, "icon": r.icon,
                 "category": name_by_id.get(r.category_id) or "",
                 "deleted_at": r.deleted_at.isoformat() if r.deleted_at else None}
                for r in rows
            ]
        }


@router.post("/trash/restore_all")
def restore_all_trash(user: User = Depends(get_api_user)):
    """一键还原回收站全部（受配额与 URL 冲突限制，冲突的跳过）。"""
    restored = 0
    skipped = 0
    with DbSession(engine) as db:
        rows = db.exec(
            select(Bookmark).where(Bookmark.user_id == user.id, Bookmark.deleted_at.is_not(None)).order_by(Bookmark.deleted_at)
        ).all()
        for bm in rows:
            # 配额检查
            current = db.exec(select(func.count()).select_from(Bookmark).where(Bookmark.user_id == user.id, Bookmark.deleted_at.is_(None))).one()
            if current >= get_config().max_bookmarks_per_user:
                skipped += 1
                continue
            dup = db.exec(select(Bookmark).where(Bookmark.user_id == user.id, Bookmark.url == bm.url, Bookmark.deleted_at.is_(None))).first()
            if dup:
                skipped += 1
                continue
            if bm.category_id is not None:
                cat = db.get(Category, bm.category_id)
                if cat is None or cat.user_id != user.id:
                    bm.category_id = None
            bm.deleted_at = None
            bm.sort_order = _next_bookmark_sort(db, user.id, bm.category_id)
            bm.updated_at = utcnow()
            db.add(bm)
            restored += 1
        db.commit()
    if restored:
        invalidate_dashboard(user.id)
        # 链式 embed 任务批量重建被还原书签的向量（未启用时跳过；失败不影响还原结果）
        if embeddings.enabled():
            try:
                with DbSession(engine) as db:
                    ej = ImportJob(user_id=user.id, status="pending", job_type="embed")
                    db.add(ej)
                    db.commit()
                    db.refresh(ej)
                    ej_id = ej.id
                threading.Thread(target=embeddings.run_embed_job, args=(ej_id,), daemon=True).start()
            except Exception:
                pass  # 重建失败可稍后通过「建索引」按钮手动补
    return {"ok": True, "restored": restored, "skipped": skipped}


@router.post("/trash/clear")
def clear_trash(user: User = Depends(get_api_user)):
    """一键清空回收站（彻底删除全部）。"""
    with DbSession(engine) as db:
        rows = db.exec(select(Bookmark).where(Bookmark.user_id == user.id, Bookmark.deleted_at.is_not(None))).all()
        for r in rows:
            db.delete(r)
        db.commit()
    if rows:
        invalidate_dashboard(user.id)
    return {"ok": True, "cleared": len(rows)}


@router.post("/trash/{bookmark_id}/restore")
def restore_trash(bookmark_id: int, user: User = Depends(get_api_user)):
    """还原单条回收站书签到原分类末尾。"""
    with DbSession(engine) as db:
        bm = db.get(Bookmark, bookmark_id)
        if bm is None or bm.user_id != user.id or bm.deleted_at is None:
            raise HTTPException(404, "回收站中未找到该书签")
        # 配额检查（仅统计未删除）
        _ensure_bookmark_limit(db, user.id, 1)
        # URL 冲突检查（已有未删除同 URL）
        dup = db.exec(select(Bookmark).where(Bookmark.user_id == user.id, Bookmark.url == bm.url, Bookmark.deleted_at.is_(None))).first()
        if dup:
            raise HTTPException(400, "已存在相同 URL 的书签，无法还原")
        # 若原分类已被删除，则回到未分类
        if bm.category_id is not None:
            cat = db.get(Category, bm.category_id)
            if cat is None or cat.user_id != user.id:
                bm.category_id = None
        bm.deleted_at = None
        bm.sort_order = _next_bookmark_sort(db, user.id, bm.category_id)
        bm.updated_at = utcnow()
        db.add(bm)
        db.commit()
    invalidate_dashboard(user.id)
    # 向量行随软删被移除，还原后重建语义向量（未启用时内部直接跳过）
    embeddings.schedule_embed_bookmark(bookmark_id)
    return {"ok": True}


@router.delete("/trash/{bookmark_id}")
def delete_trash_permanent(bookmark_id: int, user: User = Depends(get_api_user)):
    """彻底删除回收站中的单条书签。"""
    with DbSession(engine) as db:
        bm = db.get(Bookmark, bookmark_id)
        if bm is None or bm.user_id != user.id or bm.deleted_at is None:
            raise HTTPException(404, "回收站中未找到该书签")
        db.delete(bm)
        db.commit()
    invalidate_dashboard(user.id)
    return {"ok": True}