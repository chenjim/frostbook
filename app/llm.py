"""OpenAI 兼容 LLM 调用：批量分类（后台任务）、快速添加补全、跨批归一化。"""
import hashlib
import json
import logging
import random
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Optional

from openai import OpenAI, APIConnectionError, RateLimitError, InternalServerError
from sqlalchemy import func
from sqlmodel import Session as DbSession, select
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type, before_sleep_log

from .config import get_config
from .db import Bookmark, Category, ImportJob, User, engine, utcnow
from .fetcher import fetch_meta_description, fetch_text
from .importers import MAX_TITLE_WIDTH, truncate_by_width

logger = logging.getLogger(__name__)

MAX_CATEGORY = 10
# 书签描述（供 AI 搜索）长度上限
MAX_DESC = 120
BATCH_SIZE = 20

SYSTEM = "你是书签整理助手，只输出严格 JSON，不输出任何其他内容。"

# x-opencode-session：OpenCode Go 网关要求每请求携带（缺失报 400 MissingSessionID），
# 用于会话分组与路由亲和。取 abn- + 用户邮箱 SHA1：不同用户天然分片，且带应用前缀
# 避免与其他服务的小整数/同名 session 撞号，不向网关暴露内部
# user id 与邮箱明文，且与进程生命周期解耦、重启后保持稳定。
# 注意 prompt 缓存按内容前缀寻址，与该头无关。
def session_id_for(email: str) -> str:
    """由用户邮箱派生上游 session id（abn- + SHA1 十六进制）。"""
    return f"abn-{hashlib.sha1(email.encode()).hexdigest()}"


def _client(session_id: str) -> OpenAI:
    cfg = get_config()
    return OpenAI(
        base_url=cfg.llm_base_url,
        api_key=cfg.llm_api_key,
        default_headers={
            "x-opencode-session": session_id,
            "User-Agent": "frostbook/1.0",
        },
    )


@retry(
    stop=stop_after_attempt(4),
    wait=wait_exponential(multiplier=1, min=1, max=10),
    retry=retry_if_exception_type((APIConnectionError, RateLimitError, InternalServerError)),
    before_sleep=before_sleep_log(logger, logging.WARNING),
    reraise=True,
)
def _chat(prompt: str, session_id: str) -> str:
    resp = _client(session_id).chat.completions.create(
        model=get_config().llm_model,
        messages=[{"role": "system", "content": SYSTEM}, {"role": "user", "content": prompt}],
        temperature=0,
        reasoning_effort="none",  # 关闭推理，只要结构化 JSON 结果，省时省 token
    )
    return resp.choices[0].message.content or ""


def extract_json(text: str):
    """剥离 markdown 代码块后解析 JSON；失败时尝试提取内嵌对象/数组。"""
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        for pattern in (r"\{.*\}", r"\[.*\]"):
            match = re.search(pattern, text, re.S)
            if match:
                try:
                    return json.loads(match.group(0))
                except json.JSONDecodeError:
                    continue
    return None


def classify_items(items: list[tuple[str, str]], existing_categories: list[str], session_id: str) -> dict[str, list[str]]:
    """批量分类，返回 {分类名: [url, ...]}；保守沿用现有分类。"""
    cats = "、".join(existing_categories) or "（无）"
    lines = [f"现有分类：{cats}", "", "以下书签需要归类（标题 | URL）："]
    for title, url in items:
        lines.append(f"- {title} | {url}")
    lines += [
        "",
        "规则：",
        "1. 尽量归入现有分类，不随意新建；",
        f"2. 确实不属于任何现有分类时才新建分类，命名简洁，不超过 {MAX_CATEGORY} 字；",
        "3. 不要重排已有分类的书签。",
        '输出严格 JSON：{"分类名": ["url1", "url2", ...]}',
    ]
    data = extract_json(_chat("\n".join(lines), session_id))
    if not isinstance(data, dict):
        return {}
    result: dict[str, list[str]] = {}
    for cat, urls in data.items():
        if not isinstance(cat, str) or not cat.strip():
            continue
        if isinstance(urls, list):
            result[cat.strip()[:MAX_CATEGORY]] = [u for u in urls if isinstance(u, str)]
    return result


