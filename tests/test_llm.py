"""LLM 输出 JSON 解析、分类归一化、字段截断测试（mock LLM 调用）。"""
from sqlmodel import Session as DbSession, select

from app import llm
from app.db import Bookmark, Category, User, engine

_SID = llm.session_id_for("llm@test.com")


def _ensure_user() -> None:
    with DbSession(engine) as db:
        if db.get(User, 1) is None:
            db.add(User(id=1, email="llm@test.com"))
            db.commit()


def _add_bookmark(url="http://quick.com", title="quick.com", quick_status=None) -> int:
    _ensure_user()
    with DbSession(engine) as db:
        bm = Bookmark(user_id=1, title=title, url=url, quick_status=quick_status)
        db.add(bm)
        db.commit()
        db.refresh(bm)
        return bm.id


def test_extract_json_plain():
    assert llm.extract_json('{"a": 1}') == {"a": 1}


def test_extract_json_markdown():
    assert llm.extract_json('```json\n{"a": 1}\n```') == {"a": 1}


def test_extract_json_embedded():
    assert llm.extract_json('some text {"a": 1} trailing') == {"a": 1}


def test_extract_json_invalid():
    assert llm.extract_json("不是 JSON") is None


def test_session_id_for_is_email_sha1():
    import hashlib

    assert llm.session_id_for("llm@test.com") == f"abn-{hashlib.sha1(b'llm@test.com').hexdigest()}"


class _FakeResp:
    """模拟 OpenAI chat.completions.create 的返回结构。"""
    def __init__(self, content: str):
        self.choices = [type("C", (), {"message": type("M", (), {"content": content})()})()]


def _fake_httpx_response(status_code=500):
    import httpx
    return httpx.Response(status_code, request=httpx.Request("POST", "http://test"))


def test_chat_retries_on_connection_error_then_succeeds(monkeypatch):
    """前几次连接失败，重试后成功返回，且不抛异常。"""
    from openai import APIConnectionError
    import httpx

    monkeypatch.setattr("time.sleep", lambda s: None)  # 跳过真实退避等待
    calls = {"n": 0}

    class FakeCompletions:
        def create(self, **kwargs):
            calls["n"] += 1
            if calls["n"] < 3:
                raise APIConnectionError(request=httpx.Request("POST", "http://test"))
            return _FakeResp("成功结果")

    class FakeClient:
        chat = type("Chat", (), {"completions": FakeCompletions()})()

    monkeypatch.setattr(llm, "_client", lambda session_id: FakeClient())
    assert llm._chat("prompt", _SID) == "成功结果"
    assert calls["n"] == 3  # 第 3 次才成功


def test_chat_exhausts_retries_and_raises(monkeypatch):
    """连续失败超过重试上限（4 次）后，原始异常应向上抛出。"""
    from openai import RateLimitError

    monkeypatch.setattr("time.sleep", lambda s: None)
    calls = {"n": 0}

    class FakeCompletions:
        def create(self, **kwargs):
            calls["n"] += 1
            raise RateLimitError("rate limited", response=_fake_httpx_response(429), body=None)

    class FakeClient:
        chat = type("Chat", (), {"completions": FakeCompletions()})()

    monkeypatch.setattr(llm, "_client", lambda session_id: FakeClient())
    try:
        llm._chat("prompt", _SID)
        assert False, "应抛出 RateLimitError"
    except RateLimitError:
        pass
    assert calls["n"] == 4  # 精确尝试 4 次（1 次首发 + 3 次重试）


def test_chat_non_retryable_error_raises_immediately(monkeypatch):
    """非可重试异常（如认证错误）应立即抛出，不触发重试。"""
    from openai import AuthenticationError

    calls = {"n": 0}

    class FakeCompletions:
        def create(self, **kwargs):
            calls["n"] += 1
            raise AuthenticationError("invalid key", response=_fake_httpx_response(401), body=None)

    class FakeClient:
        chat = type("Chat", (), {"completions": FakeCompletions()})()

    monkeypatch.setattr(llm, "_client", lambda session_id: FakeClient())
    try:
        llm._chat("prompt", _SID)
        assert False, "应抛出 AuthenticationError"
    except AuthenticationError:
        pass
    assert calls["n"] == 1  # 不应重试


def test_normalize_categories_single():
    assert llm.normalize_categories(["工具"], _SID) == {"工具": "工具"}


