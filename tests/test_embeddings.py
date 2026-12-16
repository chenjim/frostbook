"""语义搜索测试：向量打包/余弦/文本失效判定 + 搜索排序/索引任务/增删改挂钩（假 embedding，不出网）。"""
import pytest
from sqlmodel import Session as DbSession, select

from app import auth, embeddings
from app.db import Bookmark, BookmarkEmbedding, engine


def _login(client, codes, email):
    auth._ip_send.clear()
    auth._send_guard.clear()
    client.post("/login", data={"action": "send_code", "email": email}, follow_redirects=False)
    client.post("/login", data={"action": "login", "email": email, "code": codes[email]}, follow_redirects=False)


class _SyncThread:
    def __init__(self, target=None, args=(), daemon=None):
        self._target, self._args = target, args

    def start(self):
        self._target(*self._args)


class _SyncThreading:
    """替换模块内 threading 名字：后台任务同步执行，便于断言。"""

    Thread = _SyncThread


def _make_fake_embed(vmap):
    """按关键词（不区分大小写）返回向量的假 _embed_texts；未命中给确定性默认向量。"""

    def fake(texts):
        out = []
        for t in texts:
            vec = None
            for kw, v in vmap:
                if kw.lower() in t.lower():
                    vec = v
                    break
            out.append(list(vec) if vec else [0.0, 0.0, 1.0])
        return out

    return fake


@pytest.fixture
def embed_on(monkeypatch):
    """启用语义搜索并注入假 embedding 与同步线程。"""
    monkeypatch.setattr(embeddings, "enabled", lambda: True)
    monkeypatch.setattr(embeddings, "_embed_texts", _make_fake_embed([("Python", [1.0, 0.0, 0.0]), ("Java", [0.0, 1.0, 0.0])]))
    from app.routers import api

    monkeypatch.setattr(api, "threading", _SyncThreading)
    monkeypatch.setattr(embeddings, "threading", _SyncThreading)


@pytest.fixture(autouse=True)
def _no_net_describe(monkeypatch):
    """默认阻断单条补描述的网络调用：create_bookmark 挂钩 run_describe_bookmark 后，
    未显式打桩的测试不会发起真实抓取 / LLM 请求。测试内自行 setattr 可覆盖。"""
    from app import llm

    monkeypatch.setattr(llm, "fetch_meta_description", lambda url: None)
    monkeypatch.setattr(llm, "fetch_text", lambda url: None)
    monkeypatch.setattr(llm, "describe_items", lambda items, sid: {})


# ── 纯函数 ──

def test_pack_unpack_roundtrip():
    vec = [0.5, -0.25, 1.0, 0.125]
    blob = embeddings.pack_vector(vec)
    assert len(blob) == 16  # float32 × 4
    assert embeddings.unpack_vector(blob) == pytest.approx(vec)


def test_cosine():
    assert embeddings.cosine([1, 0], [1, 0]) == pytest.approx(1.0)
    assert embeddings.cosine([1, 0], [0, 1]) == pytest.approx(0.0)
    assert embeddings.cosine([1, 0], [-1, 0]) == pytest.approx(-1.0)
    assert embeddings.cosine([1, 0], [1]) == -1.0  # 维度不一致
    assert embeddings.cosine([0, 0], [1, 0]) == -1.0  # 零向量


def test_bookmark_text_and_hash():
    t1 = embeddings.bookmark_text("标题", "http://a.com", "描述")
    assert "标题" in t1 and "http://a.com" in t1 and "描述" in t1
    assert embeddings.bookmark_text("标题", "http://a.com") == "标题\nhttp://a.com"
    h1 = embeddings.text_hash(t1)
    assert h1 == embeddings.text_hash(t1)  # 稳定
    assert h1 != embeddings.text_hash(embeddings.bookmark_text("改后标题", "http://a.com", "描述"))


# ── API 与索引流程 ──

def test_semantic_search_ranking(client, _mock_mailer, embed_on):
    _login(client, _mock_mailer, "sem@test.com")
    for title, url in [("Python tutorial", "http://py.com"), ("Java manual", "http://java.com"), ("烹饪食谱", "http://food.com")]:
        r = client.post("/api/bookmarks", data={"title": title, "url": url, "category": "开发"})
        assert r.status_code == 200
    # 新增即同步建向量（embed_on 注入同步线程），3 条全部已索引
    r = client.post("/api/search/semantic", json={"q": "programming python"})
    assert r.status_code == 200
    data = r.json()
    titles = [x["title"] for x in data["results"]]
    assert titles[0] == "Python tutorial" and titles[1] == "Java manual"
    assert data["unindexed"] == 0
    assert data["results"][0]["score"] > data["results"][1]["score"]