def suggest_categories(titles: list[str], existing_categories: list[str], session_id: str) -> list[str]:
    """基于全部书签标题推荐新分类名（自动整理用），排除与现有分类重复的。
    
    推荐数量 = max(0, 12 - len(existing_categories))，控制 Dialog 总分类数 ≤ 12。
    """
    if not titles:
        return []
    
    # 计算还能推荐几个（总数上限 12）
    max_suggest = max(0, 12 - len(existing_categories))
    if max_suggest == 0:
        return []  # 已有 ≥12 个分类，不再推荐
    
    # 随机采样：书签量大时只取样本估计分类特征，避免 prompt 过长（超上下文/超时/超预算）
    SAMPLE_SIZE = 50
    sample = random.sample(titles, SAMPLE_SIZE) if len(titles) > SAMPLE_SIZE else titles
    
    existing_str = "、".join(existing_categories) or "（无）"
    # 动态调整推荐数量：已有少就多推荐，已有多就少推荐
    target_count = min(max_suggest, 5)  # 推荐不超过 5 个（即使还有空额）
    lines = [f"用户共有 {len(titles)} 条书签（以下为随机抽样 {len(sample)} 条），现有分类：{existing_str}", "", "书签标题："]
    lines += [f"- {t}" for t in sample]
    lines += [
        "",
        f"任务：推荐 {target_count} 个左右的新分类名，覆盖主要书签内容特征即可。",
        "规则：",
        "1. 不要与现有分类重复或同义；",
        f"2. 每个分类名简洁，不超过 {MAX_CATEGORY} 字；",
        '输出严格 JSON 数组：["分类1", "分类2", ...]',
    ]
    data = extract_json(_chat("\n".join(lines), session_id))
    if not isinstance(data, list):
        return []
    existing_set = set(existing_categories)
    result: list[str] = []
    seen = set()
    for name in data:
        if not isinstance(name, str):
            continue
        name = name.strip()[:MAX_CATEGORY]
        if name and name not in existing_set and name not in seen:
            result.append(name)
            seen.add(name)
    return result[:target_count]  # 截断到实际配额（≤5 且不超过剩余额度）


def classify_items_strict(items: list[tuple[str, str]], allowed_categories: list[str], session_id: str) -> dict[str, list[str]]:
    """批量分类（严格模式，自动整理用）：只能归入 allowed_categories，不允许新增分类。"""
    cats = "、".join(allowed_categories) or "（无）"
    lines = [f"允许使用的分类（只能从中选择，不得新增）：{cats}", "", "以下书签需要归类（标题 | URL）："]
    for title, url in items:
        lines.append(f"- {title} | {url}")
    lines += [
        "",
        "规则：",
        "1. 每个书签必须归入上述分类之一；",
        '2. 确实无法归入任何分类时，归入空字符串 "" 表示未分类；',
        "3. 不允许输出上述列表之外的分类名；",
        '输出严格 JSON：{"分类名": ["url1", "url2", ...]}',
    ]
    data = extract_json(_chat("\n".join(lines), session_id))
    if not isinstance(data, dict):
        return {}
    allowed_set = set(allowed_categories)
    result: dict[str, list[str]] = {}
    for cat, urls in data.items():
        if not isinstance(cat, str):
            continue
        cat = cat.strip()
        if cat and cat not in allowed_set:
            continue  # 严格过滤：非法分类名直接丢弃（不落库，书签保持未分类）
        if isinstance(urls, list):
            result[cat] = [u for u in urls if isinstance(u, str)]
    return result


def normalize_categories(categories: list[str], session_id: str) -> dict[str, str]:
    """对全部分类名做一次保守归一化（仅合并明显同义），失败则原样返回。"""
    if len(categories) <= 1:
        return {c: c for c in categories}
    prompt = (
        f"以下分类名可能存在同义或冗余：{'、'.join(categories)}\n"
        "规则：仅合并明显同义的分类，不同义的保持原样；命名简洁。\n"
        '输出严格 JSON：{"原分类名": "保留的分类名"}'
    )
    data = extract_json(_chat(prompt, session_id))
    if not isinstance(data, dict):
        return {c: c for c in categories}
    result: dict[str, str] = {}
    for orig, norm in data.items():
        if isinstance(orig, str) and isinstance(norm, str) and norm.strip():
            result[orig] = norm.strip()[:MAX_CATEGORY]
    return result