def test_normalize_categories(monkeypatch):
    monkeypatch.setattr(llm, "_chat", lambda p, uid: '{"工具": "工具", "常用": "工具"}')
    assert llm.normalize_categories(["工具", "常用"], _SID) == {"工具": "工具", "常用": "工具"}


def test_normalize_categories_bad_output(monkeypatch):
    monkeypatch.setattr(llm, "_chat", lambda p, uid: "乱码")
    cats = ["工具"]
    assert llm.normalize_categories(cats, _SID) == {"工具": "工具"}


def test_classify_items(monkeypatch):
    monkeypatch.setattr(llm, "_chat", lambda p, uid: '{"工具": ["http://a.com"], "": []}')
    mapping = llm.classify_items([("a", "http://a.com")], ["工具"], _SID)
    assert mapping == {"工具": ["http://a.com"]}


def test_classify_items_bad_output(monkeypatch):
    monkeypatch.setattr(llm, "_chat", lambda p, uid: "不是 JSON")
    assert llm.classify_items([("a", "http://a.com")], [], _SID) == {}


def test_quick_complete_truncates(monkeypatch):
    monkeypatch.setattr(
        llm, "_chat",
        lambda p, uid: '{"title": "' + "t" * 30 + '", "category": "' + "c" * 20 + '"}',
    )
    meta = llm.quick_complete("http://x.com", "content", [], _SID)
    from app.importers import display_width

    assert display_width(meta["title"]) <= llm.MAX_TITLE_WIDTH
    assert len(meta["category"]) <= llm.MAX_CATEGORY


def test_run_quick_complete_success(monkeypatch):
    bm_id = _add_bookmark(quick_status="pending")
    monkeypatch.setattr(llm, "fetch_text", lambda url: "页面正文")
    monkeypatch.setattr(llm, "fetch_meta_description", lambda url: None)
    monkeypatch.setattr(llm, "quick_complete",
                        lambda url, content, cats, uid: {"title": "补全标题", "category": "工具"})
    llm.run_quick_complete(bm_id)
    with DbSession(engine) as db:
        bm = db.get(Bookmark, bm_id)
        assert bm.title == "补全标题"
        cat = db.get(Category, bm.category_id)
        assert cat.name == "工具"
        assert bm.quick_status is None  # 补全结束清掉 pending 标记


def test_run_quick_complete_sets_description(monkeypatch):
    """描述：LLM 生成兜底（meta 抓不到时）；meta 抓到时优先用 meta。"""
    bm_id = _add_bookmark(quick_status="pending")
    monkeypatch.setattr(llm, "fetch_text", lambda url: "页面正文")
    monkeypatch.setattr(llm, "fetch_meta_description", lambda url: None)
    monkeypatch.setattr(llm, "quick_complete",
                        lambda url, content, cats, uid: {"title": "t", "category": "", "description": "LLM 一句话描述"})
    llm.run_quick_complete(bm_id)
    with DbSession(engine) as db:
        assert db.get(Bookmark, bm_id).description == "LLM 一句话描述"

    # meta 优先：同样流程下 fetch_meta_description 有返回时用 meta
    bm_id2 = _add_bookmark(url="http://meta.com", title="meta.com", quick_status="pending")
    monkeypatch.setattr(llm, "fetch_meta_description", lambda url: "meta 页面描述")
    llm.run_quick_complete(bm_id2)
    with DbSession(engine) as db:
        assert db.get(Bookmark, bm_id2).description == "meta 页面描述"


def test_run_quick_complete_reuses_category(monkeypatch):
    _ensure_user()
    with DbSession(engine) as db:
        db.add(Category(user_id=1, name="工具"))
        db.commit()
    bm_id = _add_bookmark(quick_status="pending")
    monkeypatch.setattr(llm, "fetch_text", lambda url: "正文")
    monkeypatch.setattr(llm, "fetch_meta_description", lambda url: None)
    monkeypatch.setattr(llm, "quick_complete",
                        lambda url, content, cats, uid: {"title": "t", "category": "工具"})
    llm.run_quick_complete(bm_id)
    with DbSession(engine) as db:
        cats = db.exec(select(Category)).all()
        assert len(cats) == 1  # 复用已有分类，不新建