def test_semantic_search_returns_description(client, _mock_mailer, embed_on):
    """语义搜索响应带 description（供 AI 卡片 hover 提示），无描述时为空串。"""
    from app.db import Bookmark

    _login(client, _mock_mailer, "sem-desc@test.com")
    client.post("/api/bookmarks", data={"title": "Python tutorial", "url": "http://py.com"})
    client.post("/api/bookmarks", data={"title": "Java manual", "url": "http://java.com"})
    with DbSession(engine) as db:
        bm = db.exec(select(Bookmark).where(Bookmark.url == "http://py.com")).first()
        bm.description = "Python 入门教程"
        db.add(bm)
        db.commit()
    data = client.post("/api/search/semantic", json={"q": "python"}).json()
    by_url = {x["url"]: x for x in data["results"]}
    assert by_url["http://py.com"]["description"] == "Python 入门教程"
    assert by_url["http://java.com"]["description"] == ""


def test_semantic_search_disabled(client, _mock_mailer):
    """未配置 EMBEDDING_MODEL 时接口拒绝，首页不显示 AI 按钮。"""
    _login(client, _mock_mailer, "off@test.com")
    r = client.post("/api/search/semantic", json={"q": "test"})
    assert r.status_code == 400
    r = client.post("/api/embeddings/reindex")
    assert r.status_code == 400
    # 断言 AI 结果区不存在（JS 中的选择器引用恒在，不受开关影响）
    assert 'id="ai-results"' not in client.get("/").text


def test_index_page_shows_ai_section_when_enabled(client, _mock_mailer, embed_on):
    _login(client, _mock_mailer, "on@test.com")
    assert 'id="ai-results"' in client.get("/").text


def test_reindex_fills_missing_and_idempotent(client, _mock_mailer, embed_on):
    _login(client, _mock_mailer, "reindex@test.com")
    with DbSession(engine) as db:
        db.add(Bookmark(user_id=1, title="Python tutorial", url="http://py.com"))
        db.add(Bookmark(user_id=1, title="Java manual", url="http://java.com"))
        db.commit()
    r = client.post("/api/embeddings/reindex")
    assert r.status_code == 200
    job_id = r.json()["job_id"]
    assert job_id is not None
    # 同步线程：返回时任务已跑完
    j = client.get(f"/api/import/jobs/{job_id}").json()
    assert j["status"] == "done" and j["processed"] == j["total"] == 2
    with DbSession(engine) as db:
        rows = db.exec(select(BookmarkEmbedding).where(BookmarkEmbedding.user_id == 1)).all()
        assert len(rows) == 2
    # 已全部索引：再触发返回 job_id=None
    r2 = client.post("/api/embeddings/reindex")
    assert r2.json()["job_id"] is None


def test_update_reembeds_and_delete_removes(client, _mock_mailer, embed_on):
    _login(client, _mock_mailer, "upd@test.com")
    r = client.post("/api/bookmarks", data={"title": "Python tutorial", "url": "http://py.com"})
    bm_id = r.json()["bookmark"]["id"]
    with DbSession(engine) as db:
        row = db.exec(select(BookmarkEmbedding).where(BookmarkEmbedding.bookmark_id == bm_id)).first()
        assert row is not None
        old_hash = row.text_hash
    # 改标题 → 同步重嵌，hash 变化
    r = client.put(f"/api/bookmarks/{bm_id}", data={"title": "Python advanced", "url": "http://py.com"})
    assert r.status_code == 200
    with DbSession(engine) as db:
        row = db.exec(select(BookmarkEmbedding).where(BookmarkEmbedding.bookmark_id == bm_id)).first()
        assert row is not None and row.text_hash != old_hash
        assert row.text_hash == embeddings.text_hash(embeddings.bookmark_text("Python advanced", "http://py.com"))
    # 软删 → 向量行删除
    r = client.delete(f"/api/bookmarks/{bm_id}")
    assert r.status_code == 200
    with DbSession(engine) as db:
        assert db.exec(select(BookmarkEmbedding).where(BookmarkEmbedding.bookmark_id == bm_id)).first() is None