def quick_complete(url: str, content: str, existing_categories: list[str], session_id: str) -> dict[str, str]:
    """快速添加补全 {title, category, description}，字段截断到上限。"""
    cats = "、".join(existing_categories) or "（无）"
    excerpt = (content or "")[:3000] or "（无正文，仅依据 URL 判断）"
    prompt = (
        f"根据以下信息为书签生成元数据。\nURL：{url}\n页面正文（节选）：{excerpt}\n"
        f"现有分类：{cats}\n"
        '输出严格 JSON：{"title": "...", "category": "...", "description": "..."}\n'
        f"约束：title 显示宽度 ≤ {MAX_TITLE_WIDTH}（中文约 20 字）；category ≤ {MAX_CATEGORY} 字且尽量归入现有分类；"
        f"description 为一句话页面内容描述（≤ {MAX_DESC} 字），供搜索匹配使用，不要写『该页面』等套话。"
    )
    data = extract_json(_chat(prompt, session_id))
    if not isinstance(data, dict):
        return {}
    return {
        "title": truncate_by_width(str(data.get("title", "")).strip()),
        "category": str(data.get("category", "")).strip()[:MAX_CATEGORY],
        "description": str(data.get("description", "")).strip()[:MAX_DESC],
    }


def describe_items(items: list[tuple[str, str, str]], session_id: str) -> dict[str, str]:
    """批量生成一句话页面描述，返回 {url: description}；items 为 (url, title, 正文节选)。"""
    lines = [
        f"为以下书签页面各写一句话描述（≤ {MAX_DESC} 字），概括页面主要内容，供搜索匹配使用，不要写『该页面』等套话：",
        "",
    ]
    for url, title, excerpt in items:
        lines.append(f"- URL：{url}\n  标题：{title}\n  正文（节选）：{(excerpt or '')[:1500] or '（无）'}")
    lines += ["", '输出严格 JSON：{"URL": "描述", ...}，key 必须与上面给出的 URL 完全一致。']
    data = extract_json(_chat("\n".join(lines), session_id))
    if not isinstance(data, dict):
        return {}
    return {
        u: str(d).strip()[:MAX_DESC]
        for u, d in data.items()
        if isinstance(u, str) and isinstance(d, str) and d.strip()
    }


def run_quick_complete(bookmark_id: int) -> None:
    """后台线程：快速添加补全。抓正文 → LLM 补全 → 更新标题/分类。

    失败时保持域名标题兜底，不阻塞用户；补全完成仅覆盖非空字段。
    """
    try:
        with DbSession(engine) as db:
            bm = db.get(Bookmark, bookmark_id)
            if bm is None or bm.deleted_at is not None:
                return
            user = db.get(User, bm.user_id)
            if user is None:
                return
            user_id, url = bm.user_id, bm.url
            existing = [c.name for c in db.exec(select(Category).where(Category.user_id == user_id)).all()]
            session_id = session_id_for(user.email)
        content = fetch_text(url)
        meta = quick_complete(url, content, existing, session_id)
        title = truncate_by_width(meta.get("title", "").strip())
        category_name = meta.get("category", "").strip()[:MAX_CATEGORY]
        # 描述：页面 meta 优先，抓不到用 LLM 生成的一句话兜底（仅供 AI 搜索，不改前端展示）
        description = fetch_meta_description(url) or meta.get("description", "").strip()
        with DbSession(engine) as db:
            bm = db.get(Bookmark, bookmark_id)
            if bm is None or bm.deleted_at is not None:
                return
            if bm.quick_status != "pending":
                # 补全期间用户已手动编辑（编辑接口会清 pending），用户输入优先，放弃 LLM 结果
                return
            if title:
                bm.title = title
            if description and not (bm.description or "").strip():
                bm.description = description[:MAX_DESC]
            if category_name:
                cat = db.exec(select(Category).where(Category.user_id == user_id, Category.name == category_name)).first()
                if cat is None:
                    max_so = db.exec(select(func.max(Category.sort_order)).where(Category.user_id == user_id)).one()
                    cat = Category(user_id=user_id, name=category_name, sort_order=0 if max_so is None else max_so + 1)
                    db.add(cat)
                    try:
                        db.flush()
                    except Exception as e:
                        from sqlalchemy.exc import IntegrityError

                        if isinstance(e, IntegrityError) or "UNIQUE constraint" in str(e):
                            db.rollback()
                            bm = db.get(Bookmark, bookmark_id)
                            if bm is None:
                                return
                            cat = db.exec(select(Category).where(Category.user_id == user_id, Category.name == category_name)).first()
                            if cat is None:
                                raise
                        else:
                            raise
                # 书签移至新分组末尾
                max_bm = db.exec(
                    select(func.max(Bookmark.sort_order)).where(
                        Bookmark.user_id == user_id, Bookmark.category_id == cat.id, Bookmark.deleted_at.is_(None)
                    )
                ).one()
                bm.category_id = cat.id
                bm.sort_order = 0 if max_bm is None else max_bm + 1
            bm.quick_status = None  # 补全结束（无论是否产出新标题/分类）
            bm.updated_at = utcnow()
            db.add(bm)
            db.commit()
        from .routers.pages import invalidate_dashboard

        invalidate_dashboard(user_id)
        # 标题/分类可能已被 LLM 改写，重建语义向量（未启用时内部直接跳过）
        from . import embeddings

        embeddings.schedule_embed_bookmark(bookmark_id)
    except Exception:
        logger.exception("快速添加补全 %s 失败", bookmark_id)
        # 尽力清掉 pending 标记，避免前端轮询直到超时
        try:
            with DbSession(engine) as db:
                bm = db.get(Bookmark, bookmark_id)
                if bm is not None and bm.deleted_at is None and bm.quick_status == "pending":
                    bm.quick_status = None
                    db.add(bm)
                    db.commit()
        except Exception:
            pass