def test_run_quick_complete_failure_keeps_title(monkeypatch):
    bm_id = _add_bookmark(quick_status="pending")

    def boom(url):
        raise RuntimeError("网络失败")

    monkeypatch.setattr(llm, "fetch_text", boom)
    llm.run_quick_complete(bm_id)  # 不应抛异常
    with DbSession(engine) as db:
        bm = db.get(Bookmark, bm_id)
        assert bm.title == "quick.com"
        assert bm.category_id is None


def test_run_quick_complete_clears_pending_on_failure(monkeypatch):
    """失败时清掉 pending 标记，前端轮询不会等到超时。"""
    bm_id = _add_bookmark()
    with DbSession(engine) as db:
        bm = db.get(Bookmark, bm_id)
        bm.quick_status = "pending"
        db.add(bm)
        db.commit()

    def boom(url):
        raise RuntimeError("网络失败")

    monkeypatch.setattr(llm, "fetch_text", boom)
    llm.run_quick_complete(bm_id)
    with DbSession(engine) as db:
        assert db.get(Bookmark, bm_id).quick_status is None


def test_run_quick_complete_skips_if_edited_during_pending(monkeypatch):
    """补全期间用户手动编辑（quick_status 被清）：LLM 结果不覆盖用户输入。"""
    bm_id = _add_bookmark()
    with DbSession(engine) as db:
        bm = db.get(Bookmark, bm_id)
        bm.quick_status = None  # 模拟编辑接口已清 pending
        bm.title = "用户改的标题"
        db.add(bm)
        db.commit()
    monkeypatch.setattr(llm, "fetch_text", lambda url: "正文")
    monkeypatch.setattr(llm, "fetch_meta_description", lambda url: None)
    monkeypatch.setattr(llm, "quick_complete",
                        lambda url, content, cats, uid: {"title": "LLM标题", "category": "工具"})
    llm.run_quick_complete(bm_id)
    with DbSession(engine) as db:
        bm = db.get(Bookmark, bm_id)
        assert bm.title == "用户改的标题"
        assert bm.category_id is None


def test_run_quick_complete_missing_bookmark(monkeypatch):
    monkeypatch.setattr(llm, "fetch_text", lambda url: "x")
    llm.run_quick_complete(99999)  # 不存在的书签，不应报错


def test_suggest_categories(monkeypatch):
    monkeypatch.setattr(llm, "_chat", lambda p, uid: '["技术开发", "生活服务", "工具"]')
    result = llm.suggest_categories(["a", "b"], ["工具"], _SID)
    assert result == ["技术开发", "生活服务"]  # 与现有分类同名的被过滤


def test_suggest_categories_empty_titles():
    assert llm.suggest_categories([], [], _SID) == []


# ── 补描述任务 ──

def test_quick_complete_description_truncated(monkeypatch):
    monkeypatch.setattr(
        llm, "_chat",
        lambda p, uid: '{"title": "t", "category": "c", "description": "' + "d" * 300 + '"}',
    )
    meta = llm.quick_complete("http://x.com", "content", [], _SID)
    assert len(meta["description"]) == llm.MAX_DESC


def test_describe_items(monkeypatch):
    monkeypatch.setattr(llm, "_chat", lambda p, uid: '{"http://a.com": "描述A", "http://b.com": "  "}')
    result = llm.describe_items([("http://a.com", "a", "正文"), ("http://b.com", "b", "")], _SID)
    assert result == {"http://a.com": "描述A"}  # 空描述被过滤


def _make_describe_job() -> int:
    from app.db import ImportJob

    with DbSession(engine) as db:
        job = ImportJob(user_id=1, job_type="describe")
        db.add(job)
        db.commit()
        db.refresh(job)
        return job.id


def test_run_describe_job_meta_and_llm(monkeypatch):
    """补描述：meta 优先、LLM 兜底、已有描述不动、进度与状态正确。"""
    from app.db import ImportJob

    _ensure_user()
    with DbSession(engine) as db:
        db.add(Bookmark(user_id=1, title="A", url="http://a.com"))
        db.add(Bookmark(user_id=1, title="B", url="http://b.com"))
        db.add(Bookmark(user_id=1, title="C", url="http://c.com", description="既有描述"))
        db.commit()
    job_id = _make_describe_job()
    monkeypatch.setattr(llm, "fetch_meta_description", lambda url: "meta A" if url.endswith("a.com") else None)
    monkeypatch.setattr(llm, "fetch_text", lambda url: f"{url} 正文")
    monkeypatch.setattr(llm, "describe_items", lambda items, sid: {"http://b.com": "LLM 描述 B"})
    llm.run_describe_job(job_id)
    with DbSession(engine) as db:
        rows = {b.url: b for b in db.exec(select(Bookmark)).all()}
        assert rows["http://a.com"].description == "meta A"
        assert rows["http://b.com"].description == "LLM 描述 B"
        assert rows["http://c.com"].description == "既有描述"
        job = db.get(ImportJob, job_id)
        assert job.status == "done" and job.processed == job.total == 2


