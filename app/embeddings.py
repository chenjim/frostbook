"""书签语义搜索：embedding 向量化（OpenAI 兼容 /embeddings）、增量索引、余弦召回与 reranker 精排。

开关：配置 EMBEDDING_MODEL 后启用，EMBEDDING_BASE_URL/EMBEDDING_API_KEY 必须显式配置。
配置 RERANKER_MODEL 后启用两阶段检索（余弦召回 top30 → 网关 /rerank 精排，失败降级回余弦序）。
向量以 float32 小端打包存 BookmarkEmbedding.vector，按用户本地计算余弦，无需向量数据库。
"""
import hashlib
import logging
import math
import struct
import threading
from typing import Optional

import httpx
from openai import OpenAI, APIConnectionError, RateLimitError, InternalServerError
from sqlmodel import Session as DbSession, select
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type, before_sleep_log

from .config import get_config
from .db import Bookmark, BookmarkEmbedding, Category, ImportJob, engine, utcnow

logger = logging.getLogger(__name__)

# 单次 embeddings 请求的文本条数上限（网关侧无明确限制，取保守值防请求体过大）
EMBED_BATCH = 64
# rerank 精排的第一阶段召回条数（不足 limit 时至少召回 limit 条）
RERANK_RECALL = 30
RERANK_TIMEOUT = 15.0


def enabled() -> bool:
    """语义搜索是否启用：配置了 EMBEDDING_MODEL 即启用。"""
    try:
        return bool(get_config().embedding_model)
    except RuntimeError:
        return False


def reranker_enabled() -> bool:
    """reranker 精排是否启用：配置了 RERANKER_MODEL 即启用。"""
    try:
        return bool(get_config().reranker_model)
    except RuntimeError:
        return False


def _rerank_scores(query: str, docs: list[str]) -> Optional[list[float]]:
    """调网关 Jina 风格 POST {base_url}/rerank 精排，返回与输入同序的相关性分数。

    任何异常都向上抛出，由调用方降级回余弦排序（精排失败不应让搜索报错）。
    """
    cfg = get_config()
    url = cfg.reranker_base_url.rstrip("/") + "/rerank"
    resp = httpx.post(
        url,
        json={"model": cfg.reranker_model, "query": query, "documents": docs},
        headers={"Authorization": f"Bearer {cfg.reranker_api_key}"},
        timeout=RERANK_TIMEOUT,
    )
    resp.raise_for_status()
    scores = [0.0] * len(docs)
    for item in resp.json().get("results") or []:
        idx, score = item.get("index"), item.get("relevance_score")
        if isinstance(idx, int) and 0 <= idx < len(docs) and isinstance(score, (int, float)):
            scores[idx] = float(score)
    return scores


@retry(
    stop=stop_after_attempt(3),
    wait=wait_exponential(multiplier=1, min=1, max=8),
    retry=retry_if_exception_type((APIConnectionError, RateLimitError, InternalServerError)),
    before_sleep=before_sleep_log(logger, logging.WARNING),
    reraise=True,
)
def _embed_texts(texts: list[str]) -> list[list[float]]:
    """调 OpenAI 兼容 /embeddings 批量向量化，返回与输入顺序一致的向量列表。"""
    cfg = get_config()
    client = OpenAI(base_url=cfg.embedding_base_url, api_key=cfg.embedding_api_key)
    resp = client.embeddings.create(model=cfg.embedding_model, input=texts)
    return [d.embedding for d in sorted(resp.data, key=lambda d: d.index)]


def bookmark_text(title: str, url: str, description: Optional[str] = None) -> str:
    """嵌入文本 = 标题 + URL + 描述（描述可空）；任一内容变化都会改变 text_hash。"""
    parts = [title or "", url or ""]
    if description:
        parts.append(description)
    return "\n".join(p for p in parts if p)


def text_hash(text: str) -> str:
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def pack_vector(vec: list[float]) -> bytes:
    """向量 → float32 小端字节串（1024 维约 4KB）。"""
    return struct.pack(f"<{len(vec)}f", *vec)


def unpack_vector(blob: bytes) -> list[float]:
    n = len(blob) // 4
    return list(struct.unpack(f"<{n}f", blob))


def cosine(a: list[float], b: list[float]) -> float:
    """余弦相似度；维度不一致或零向量返回 -1（视为不可比，排最后）。"""
    if len(a) != len(b):
        return -1.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return -1.0
    return dot / (na * nb)


def schedule_embed_bookmark(bookmark_id: int) -> None:
    """后台线程重嵌单条书签（新增/编辑后调用）；未启用语义搜索时直接跳过。"""
    if not enabled():
        return
    threading.Thread(target=run_embed_bookmark, args=(bookmark_id,), daemon=True).start()


def run_embed_bookmark(bookmark_id: int) -> None:
    """重嵌单条书签并 upsert 向量；书签已删除或嵌入失败则静默放弃（下次索引任务会补）。"""
    try:
        with DbSession(engine) as db:
            bm = db.get(Bookmark, bookmark_id)
            if bm is None or bm.deleted_at is not None:
                return
            _embed_and_upsert(db, bm)
            db.commit()
    except Exception:
        logger.exception("语义索引单条书签 %s 失败", bookmark_id)


def _embed_and_upsert(db: DbSession, bm: Bookmark) -> None:
    """计算书签向量并写入/更新对应行（调用方负责 commit）。"""
    cfg = get_config()
    text = bookmark_text(bm.title, bm.url, bm.description)
    vec = _embed_texts([text])[0]
    row = db.exec(select(BookmarkEmbedding).where(BookmarkEmbedding.bookmark_id == bm.id)).first()
    if row is None:
        row = BookmarkEmbedding(bookmark_id=bm.id, user_id=bm.user_id)
    row.model = cfg.embedding_model
    row.dim = len(vec)
    row.text_hash = text_hash(text)
    row.vector = pack_vector(vec)
    db.add(row)