def run_describe_bookmark(bookmark_id: int) -> None:
    """后台线程：为单条书签补一句话描述（meta 优先，LLM 兜底），结束后重建该条向量。

    手动新增后调用。无论描述是否补到，finally 都保证建向量（标题+URL 即可搜索，
    描述只是语义增益）；书签已删除或已有描述时跳过抓取。
    """
    try:
        with DbSession(engine) as db:
            bm = db.get(Bookmark, bookmark_id)
            if bm is None or bm.deleted_at is not None or (bm.description or "").strip():
                return
            user = db.get(User, bm.user_id)
            if user is None:
                return
            session_id = session_id_for(user.email)
            url, title = bm.url, bm.title
        desc = fetch_meta_description(url)
        if not desc:
            content = fetch_text(url)
            desc = describe_items([(url, title, content)], session_id).get(url)
        if desc:
            with DbSession(engine) as db:
                bm = db.get(Bookmark, bookmark_id)
                # 并发窗口内书签可能已被删除或已补到描述
                if bm is not None and bm.deleted_at is None and not (bm.description or "").strip():
                    bm.description = desc[:MAX_DESC]
                    bm.updated_at = utcnow()
                    db.add(bm)
                    db.commit()
    except Exception:
        logger.exception("单条书签补描述 %s 失败", bookmark_id)
    finally:
        # 无论成败都保证建向量（未启用语义搜索时 schedule 内部直接跳过）
        from . import embeddings

        embeddings.schedule_embed_bookmark(bookmark_id)