def test_hard_delete_cascades_embedding(embed_on):
    """书签被硬删时数据库级联（FK ON DELETE CASCADE）清理向量行，兜底回收站清空等路径。"""
    from app.db import User

    with DbSession(engine) as db:
        u = User(email="casc@test.com")
        db.add(u)
        db.commit()
        db.refresh(u)
        bm = Bookmark(user_id=u.id, title="t", url="http://x.com")
        db.add(bm)
        db.commit()
        db.refresh(bm)
        bm_id = bm.id
        db.add(BookmarkEmbedding(bookmark_id=bm_id, user_id=u.id, model="m", dim=3,
                                 text_hash="h", vector=embeddings.pack_vector([1.0, 0.0, 0.0])))
        db.commit()
    with DbSession(engine) as db:
        db.delete(db.get(Bookmark, bm_id))
        db.commit()
    with DbSession(engine) as db:
        assert db.exec(select(BookmarkEmbedding)).all() == []


def test_embed_job_persists_progress_for_chained_job(embed_on):
    """链式创建的 embed 任务（total 缺省 0）跑完进度正确：回归 detached 对象赋值不落库导致 0/0。"""
    from app.db import ImportJob, User

    with DbSession(engine) as db:
        u = User(email="embed-progress@test.com")
        db.add(u)
        db.commit()
        db.refresh(u)
        db.add(Bookmark(user_id=u.id, title="Python tutorial", url="http://py.com"))
        db.add(Bookmark(user_id=u.id, title="Java manual", url="http://java.com"))
        job = ImportJob(user_id=u.id, status="pending", job_type="embed")
        db.add(job)
        db.commit()
        jid = job.id
    embeddings.run_embed_job(jid)
    with DbSession(engine) as db:
        j = db.get(ImportJob, jid)
        assert j.status == "done" and j.total == 2 and j.processed == 2


def test_embed_job_rebuilds_when_existing_rows(embed_on):
    """重建场景：用户已有向量行（如模型变更）时 run_embed_job 不得失败。

    回归：run_embed_job 内第二次 commit 会 expire 会话内 ORM 实例，rows 中的
    BookmarkEmbedding 在会话关闭后访问 .model 抛 DetachedInstanceError，任务被标 failed。
    """
    from app.db import BookmarkEmbedding, ImportJob, User

    with DbSession(engine) as db:
        u = User(email="embed-existing@test.com")
        db.add(u)
        db.commit()
        db.refresh(u)
        bm = Bookmark(user_id=u.id, title="Python tutorial", url="http://py.com")
        db.add(bm)
        db.commit()
        db.refresh(bm)
        # 预置旧模型向量行（测试环境当前模型为空串，必然判过期触发重建）
        db.add(BookmarkEmbedding(bookmark_id=bm.id, user_id=u.id, model="old-model", dim=3,
                                 text_hash="stale", vector=embeddings.pack_vector([1.0, 0.0, 0.0])))
        job = ImportJob(user_id=u.id, status="pending", job_type="embed")
        db.add(job)
        db.commit()
        jid, uid = job.id, u.id
    embeddings.run_embed_job(jid)
    with DbSession(engine) as db:
        j = db.get(ImportJob, jid)
        assert j.status == "done"
        row = db.exec(select(BookmarkEmbedding).where(BookmarkEmbedding.user_id == uid)).first()
        assert row is not None and row.model == ""  # 已按当前模型重建


def test_delete_account_removes_embeddings(client, _mock_mailer, embed_on):
    _login(client, _mock_mailer, "purge@test.com")
    client.post("/api/bookmarks", data={"title": "Python tutorial", "url": "http://py.com"})
    r = client.delete("/api/account")
    assert r.status_code == 200
    with DbSession(engine) as db:
        assert db.exec(select(BookmarkEmbedding)).all() == []


# ── reranker 两阶段精排 ──


def test_semantic_search_rerank_reorders(client, _mock_mailer, embed_on, monkeypatch):
    """reranker 启用：按 rerank 分数重排，覆盖余弦序。"""
    _login(client, _mock_mailer, "rr@test.com")
    for title, url in [("Python tutorial", "http://py.com"), ("Java manual", "http://java.com")]:
        client.post("/api/bookmarks", data={"title": title, "url": url, "category": "开发"})
    monkeypatch.setattr(embeddings, "reranker_enabled", lambda: True)
    # 余弦序是 [Python, Java]（见 test_semantic_search_ranking）；rerank 分数把 Java 排前
    monkeypatch.setattr(embeddings, "_rerank_scores", lambda q, docs: [0.1, 0.9])
    data = client.post("/api/search/semantic", json={"q": "programming python"}).json()
    titles = [x["title"] for x in data["results"]]
    assert titles == ["Java manual", "Python tutorial"]