def index_stats(user_id: int) -> tuple[int, int]:
    """返回（未删除书签总数，其中已向量化且未过期的数量）。"""
    cfg = get_config()
    with DbSession(engine) as db:
        bookmarks = db.exec(
            select(Bookmark).where(Bookmark.user_id == user_id, Bookmark.deleted_at.is_(None))
        ).all()
        rows = {
            r.bookmark_id: r
            for r in db.exec(select(BookmarkEmbedding).where(BookmarkEmbedding.user_id == user_id)).all()
        }
    indexed = 0
    for b in bookmarks:
        r = rows.get(b.id)
        if r is None or r.model != cfg.embedding_model:
            continue
        if r.text_hash == text_hash(bookmark_text(b.title, b.url, b.description)):
            indexed += 1
    return len(bookmarks), indexed


def run_embed_job(job_id: int) -> None:
    """后台线程：为当前用户全部未删除书签补建/重建向量，更新 ImportJob 进度。"""
    try:
        with DbSession(engine) as db:
            job = db.get(ImportJob, job_id)
            if job is None:
                return
            user_id = job.user_id
            job.status = "processing"
            db.add(job)
            db.commit()
            bookmarks = db.exec(
                select(Bookmark).where(Bookmark.user_id == user_id, Bookmark.deleted_at.is_(None))
            ).all()
            items = [(b.id, b.title, b.url, b.description) for b in bookmarks]
            # 提取为纯数据（model, text_hash）：后续 commit 会 expire 会话内 ORM 实例，
            # 会话关闭后再访问 r.model 会抛 DetachedInstanceError
            rows = {
                r.bookmark_id: (r.model, r.text_hash)
                for r in db.exec(select(BookmarkEmbedding).where(BookmarkEmbedding.user_id == user_id)).all()
            }
            # total 必须在会话内落库（链式创建的 embed 任务 total 缺省 0；会话外赋值对象已脱管不会持久化）
            job.total = len(items)
            db.add(job)
            db.commit()
        cfg = get_config()
        # 只处理缺失/过期（模型变更或内容 hash 变化）的书签
        todo: list[tuple[int, str]] = []
        for bm_id, title, url, desc in items:
            text = bookmark_text(title, url, desc)
            prev = rows.get(bm_id)
            if prev is not None and prev[0] == cfg.embedding_model and prev[1] == text_hash(text):
                continue
            todo.append((bm_id, text))
        processed = 0
        for i in range(0, len(todo), EMBED_BATCH):
            chunk = todo[i : i + EMBED_BATCH]
            vecs = _embed_texts([t for _, t in chunk])
            with DbSession(engine) as db:
                for (bm_id, text), vec in zip(chunk, vecs):
                    row = db.exec(
                        select(BookmarkEmbedding).where(BookmarkEmbedding.bookmark_id == bm_id)
                    ).first()
                    if row is None:
                        row = BookmarkEmbedding(bookmark_id=bm_id, user_id=user_id)
                    row.model = cfg.embedding_model
                    row.dim = len(vec)
                    row.text_hash = text_hash(text)
                    row.vector = pack_vector(vec)
                    db.add(row)
                processed += len(chunk)
                job = db.get(ImportJob, job_id)
                job.processed = processed
                db.add(job)
                db.commit()
        with DbSession(engine) as db:
            job = db.get(ImportJob, job_id)
            job.status = "done"
            job.processed = job.total
            job.finished_at = utcnow()
            db.add(job)
            db.commit()
    except Exception:
        logger.exception("语义索引任务 %s 失败", job_id)
        with DbSession(engine) as db:
            job = db.get(ImportJob, job_id)
            if job:
                job.status = "failed"
                job.finished_at = utcnow()
                db.add(job)
                db.commit()


def semantic_search(user_id: int, query: str, limit: int = 20) -> list[tuple[Bookmark, float]]:
    """语义搜索两阶段：query 向量化后与全部向量算余弦召回，reranker 启用时精排前 RERANK_RECALL 条。

    仅返回已索引且未删除的书签；未启用或未索引任何书签时返回空列表。
    rerank 失败降级回余弦排序，不影响搜索可用性。
    """
    if not enabled():
        return []
    q = query.strip()
    qvec = _embed_texts([q])[0]
    cfg = get_config()
    with DbSession(engine) as db:
        rows = db.exec(select(BookmarkEmbedding).where(BookmarkEmbedding.user_id == user_id)).all()
        scored: list[tuple[Bookmark, float]] = []
        for r in rows:
            if r.model != cfg.embedding_model:
                continue
            bm = db.get(Bookmark, r.bookmark_id)
            if bm is None or bm.deleted_at is not None:
                continue
            scored.append((bm, cosine(qvec, unpack_vector(r.vector))))
    scored.sort(key=lambda x: x[1], reverse=True)
    limit = max(1, min(limit, 100))
    if reranker_enabled() and len(scored) > 1:
        recall = scored[: max(RERANK_RECALL, limit)]
        docs = [bookmark_text(b.title, b.url, b.description) for b, _ in recall]
        try:
            scores = _rerank_scores(q, docs)
        except Exception:
            logger.warning("rerank 失败，降级回余弦排序", exc_info=True)
            scores = None
        if scores is not None:
            # 按 rerank 分数倒序重排；余弦名次作决胜项（名次小者优先），避免同分落到 Bookmark 对象比较
            recall = [
                item
                for _, _, item in sorted(
                    ((s, i, item) for i, (s, item) in enumerate(zip(scores, recall))),
                    key=lambda x: (-x[0], x[1]),
                )
            ]
        scored = recall
    return scored[:limit]