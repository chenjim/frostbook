"""Admin 后台：管理全部用户账号（查看 / 禁用启用 / 物理删除）。仅 admin 可访问。"""
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.templating import Jinja2Templates
from sqlalchemy import func
from sqlmodel import Session as DbSession, select

from ..auth import get_admin_user
from ..db import Bookmark, Category, User, engine, purge_user

router = APIRouter(prefix="/admin")
templates = Jinja2Templates(directory=str(Path(__file__).resolve().parent.parent / "templates"))


def _users_with_stats(db: DbSession) -> list[dict]:
    """全部用户 + 书签/分类统计，按注册时间倒序。"""
    users = db.exec(select(User).order_by(User.created_at.desc(), User.id.desc())).all()
    bm = dict(
        db.exec(
            select(Bookmark.user_id, func.count()).group_by(Bookmark.user_id)
        ).all()
    )
    cat = dict(
        db.exec(
            select(Category.user_id, func.count()).group_by(Category.user_id)
        ).all()
    )
    return [
        {
            "id": u.id,
            "email": u.email,
            "created_at": u.created_at.isoformat() if u.created_at else None,
            "is_admin": u.is_admin,
            "disabled": u.disabled,
            "deleted_at": u.deleted_at.isoformat() if u.deleted_at else None,
            "bookmarks": bm.get(u.id, 0),
            "categories": cat.get(u.id, 0),
        }
        for u in users
    ]


@router.get("")
def admin_page(request: Request, admin: User = Depends(get_admin_user)):
    """后台页面：用户列表。非 admin 由依赖返回 403。"""
    with DbSession(engine) as db:
        users = _users_with_stats(db)
    return templates.TemplateResponse(
        request, "admin.html",
        {"user": admin.email, "is_admin": admin.is_admin, "users": users,
         "me_id": admin.id},
    )


@router.get("/api/users")
def list_users(admin: User = Depends(get_admin_user)):
    with DbSession(engine) as db:
        return {"users": _users_with_stats(db)}


@router.post("/api/users/{user_id}/toggle")
def toggle_user(user_id: int, admin: User = Depends(get_admin_user)):
    """禁用 / 启用切换；遗留软删用户不可启用；不可操作自己。"""
    if user_id == admin.id:
        raise HTTPException(400, "不能禁用自己的账号")
    with DbSession(engine) as db:
        user = db.get(User, user_id)
        if user is None:
            raise HTTPException(404, "用户不存在")
        if user.deleted_at is not None:
            raise HTTPException(400, "该账号已删除，不可恢复")
        user.disabled = not user.disabled
        db.add(user)
        db.commit()
        disabled = user.disabled
    return {"ok": True, "disabled": disabled}


@router.delete("/api/users/{user_id}")
def delete_user(user_id: int, admin: User = Depends(get_admin_user)):
    """物理删除：连书签/分类/导入任务/session/验证码一并清除，邮箱释放可重新注册。不可删除自己。"""
    if user_id == admin.id:
        raise HTTPException(400, "不能删除自己的账号")
    with DbSession(engine) as db:
        user = db.get(User, user_id)
        if user is None:
            raise HTTPException(404, "用户不存在")
        purge_user(db, user)
        db.commit()
    return {"ok": True}