def test_semantic_search_rerank_failure_falls_back(client, _mock_mailer, embed_on, monkeypatch):
    """rerank 抛异常：降级回余弦排序，搜索不报错。"""
    _login(client, _mock_mailer, "rerr@test.com")
    for title, url in [("Python tutorial", "http://py.com"), ("Java manual", "http://java.com")]:
        client.post("/api/bookmarks", data={"title": title, "url": url, "category": "开发"})
    monkeypatch.setattr(embeddings, "reranker_enabled", lambda: True)

    def boom(q, docs):
        raise RuntimeError("网关超时")

    monkeypatch.setattr(embeddings, "_rerank_scores", boom)
    r = client.post("/api/search/semantic", json={"q": "programming python"})
    assert r.status_code == 200
    titles = [x["title"] for x in r.json()["results"]]
    assert titles[0] == "Python tutorial"  # 余弦序兜底


def test_semantic_search_rerank_ties_keep_cosine_order(client, _mock_mailer, embed_on, monkeypatch):
    """rerank 同分：保持余弦序（决胜项不会落到 Bookmark 对象比较）。"""
    _login(client, _mock_mailer, "rtie@test.com")
    for title, url in [("Python tutorial", "http://py.com"), ("Java manual", "http://java.com")]:
        client.post("/api/bookmarks", data={"title": title, "url": url, "category": "开发"})
    monkeypatch.setattr(embeddings, "reranker_enabled", lambda: True)
    monkeypatch.setattr(embeddings, "_rerank_scores", lambda q, docs: [0.5, 0.5])
    data = client.post("/api/search/semantic", json={"q": "programming python"}).json()
    titles = [x["title"] for x in data["results"]]
    assert titles == ["Python tutorial", "Java manual"]


def test_rerank_scores_parses_gateway_response(monkeypatch):
    """解析网关 Jina 风格 /rerank 响应：按 index 回填同序分数，乱序/缺项给 0。"""
    class FakeResp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"results": [{"index": 1, "relevance_score": 0.8}, {"index": 0, "relevance_score": 0.2}]}

    monkeypatch.setattr(embeddings.httpx, "post", lambda url, **kw: FakeResp())
    monkeypatch.setattr(embeddings, "get_config", lambda: type(
        "C", (), {"reranker_model": "m", "reranker_base_url": "https://gw/v1/", "reranker_api_key": "k"})())
    assert embeddings._rerank_scores("q", ["a", "b", "c"]) == [0.2, 0.8, 0.0]


def test_semantic_search_returns_undescribed(client, _mock_mailer, embed_on):
    """语义搜索响应带 undescribed 计数（缺描述的书签数），前端据此显示补描述按钮。"""
    _login(client, _mock_mailer, "desc-count@test.com")
    client.post("/api/bookmarks", data={"title": "Python tutorial", "url": "http://py.com"})
    data = client.post("/api/search/semantic", json={"q": "python"}).json()
    assert data["undescribed"] == 1  # 手动添加无描述输入，全部缺描述


def test_describe_endpoint_and_idempotent(client, _mock_mailer, embed_on, monkeypatch):
    """POST /api/bookmarks/describe：起任务补描述；已齐全时不起任务（job_id=None）。"""
    from app import llm

    _login(client, _mock_mailer, "dsep@test.com")
    client.post("/api/bookmarks", data={"title": "Python tutorial", "url": "http://py.com"})
    monkeypatch.setattr(llm, "fetch_meta_description", lambda url: "Python 学习教程")
    monkeypatch.setattr(llm, "fetch_text", lambda url: "")
    r = client.post("/api/bookmarks/describe")
    assert r.status_code == 200
    job_id = r.json()["job_id"]
    assert job_id is not None
    j = client.get(f"/api/import/jobs/{job_id}").json()
    assert j["status"] == "done" and j["processed"] == j["total"] == 1
    with DbSession(engine) as db:
        assert db.exec(select(Bookmark)).first().description == "Python 学习教程"
    # 描述已齐全：再次触发不起任务
    r2 = client.post("/api/bookmarks/describe")
    assert r2.status_code == 200 and r2.json()["job_id"] is None


