"""SQLModel 数据模型与数据库引擎。"""
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from sqlalchemy import Column, LargeBinary, UniqueConstraint, event
from sqlmodel import Field, SQLModel, create_engine

from .config import get_config

PROD_DB = Path(__file__).resolve().parent.parent / "data" / "bookmarks.db"


def _is_prod_path(path: str | Path) -> bool:
    try:
        return Path(path).resolve() == PROD_DB.resolve()
    except Exception:
        return False


def _guard_production(op: str, target: str | Path) -> None:
    """硬拦截对生产库的破坏性操作。"""
    if _is_prod_path(target) and os.environ.get("ALLOW_PROD_RESET") != "1":
        raise RuntimeError(
            f"拒绝在生产库 {target} 上执行 {op}：已拦截（需显式 ALLOW_PROD_RESET=1 且使用临时库）"
        )


# 拦截 SQLModel.metadata.drop_all 直接调用生产库（pytest 场景除外）
_orig_drop_all = SQLModel.metadata.drop_all


def _guarded_drop_all(*args, **kwargs):
    # args[0] 可能是 engine
    bind = kwargs.get("bind") or (args[0] if args else None)
    try:
        url = str(getattr(bind, "url", "") or getattr(engine, "url", ""))
    except Exception:
        url = ""
    if "bookmarks.db" in url and "test.db" not in url and os.environ.get("ALLOW_PROD_RESET") != "1":
        raise RuntimeError("拒绝在生产库上执行 drop_all：已拦截（测试请走 tests/conftest.py 临时库）")
    return _orig_drop_all(*args, **kwargs)


SQLModel.metadata.drop_all = _guarded_drop_all  # type: ignore


def utcnow() -> datetime:
    """UTC 时间（带时区信息，SQLModel 0.0.47+ 要求）。"""
    return datetime.now(timezone.utc)