def run_describe_job(job_id: int) -> None:
    """后台线程：为缺描述的书签补一句话描述（meta description 优先，LLM 生成兜底）。

    描述仅供 AI 搜索文本；写入后嵌入文本 text_hash 变化，收尾链式触发 embed 任务保持向量一致。
    """
    try:
        with DbSession(engine) as db:
            job = db.get(ImportJob, job_id)
            if job is None:
                return
            user_id = job.user_id
            user = db.get(User, user_id)
            if user is None:
                return
            session_id = session_id_for(user.email)
            missing = db.exec(
                select(Bookmark).where(
                    Bookmark.user_id == user_id,
                    Bookmark.deleted_at.is_(None),
                    (Bookmark.description.is_(None)) | (Bookmark.description == ""),
                )
            ).all()
            items = [(b.id, b.title, b.url) for b in missing]
            job.total = len(items)
            job.status = "processing"
            db.add(job)
            db.commit()
        processed = 0
        # 第一阶段：直抓 meta 描述（快、不耗 LLM）；并发抓取，并发度复用死链检测 CHECK_CONCURRENCY
        llm_todo: list[tuple[int, str, str]] = []  # meta 抓不到的，留待 LLM 兜底

        def _meta_fetch_task(bm_id: int, url: str) -> str:
            """抓单条 meta 并落库（独立 session，跨线程安全）；返回 saved / skipped / nometa。"""
            desc = fetch_meta_description(url)
            if not desc:
                return "nometa"
            with DbSession(engine) as db:
                bm = db.get(Bookmark, bm_id)
                # 并发窗口内书签被删/被补上描述：跳过不写
                if bm is None or bm.deleted_at is not None or (bm.description or "").strip():
                    return "skipped"
                bm.description = desc[:MAX_DESC]
                bm.updated_at = utcnow()
                db.add(bm)
                db.commit()
            return "saved"

        concurrency = min(max(1, get_config().check_concurrency), 32)
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            futures = {pool.submit(_meta_fetch_task, bm_id, url): (bm_id, title, url) for bm_id, title, url in items}
            for fut in as_completed(futures):
                bm_id, title, url = futures[fut]
                try:
                    st = fut.result()
                except Exception:
                    logger.exception("书签 %s meta 描述抓取失败", bm_id)
                    st = "nometa"
                if st == "saved":
                    processed += 1
                    with DbSession(engine) as db:
                        job = db.get(ImportJob, job_id)
                        job.processed = processed
                        db.add(job)
                        db.commit()
                elif st == "nometa":
                    llm_todo.append((bm_id, title, url))
        # 第二阶段：抓正文 + LLM 批量生成描述
        for i in range(0, len(llm_todo), BATCH_SIZE):
            chunk = llm_todo[i : i + BATCH_SIZE]
            # 正文抓取并发化（同 CHECK_CONCURRENCY）；批内同 URL 只抓一次，fetch_text 不抛异常
            unique_urls = list({url for _, _, url in chunk})
            with ThreadPoolExecutor(max_workers=concurrency) as pool:
                contents = dict(zip(unique_urls, pool.map(fetch_text, unique_urls)))
            mapping = describe_items([(u, t, contents.get(u)) for _, t, u in chunk], session_id)
            with DbSession(engine) as db:
                for bm_id, _title, url in chunk:
                    desc = mapping.get(url)
                    if desc:
                        bm = db.get(Bookmark, bm_id)
                        if bm is not None and bm.deleted_at is None and not (bm.description or "").strip():
                            bm.description = desc[:MAX_DESC]
                            bm.updated_at = utcnow()
                            db.add(bm)
                    processed += 1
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
        # 描述变化使向量过期：链式重嵌（未启用 embedding 时跳过；失败不影响补描述结果）
        from . import embeddings

        if embeddings.enabled():
            try:
                from .embeddings import run_embed_job

                with DbSession(engine) as db:
                    ej = ImportJob(user_id=user_id, status="pending", job_type="embed")
                    db.add(ej)
                    db.commit()
                    db.refresh(ej)
                    ej_id = ej.id
                run_embed_job(ej_id)
            except Exception:
                logger.exception("补描述后语义索引任务启动失败")
    except Exception:
        logger.exception("补描述任务 %s 失败", job_id)
        with DbSession(engine) as db:
            job = db.get(ImportJob, job_id)
            if job:
                job.status = "failed"
                job.finished_at = utcnow()
                db.add(job)
                db.commit()