def test_run_describe_job_missing_job():
    llm.run_describe_job(99999)  # 不存在的任务，不应报错


def test_run_describe_job_concurrent_batch(monkeypatch):
    """并发批量：20 条混合 meta 命中/未命中，全部正确落库，进度计数等于总数。"""
    from app.db import ImportJob

    _ensure_user()
    with DbSession(engine) as db:
        for i in range(20):
            db.add(Bookmark(user_id=1, title=f"T{i}", url=f"http://site{i:02d}.com"))
        db.commit()
    job_id = _make_describe_job()
    monkeypatch.setattr(llm, "fetch_meta_description",
                        lambda url: f"meta {url}" if int(url[11:13]) % 2 == 0 else None)
    monkeypatch.setattr(llm, "fetch_text", lambda url: f"{url} 正文")
    monkeypatch.setattr(llm, "describe_items",
                        lambda items, sid: {u: f"LLM {u}" for u, _, _ in items})
    llm.run_describe_job(job_id)
    with DbSession(engine) as db:
        rows = {b.url: b for b in db.exec(select(Bookmark)).all()}
        assert len(rows) == 20
        for i in range(20):
            url = f"http://site{i:02d}.com"
            expect = f"meta {url}" if i % 2 == 0 else f"LLM {url}"
            assert rows[url].description == expect, url
        job = db.get(ImportJob, job_id)
        assert job.status == "done" and job.processed == job.total == 20


def test_suggest_categories_bad_output(monkeypatch):
    monkeypatch.setattr(llm, "_chat", lambda p, uid: "不是 JSON")
    assert llm.suggest_categories(["a"], [], _SID) == []


def test_suggest_categories_caps_at_twelve_total(monkeypatch):
    """总分类数（现有+推荐）封顶 12 个：已有 10 个时最多再推荐 2 个。"""
    names = [f"分类{i}" for i in range(12)]
    monkeypatch.setattr(llm, "_chat", lambda p, uid: __import__("json").dumps(names))
    existing = [f"现有{i}" for i in range(10)]
    result = llm.suggest_categories(["a"], existing, _SID)
    assert len(result) == 2


def test_suggest_categories_no_quota_left(monkeypatch):
    """已有 ≥12 个分类时不再推荐，且不应调用 LLM。"""
    called = []
    monkeypatch.setattr(llm, "_chat", lambda p, uid: called.append(1) or "[]")
    existing = [f"现有{i}" for i in range(12)]
    result = llm.suggest_categories(["a"], existing, _SID)
    assert result == []
    assert called == []  # 配额为 0 时应短路，不发起 LLM 调用


def test_suggest_categories_default_quota(monkeypatch):
    """无现有分类时，默认推荐 5 个左右（受 LLM 输出数量与去重影响）。"""
    names = [f"分类{i}" for i in range(12)]
    monkeypatch.setattr(llm, "_chat", lambda p, uid: __import__("json").dumps(names))
    result = llm.suggest_categories(["a"], [], _SID)
    assert len(result) == 5


def test_classify_items_strict(monkeypatch):
    monkeypatch.setattr(llm, "_chat", lambda p, uid: '{"技术": ["http://a.com"], "非法分类": ["http://b.com"]}')
    result = llm.classify_items_strict([("a", "http://a.com"), ("b", "http://b.com")], ["技术", "生活"], _SID)
    assert result == {"技术": ["http://a.com"]}  # 非允许分类被丢弃


def test_classify_items_strict_unclassified(monkeypatch):
    monkeypatch.setattr(llm, "_chat", lambda p, uid: '{"": ["http://c.com"]}')
    result = llm.classify_items_strict([("c", "http://c.com")], ["技术"], _SID)
    assert result == {"": ["http://c.com"]}  # 空字符串表示未分类，允许通过