def test_describe_and_reindex_guard_running_job(client, _mock_mailer, embed_on, monkeypatch):
    """防重：用户已有进行中任务时，补描述/建索引返回 400；任务结束后恢复可用。"""
    from app import llm
    from app.db import ImportJob, User

    _login(client, _mock_mailer, "guard@test.com")
    client.post("/api/bookmarks", data={"title": "Python tutorial", "url": "http://py.com"})
    monkeypatch.setattr(llm, "fetch_meta_description", lambda url: "学习教程")
    monkeypatch.setattr(llm, "fetch_text", lambda url: "正文")
    with DbSession(engine) as db:
        uid = db.exec(select(User).where(User.email == "guard@test.com")).first().id
        # 直接塞一条无向量的书签，让建索引有实际工作（API 新增会同步建向量），才能走到防重检查
        db.add(Bookmark(user_id=uid, title="Java manual", url="http://java.com"))
        job = ImportJob(user_id=uid, status="processing", job_type="classify")
        db.add(job)
        db.commit()
        jid = job.id
    # 有进行中任务：两个触发入口都拒绝
    assert client.post("/api/bookmarks/describe").status_code == 400
    assert client.post("/api/embeddings/reindex").status_code == 400
    # 任务结束：补描述正常起任务并跑完
    with DbSession(engine) as db:
        j = db.get(ImportJob, jid)
        j.status = "done"
        db.add(j)
        db.commit()
    r = client.post("/api/bookmarks/describe")
    assert r.status_code == 200 and r.json()["job_id"] is not None
    j = client.get(f"/api/import/jobs/{r.json()['job_id']}").json()
    assert j["status"] == "done" and j["processed"] == j["total"] == 2


# ── 新增/还原路径的自动描述与向量维护 ──

def test_manual_add_describes_and_embeds(client, _mock_mailer, embed_on, monkeypatch):
    """手动新增：自动补描述（meta 优先）并在完成后重建向量。"""
    from app import llm

    _login(client, _mock_mailer, "madd@test.com")
    monkeypatch.setattr(llm, "fetch_meta_description", lambda url: "Python 官方教程站")
    client.post("/api/bookmarks", data={"title": "Python", "url": "http://py.org"})
    with DbSession(engine) as db:
        bm = db.exec(select(Bookmark).where(Bookmark.url == "http://py.org")).first()
        assert bm.description == "Python 官方教程站"
        row = db.exec(select(BookmarkEmbedding).where(BookmarkEmbedding.bookmark_id == bm.id)).first()
        assert row is not None  # 描述补完后链式重建了向量


def test_manual_add_describe_llm_fallback(client, _mock_mailer, embed_on, monkeypatch):
    """手动新增 meta 抓不到时，由 LLM 批量生成兜底描述。"""
    from app import llm

    _login(client, _mock_mailer, "madd2@test.com")
    monkeypatch.setattr(llm, "fetch_meta_description", lambda url: None)
    monkeypatch.setattr(llm, "fetch_text", lambda url: "正文节选")
    monkeypatch.setattr(llm, "describe_items", lambda items, sid: {items[0][0]: "一句话描述"})
    client.post("/api/bookmarks", data={"title": "X", "url": "http://x.org"})
    with DbSession(engine) as db:
        bm = db.exec(select(Bookmark).where(Bookmark.url == "http://x.org")).first()
        assert bm.description == "一句话描述"


def test_restore_trash_reembeds(client, _mock_mailer, embed_on):
    """回收站还原后重建语义向量（向量行随软删被移除）。"""
    _login(client, _mock_mailer, "restore@test.com")
    client.post("/api/bookmarks", data={"title": "Python", "url": "http://py.org"})
    with DbSession(engine) as db:
        bm_id = db.exec(select(Bookmark).where(Bookmark.url == "http://py.org")).first().id
    client.delete(f"/api/bookmarks/{bm_id}")
    with DbSession(engine) as db:
        assert db.exec(select(BookmarkEmbedding).where(BookmarkEmbedding.bookmark_id == bm_id)).first() is None
    client.post(f"/api/trash/{bm_id}/restore")
    with DbSession(engine) as db:
        assert db.exec(select(BookmarkEmbedding).where(BookmarkEmbedding.bookmark_id == bm_id)).first() is not None


def test_restore_all_rebuilds_embeddings(client, _mock_mailer, embed_on):
    """一键还原：链式 embed 任务批量重建被还原书签的向量。"""
    _login(client, _mock_mailer, "restore-all@test.com")
    client.post("/api/bookmarks", data={"title": "A", "url": "http://a.org"})
    client.post("/api/bookmarks", data={"title": "B", "url": "http://b.org"})
    with DbSession(engine) as db:
        ids = [b.id for b in db.exec(select(Bookmark)).all()]
    for i in ids:
        client.delete(f"/api/bookmarks/{i}")
    r = client.post("/api/trash/restore_all")
    assert r.status_code == 200 and r.json()["restored"] == 2
    with DbSession(engine) as db:
        n = sum(
            1 for i in ids
            if db.exec(select(BookmarkEmbedding).where(BookmarkEmbedding.bookmark_id == i)).first()
        )
        assert n == 2