def run_classify_job(job_id: int) -> None:
    """后台线程：对用户未分类书签分批分类，更新 ImportJob 进度。"""
    try:
        with DbSession(engine) as db:
            job = db.get(ImportJob, job_id)
            if job is None:
                return
            user_id = job.user_id
            user = db.get(User, user_id)
            if user is None:
                return
            session_id = session_id_for(user.email)
            unclassified = db.exec(
                select(Bookmark).where(Bookmark.user_id == user_id, Bookmark.category_id.is_(None), Bookmark.deleted_at.is_(None))
            ).all()
            # commit 前提取纯数据，避免 detached 对象过期后跨会话访问
            items = [(b.id, b.title, b.url) for b in unclassified]
            job.total = len(items)
            job.status = "processing"
            db.add(job)
            db.commit()
            existing = [c.name for c in db.exec(select(Category).where(Category.user_id == user_id)).all()]
        total = len(items)
        processed = 0
        new_categories: list[str] = []
        for i in range(0, total, BATCH_SIZE):
            chunk = items[i : i + BATCH_SIZE]
            mapping = classify_items([(t, u) for _, t, u in chunk], existing, session_id)
            url_cat: dict[str, str] = {}
            for cat, urls in mapping.items():
                for u in urls:
                    url_cat[u] = cat
            with DbSession(engine) as db:
                for bm_id, _, url in chunk:
                    cat_name = url_cat.get(url)
                    if cat_name:
                        cat = db.exec(
                            select(Category).where(Category.user_id == user_id, Category.name == cat_name)
                        ).first()
                        if cat is None:
                            max_so = db.exec(select(func.max(Category.sort_order)).where(Category.user_id == user_id)).one()
                            cat = Category(user_id=user_id, name=cat_name, sort_order=0 if max_so is None else max_so + 1)
                            db.add(cat)
                            try:
                                db.flush()
                            except Exception as e:
                                from sqlalchemy.exc import IntegrityError

                                if isinstance(e, IntegrityError) or "UNIQUE constraint" in str(e):
                                    db.rollback()
                                    cat = db.exec(select(Category).where(Category.user_id == user_id, Category.name == cat_name)).first()
                                    if cat is None:
                                        raise
                                else:
                                    raise
                            existing.append(cat_name)
                            if cat_name not in new_categories:
                                new_categories.append(cat_name)
                        bm = db.get(Bookmark, bm_id)
                        max_bm = db.exec(
                            select(func.max(Bookmark.sort_order)).where(
                                Bookmark.user_id == user_id, Bookmark.category_id == cat.id, Bookmark.deleted_at.is_(None)
                            )
                        ).one()
                        bm.category_id = cat.id
                        bm.sort_order = 0 if max_bm is None else max_bm + 1
                        bm.updated_at = utcnow()
                        db.add(bm)
                    processed += 1
                job = db.get(ImportJob, job_id)
                job.processed = processed
                db.add(job)
                db.commit()

        if new_categories:
            _apply_normalization(user_id, new_categories, session_id)

        with DbSession(engine) as db:
            job = db.get(ImportJob, job_id)
            job.status = "done"
            job.processed = total
            job.finished_at = utcnow()
            db.add(job)
            db.commit()
        try:
            from .routers.pages import invalidate_dashboard
            invalidate_dashboard(user_id)
        except Exception:
            pass

        # 导入完成后链式补描述任务（为新增书签补描述，结束后再重建向量）；未启用 embedding 时跳过
        from . import embeddings

        if embeddings.enabled():
            try:
                with DbSession(engine) as db:
                    dj = ImportJob(user_id=user_id, status="pending", job_type="describe")
                    db.add(dj)
                    db.commit()
                    db.refresh(dj)
                    dj_id = dj.id
                run_describe_job(dj_id)
            except Exception:
                logger.exception("导入后补描述任务启动失败")
    except Exception:
        logger.exception("分类任务 %s 失败", job_id)
        failed_user = None
        with DbSession(engine) as db:
            job = db.get(ImportJob, job_id)
            if job:
                failed_user = job.user_id
                job.status = "failed"
                job.finished_at = utcnow()
                db.add(job)
                db.commit()
        if failed_user is not None:
            try:
                from .routers.pages import invalidate_dashboard
                invalidate_dashboard(failed_user)
            except Exception:
                pass


def _apply_normalization(user_id: int, new_categories: list[str], session_id: str) -> None:
    """保守合并新分类：目标已存在则迁移书签，否则重命名。"""
    norm = normalize_categories(new_categories, session_id)
    with DbSession(engine) as db:
        for orig, target in norm.items():
            if orig == target:
                continue
            src = db.exec(select(Category).where(Category.user_id == user_id, Category.name == orig)).first()
            if src is None:
                continue
            dst = db.exec(select(Category).where(Category.user_id == user_id, Category.name == target)).first()
            if dst:
                for b in db.exec(select(Bookmark).where(Bookmark.category_id == src.id)).all():
                    b.category_id = dst.id
                    db.add(b)
                db.delete(src)
            else:
                src.name = target
                db.add(src)
        db.commit()