def test_classify_items_strict_bad_output(monkeypatch):
    monkeypatch.setattr(llm, "_chat", lambda p, uid: "不是 JSON")
    assert llm.classify_items_strict([("a", "http://a.com")], ["技术"], _SID) == {}


def test_run_reorganize_job_success(monkeypatch):
    """全量重分类：清空旧分类结构，按新清单归类全部书签。"""
    from app.db import ImportJob

    _ensure_user()
    with DbSession(engine) as db:
        old_cat = Category(user_id=1, name="旧分类")
        db.add(old_cat)
        db.commit()
        db.refresh(old_cat)
        db.add(Bookmark(user_id=1, title="A站", url="http://a.com", category_id=old_cat.id))
        db.add(Bookmark(user_id=1, title="B站", url="http://b.com"))
        job = ImportJob(user_id=1, total=2)
        db.add(job)
        db.commit()
        db.refresh(job)
        job_id = job.id

    monkeypatch.setattr(
        llm, "classify_items_strict",
        lambda items, cats, uid: {"技术": [u for _, u in items]},
    )
    llm.run_reorganize_job(job_id, ["技术", "生活"])

    with DbSession(engine) as db:
        cats = {c.name: c.id for c in db.exec(select(Category).where(Category.user_id == 1)).all()}
        assert set(cats.keys()) == {"技术", "生活"}  # 旧分类已被清空替换
        bms = db.exec(select(Bookmark).where(Bookmark.user_id == 1)).all()
        assert all(b.category_id == cats["技术"] for b in bms)
        job = db.get(ImportJob, job_id)
        assert job.status == "done"
        assert job.processed == 2


def test_run_reorganize_job_unmatched_stays_uncategorized(monkeypatch):
    """LLM 归类结果为空字符串（或不在允许列表内）时，书签保持未分类。"""
    from app.db import ImportJob

    _ensure_user()
    with DbSession(engine) as db:
        db.add(Bookmark(user_id=1, title="C站", url="http://c.com"))
        job = ImportJob(user_id=1, total=1)
        db.add(job)
        db.commit()
        db.refresh(job)
        job_id = job.id

    monkeypatch.setattr(llm, "classify_items_strict", lambda items, cats, uid: {})
    llm.run_reorganize_job(job_id, ["技术"])

    with DbSession(engine) as db:
        bm = db.exec(select(Bookmark).where(Bookmark.user_id == 1)).first()
        assert bm.category_id is None
        job = db.get(ImportJob, job_id)
        assert job.status == "done"


def test_run_reorganize_job_missing_job():
    llm.run_reorganize_job(99999, ["技术"])  # 任务不存在，不应报错


def test_run_reorganize_job_failure_marks_failed(monkeypatch):
    """分类阶段抛异常时，任务状态应落 failed 而非卡住。"""
    from app.db import ImportJob

    _ensure_user()
    with DbSession(engine) as db:
        db.add(Bookmark(user_id=1, title="D站", url="http://d.com"))
        job = ImportJob(user_id=1, total=1)
        db.add(job)
        db.commit()
        db.refresh(job)
        job_id = job.id

    def boom(items, cats, uid):
        raise RuntimeError("LLM 调用失败")

    monkeypatch.setattr(llm, "classify_items_strict", boom)
    llm.run_reorganize_job(job_id, ["技术"])  # 不应抛异常

    with DbSession(engine) as db:
        job = db.get(ImportJob, job_id)
        assert job.status == "failed"


def test_run_reorganize_job_failure_keeps_old_category_and_bookmark(monkeypatch):
    """数据安全核心场景：LLM 调用异常中断时，旧分类与书签原归类必须完整保留（不丢数据）。"""
    from app.db import ImportJob

    _ensure_user()
    with DbSession(engine) as db:
        old_cat = Category(user_id=1, name="旧分类")
        db.add(old_cat)
        db.commit()
        db.refresh(old_cat)
        old_cat_id = old_cat.id
        db.add(Bookmark(user_id=1, title="E站", url="http://e.com", category_id=old_cat_id))
        job = ImportJob(user_id=1, total=1)
        db.add(job)
        db.commit()
        db.refresh(job)
        job_id = job.id

    def boom(items, cats, uid):
        raise RuntimeError("网络中断")

    monkeypatch.setattr(llm, "classify_items_strict", boom)
    llm.run_reorganize_job(job_id, ["技术", "生活"])  # 不应抛异常

    with DbSession(engine) as db:
        # 旧分类仍存在（未被提前删除）
        old_cat = db.get(Category, old_cat_id)
        assert old_cat is not None
        assert old_cat.name == "旧分类"
        # 书签仍指向旧分类，未被置空
        bm = db.exec(select(Bookmark).where(Bookmark.user_id == 1, Bookmark.url == "http://e.com")).first()
        assert bm.category_id == old_cat_id
        job = db.get(ImportJob, job_id)
        assert job.status == "failed"