class User(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    email: str = Field(unique=True, index=True)
    created_at: datetime = Field(default_factory=utcnow)
    is_admin: bool = Field(default=False)
    disabled: bool = Field(default=False)
    deleted_at: Optional[datetime] = Field(default=None, index=True)


class Session(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id", ondelete="CASCADE", index=True)
    token: str = Field(unique=True, index=True)
    created_at: datetime = Field(default_factory=utcnow)
    expires_at: datetime


class EmailCode(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    email: str = Field(index=True)
    code: str
    expires_at: datetime
    created_at: datetime = Field(default_factory=utcnow)


class Category(SQLModel, table=True):
    __table_args__ = (UniqueConstraint("user_id", "name"),)

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id", ondelete="CASCADE", index=True)
    name: str
    sort_order: int = Field(default=0, index=True)


class Bookmark(SQLModel, table=True):
    __table_args__ = (UniqueConstraint("user_id", "url"),)

    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id", ondelete="CASCADE", index=True)
    category_id: Optional[int] = Field(default=None, foreign_key="category.id", ondelete="SET NULL", index=True)
    title: str
    url: str
    icon: Optional[str] = None
    description: Optional[str] = None
    sort_order: int = Field(default=0, index=True)
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)
    deleted_at: Optional[datetime] = Field(default=None, index=True)
    # 快速添加 LLM 补全状态：'pending'=补全中，None=完成/未启用（供前端轮询，非业务字段）
    quick_status: Optional[str] = None


class BookmarkEmbedding(SQLModel, table=True):
    """书签语义向量：与 bookmark 一对一，书签硬删时级联清理；软删（回收站）时由 API 显式删除行。"""

    id: Optional[int] = Field(default=None, primary_key=True)
    bookmark_id: int = Field(unique=True, foreign_key="bookmark.id", ondelete="CASCADE", index=True)
    user_id: int = Field(foreign_key="user.id", ondelete="CASCADE", index=True)
    model: str  # 生成向量的模型名；与当前配置不一致视为过期，重新嵌入
    dim: int  # 向量维度
    text_hash: str  # 嵌入文本（标题+URL+描述）的 SHA1，内容变化即过期
    vector: bytes = Field(sa_column=Column(LargeBinary))  # float32 小端打包


class ImportJob(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    user_id: int = Field(foreign_key="user.id", ondelete="CASCADE", index=True)
    status: str = "pending"  # pending / processing / done / failed
    job_type: str = Field(default="import")  # import / reorganize（前端据此区分文案）
    total: int = 0
    processed: int = 0
    created_at: datetime = Field(default_factory=utcnow)
    finished_at: Optional[datetime] = None


def purge_user(db, user: User) -> None:
    """物理删除用户及其全部数据（书签/语义向量/分类/导入任务/会话/该邮箱验证码），不可恢复。

    显式逐表删除而非依赖 ON DELETE CASCADE，避免受 PRAGMA/DDL 影响，也便于测试断言。
    """
    from sqlmodel import select

    uid = user.id
    for emb in db.exec(select(BookmarkEmbedding).where(BookmarkEmbedding.user_id == uid)).all():
        db.delete(emb)
    for bm in db.exec(select(Bookmark).where(Bookmark.user_id == uid)).all():
        db.delete(bm)
    for cat in db.exec(select(Category).where(Category.user_id == uid)).all():
        db.delete(cat)
    for job in db.exec(select(ImportJob).where(ImportJob.user_id == uid)).all():
        db.delete(job)
    for sess in db.exec(select(Session).where(Session.user_id == uid)).all():
        db.delete(sess)
    for code in db.exec(select(EmailCode).where(EmailCode.email == user.email)).all():
        db.delete(code)
    db.delete(user)
    db.flush()


def _get_db_path() -> str:
    from pathlib import Path

    try:
        path = get_config().db_path
    except RuntimeError:
        # 导入时环境变量尚未就绪（如测试前），回退到默认路径
        path = str(Path(__file__).resolve().parent.parent / "data" / "bookmarks.db")
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    return path


def create_engine_for(db_path: str | None = None):
    """创建引擎；SQLite 关闭跨线程检查（后台分类线程使用），并启用外键级联。"""
    engine = create_engine(
        f"sqlite:///{db_path or _get_db_path()}",
        connect_args={"check_same_thread": False},
    )

    @event.listens_for(engine, "connect")
    def _set_pragma(dbapi_conn, _):
        cursor = dbapi_conn.cursor()
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.close()

    return engine


engine = create_engine_for()


def get_engine():
    """获取当前引擎（懒加载兼容）。"""
    return engine


def _migrate_sort_order() -> None:
    """存量库迁移：为 Category/Bookmark 新增 sort_order 列并回填。幂等。"""
    from sqlalchemy import text

    with engine.connect() as conn:
        for table, col in [("category", "sort_order"), ("bookmark", "sort_order")]:
            cols = [r[1] for r in conn.execute(text(f"PRAGMA table_info({table})")).fetchall()]
            if col not in cols:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} INTEGER NOT NULL DEFAULT 0"))
                conn.commit()
        # 回填：Category 按 id 序，Bookmark 按组内 id 序
        # 仅当存在 sort_order 全 0 的用户时回填，避免覆盖用户自定义排序
        cats = conn.execute(text("SELECT id, user_id FROM category ORDER BY user_id, id")).fetchall()
        # 按 user 分组回填
        from collections import defaultdict
        by_user: dict[int, list] = defaultdict(list)
        for cid, uid in cats:
            by_user[uid].append(cid)
        for uid, cids in by_user.items():
            # 若该用户已有非 0 sort_order 则跳过（已排过）
            has = conn.execute(text("SELECT COUNT(*) FROM category WHERE user_id=:uid AND sort_order!=0"), {"uid": uid}).scalar()
            if has:
                continue
            for idx, cid in enumerate(cids):
                conn.execute(text("UPDATE category SET sort_order=:so WHERE id=:cid"), {"so": idx, "cid": cid})
        # Bookmark 回填：每 (user_id, category_id) 组内按 id 序
        # 若组内存在 sort_order=0 则按 sort_order,id 重排，避免非0+0混合时 0 集中在前
        rows = conn.execute(text("SELECT id, user_id, category_id, sort_order FROM bookmark ORDER BY user_id, category_id, sort_order, id")).fetchall()
        from collections import defaultdict as _dd
        by_group: dict[tuple, list] = _dd(list)
        for bid, uid, cat_id, _so in rows:
            by_group[(uid, cat_id)].append((bid, _so))
        for (uid, _cat), items in by_group.items():
            has_zero = any(so == 0 for _, so in items)
            if not has_zero:
                continue
            # 已有非0则保留非0相对序，0 追加到末尾；全0则按 id 序
            has_nonzero = any(so != 0 for _, so in items)
            if has_nonzero:
                ordered = sorted(items, key=lambda x: (0 if x[1] != 0 else 1, x[1] if x[1] != 0 else 0, x[0]))
            else:
                ordered = sorted(items, key=lambda x: x[0])
            for idx, (bid, _) in enumerate(ordered):
                conn.execute(text("UPDATE bookmark SET sort_order=:so WHERE id=:bid"), {"so": idx, "bid": bid})
        conn.commit()


def _migrate_trash() -> None:
    """回收站迁移：为 bookmark 新增 deleted_at 列。幂等。"""
    from sqlalchemy import text

    with engine.connect() as conn:
        cols = [r[1] for r in conn.execute(text("PRAGMA table_info(bookmark)")).fetchall()]
        if "deleted_at" not in cols:
            conn.execute(text("ALTER TABLE bookmark ADD COLUMN deleted_at TIMESTAMP"))
            conn.commit()
        # 索引（若不存在）
        idx = conn.execute(text("SELECT name FROM sqlite_master WHERE type='index' AND name='ix_bookmark_deleted_at'")).fetchone()
        if not idx:
            try:
                conn.execute(text("CREATE INDEX ix_bookmark_deleted_at ON bookmark (deleted_at)"))
                conn.commit()
            except Exception:
                pass


def _migrate_admin() -> None:
    """存量库迁移：为 user 新增 is_admin / disabled / deleted_at 列。幂等。"""
    from sqlalchemy import text

    with engine.connect() as conn:
        cols = [r[1] for r in conn.execute(text("PRAGMA table_info(user)")).fetchall()]
        for col in ("is_admin", "disabled"):
            if col not in cols:
                conn.execute(text(f"ALTER TABLE user ADD COLUMN {col} BOOLEAN NOT NULL DEFAULT 0"))
        if "deleted_at" not in cols:
            conn.execute(text("ALTER TABLE user ADD COLUMN deleted_at TIMESTAMP"))
        conn.commit()
        idx = conn.execute(text("SELECT name FROM sqlite_master WHERE type='index' AND name='ix_user_deleted_at'")).fetchone()
        if not idx:
            try:
                conn.execute(text("CREATE INDEX ix_user_deleted_at ON user (deleted_at)"))
                conn.commit()
            except Exception:
                pass


def _migrate_job_type() -> None:
    """存量库迁移：为 importjob 新增 job_type 列，默认 'import'。幂等。"""
    from sqlalchemy import text

    with engine.connect() as conn:
        cols = [r[1] for r in conn.execute(text("PRAGMA table_info(importjob)")).fetchall()]
        if "job_type" not in cols:
            conn.execute(text("ALTER TABLE importjob ADD COLUMN job_type VARCHAR NOT NULL DEFAULT 'import'"))
            conn.commit()


def _migrate_quick_status() -> None:
    """存量库迁移：为 bookmark 新增 quick_status 列（快速添加补全状态）。幂等。"""
    from sqlalchemy import text

    with engine.connect() as conn:
        cols = [r[1] for r in conn.execute(text("PRAGMA table_info(bookmark)")).fetchall()]
        if "quick_status" not in cols:
            conn.execute(text("ALTER TABLE bookmark ADD COLUMN quick_status VARCHAR"))
            conn.commit()


def _fail_stale_jobs() -> None:
    """启动清理：进程重启后不存在任何后台线程，把残留的 pending/processing 任务标为 failed。

    避免前端进度条卡在已死任务上，也防止补描述/建索引的防重检查被永久挡住。
    """
    from sqlalchemy import text

    with engine.connect() as conn:
        conn.execute(text("UPDATE importjob SET status = 'failed' WHERE status IN ('pending', 'processing')"))
        conn.commit()


def init_db() -> None:
    SQLModel.metadata.create_all(engine)
    _migrate_sort_order()
    _migrate_trash()
    _migrate_admin()
    _migrate_job_type()
    _migrate_quick_status()
    _fail_stale_jobs()


def reset_db(db_path: str) -> None:
    """测试用：对指定路径重建全部表。"""
    _guard_production("reset_db", db_path)
    if Path(db_path).exists():
        Path(db_path).unlink()
    global engine
    engine = create_engine_for(db_path)
    init_db()