def run_reorganize_job(job_id: int, category_names: list[str]) -> None:
    """后台线程：全量重分类（先分类后清空，保证数据安全）。
    
    执行顺序（数据安全优先）：
    1. 预建/复用分类（旧分类同名则复用，新分类则创建）
    2. 分批归类全部书签（LLM 严格分类，更新 category_id）
    3. 清理废弃旧分类（不在用户清单且无书签引用的）
    
    优势：任何阶段中断，旧分类结构仍完整保留，书签不会丢失。
    """
    try:
        user_id = None
        with DbSession(engine) as db:
            job = db.get(ImportJob, job_id)
            if job is None:
                return
            user_id = job.user_id
            user = db.get(User, user_id)
            if user is None:
                return
            session_id = session_id_for(user.email)

        # ── 第一阶段：预建/复用分类（get-or-create，不删旧分类）──
        cat_map: dict[str, int] = {}
        target_cat_ids: set[int] = set()
        
        with DbSession(engine) as db:
            for idx, name in enumerate(category_names):
                cat = db.exec(select(Category).where(Category.user_id == user_id, Category.name == name)).first()
                if cat is None:
                    # 新分类：创建
                    cat = Category(user_id=user_id, name=name, sort_order=idx)
                    db.add(cat)
                    db.flush()  # 获取 id
                else:
                    # 旧分类：复用，更新 sort_order
                    cat.sort_order = idx
                    db.add(cat)
                cat_map[name] = cat.id
                target_cat_ids.add(cat.id)
            db.commit()

            # ── 第二阶段：分批归类全部书签 ──
            bookmarks = db.exec(
                select(Bookmark).where(Bookmark.user_id == user_id, Bookmark.deleted_at.is_(None))
            ).all()
            items = [(b.id, b.title, b.url) for b in bookmarks]

            job = db.get(ImportJob, job_id)
            job.total = len(items)
            job.status = "processing"
            db.add(job)
            db.commit()

        processed = 0
        for i in range(0, len(items), BATCH_SIZE):
            chunk = items[i : i + BATCH_SIZE]
            mapping = classify_items_strict([(t, u) for _, t, u in chunk], category_names, session_id)

            url_cat: dict[str, str] = {}
            for cat, urls in mapping.items():
                for u in urls:
                    url_cat[u] = cat

            with DbSession(engine) as db:
                for bm_id, _, url in chunk:
                    cat_name = url_cat.get(url)
                    if cat_name and cat_name in cat_map:
                        bm = db.get(Bookmark, bm_id)
                        if bm:
                            cat_id = cat_map[cat_name]
                            bm.category_id = cat_id
                            # 计算该分类下当前最大 sort_order
                            max_so = db.exec(
                                select(func.max(Bookmark.sort_order)).where(
                                    Bookmark.user_id == user_id,
                                    Bookmark.category_id == cat_id,
                                    Bookmark.deleted_at.is_(None)
                                )
                            ).one()
                            bm.sort_order = (max_so + 1) if max_so is not None else 0
                            bm.updated_at = utcnow()
                            db.add(bm)
                    processed += 1

                job = db.get(ImportJob, job_id)
                job.processed = processed
                db.add(job)
                db.commit()

        # ── 第三阶段：清理废弃旧分类（不在用户清单且无书签引用的）──
        with DbSession(engine) as db:
            old_cats = db.exec(
                select(Category).where(
                    Category.user_id == user_id,
                    Category.id.notin_(target_cat_ids)
                )
            ).all()
            for old_cat in old_cats:
                # 确认该分类下无书签引用
                ref_count = db.exec(
                    select(func.count()).select_from(Bookmark).where(
                        Bookmark.category_id == old_cat.id,
                        Bookmark.deleted_at.is_(None)
                    )
                ).one()
                if ref_count == 0:
                    db.delete(old_cat)
            db.commit()

        with DbSession(engine) as db:
            job = db.get(ImportJob, job_id)
            job.status = "done"
            job.finished_at = utcnow()
            db.add(job)
            db.commit()

        try:
            from .routers.pages import invalidate_dashboard
            invalidate_dashboard(user_id)
        except Exception:
            pass

    except Exception:
        logger.exception("重分类任务 %s 失败", job_id)
        failed_user = None
        with DbSession(engine) as db:
            job = db.get(ImportJob, job_id)
            if job:
                failed_user = job.user_id
                job.status = "failed"
                job.finished_at = utcnow()
                db.add(job)
                db.commit()
        if failed_user is not None:
            try:
                from .routers.pages import invalidate_dashboard
                invalidate_dashboard(failed_user)
            except Exception:
                pass