def test_run_reorganize_job_reuses_existing_category_by_name(monkeypatch):
    """预建分类阶段：同名旧分类应被复用（保留 id），而非删除重建。"""
    from app.db import ImportJob

    _ensure_user()
    with DbSession(engine) as db:
        old_cat = Category(user_id=1, name="工具")
        db.add(old_cat)
        db.commit()
        db.refresh(old_cat)
        old_cat_id = old_cat.id
        db.add(Bookmark(user_id=1, title="F站", url="http://f.com", category_id=old_cat_id))
        job = ImportJob(user_id=1, total=1)
        db.add(job)
        db.commit()
        db.refresh(job)
        job_id = job.id

    monkeypatch.setattr(llm, "classify_items_strict", lambda items, cats, uid: {"工具": [u for _, u in items]})
    llm.run_reorganize_job(job_id, ["工具", "技术"])

    with DbSession(engine) as db:
        # 「工具」分类应复用旧 id，而非删除重建
        cat = db.exec(select(Category).where(Category.user_id == 1, Category.name == "工具")).first()
        assert cat.id == old_cat_id
        bm = db.exec(select(Bookmark).where(Bookmark.user_id == 1, Bookmark.url == "http://f.com")).first()
        assert bm.category_id == old_cat_id


def test_run_reorganize_job_unmatched_keeps_old_category(monkeypatch):
    """未被 LLM 归入新清单的书签，保留原有分类而非置空（先分类后清空的核心保证）。"""
    from app.db import ImportJob

    _ensure_user()
    with DbSession(engine) as db:
        old_cat = Category(user_id=1, name="旧分类")
        db.add(old_cat)
        db.commit()
        db.refresh(old_cat)
        old_cat_id = old_cat.id
        db.add(Bookmark(user_id=1, title="G站", url="http://g.com", category_id=old_cat_id))
        job = ImportJob(user_id=1, total=1)
        db.add(job)
        db.commit()
        db.refresh(job)
        job_id = job.id

    # LLM 返回空字符串（未归类），不属于目标清单
    monkeypatch.setattr(llm, "classify_items_strict", lambda items, cats, uid: {"": [u for _, u in items]})
    llm.run_reorganize_job(job_id, ["技术"])

    with DbSession(engine) as db:
        bm = db.exec(select(Bookmark).where(Bookmark.user_id == 1, Bookmark.url == "http://g.com")).first()
        # 未匹配到新分类，保留原「旧分类」而非置空
        assert bm.category_id == old_cat_id
        job = db.get(ImportJob, job_id)
        assert job.status == "done"


def test_classify_job_chains_describe_after_success(monkeypatch):
    """导入分类完成后链式补描述任务（向量由 describe 任务结束后统一重建）。"""
    from app import embeddings
    from app.db import ImportJob, User

    with DbSession(engine) as db:
        u = User(email="chain-describe@test.com")
        db.add(u)
        db.commit()
        db.refresh(u)
        db.add(Bookmark(user_id=u.id, title="t", url="http://a.com"))
        job = ImportJob(user_id=u.id, status="processing", job_type="classify")
        db.add(job)
        db.commit()
        jid, uid = job.id, u.id
    monkeypatch.setattr(embeddings, "enabled", lambda: True)
    monkeypatch.setattr(llm, "classify_items", lambda items, cats, sid: {})
    monkeypatch.setattr(llm, "normalize_categories", lambda cats, sid: {c: c for c in cats})
    called = []
    monkeypatch.setattr(llm, "run_describe_job", lambda j: called.append(j))
    llm.run_classify_job(jid)
    with DbSession(engine) as db:
        assert db.get(ImportJob, jid).status == "done"
        describes = db.exec(
            select(ImportJob).where(ImportJob.user_id == uid, ImportJob.job_type == "describe")
        ).all()
        assert len(describes) == 1 and called == [describes[0].id]