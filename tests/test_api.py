"""书签 API 集成测试：导入 / CRUD / 快速添加 / 导出 / 用户隔离。"""
from app import auth

SAMPLE_HTML = """<!DOCTYPE NETSCAPE-Bookmark-file-1><DL><p>
<DT><H3>A</H3><DL><p>
<DT><A HREF="http://a.com">A 书签</A>
<DT><H3>B</H3><DL><p>
<DT><A HREF="http://b.com">B 书签</A>
</DL><p></DL><p>
<DT><A HREF="http://root.com">根书签</A>
</DL><p>""".encode("utf-8")


def _login(client, codes, email):
    auth._ip_send.clear()
    auth._send_guard.clear()
    client.post("/login", data={"action": "send_code", "email": email}, follow_redirects=False)
    client.post("/login", data={"action": "login", "email": email, "code": codes[email]}, follow_redirects=False)


def test_import_creates_bookmarks_and_job(client, _mock_mailer, monkeypatch):
    from app.routers import api

    monkeypatch.setattr(api, "run_classify_job", lambda job_id: None)
    _login(client, _mock_mailer, "import@test.com")
    resp = client.post("/api/import", files={"file": ("b.html", SAMPLE_HTML, "text/html")})
    assert resp.status_code == 200
    data = resp.json()
    assert data["new"] == 3
    assert data["job_id"] is not None
    page = client.get("/").text
    assert "A 书签" in page and "A-B" in page and "未分类" in page and "http://a.com" in page


def test_import_too_large(client, _mock_mailer, monkeypatch):
    from app.routers import api

    monkeypatch.setattr(api, "run_classify_job", lambda job_id: None)
    _login(client, _mock_mailer, "big@test.com")
    resp = client.post("/api/import", files={"file": ("big.html", b"x" * 1_000_001, "text/html")})
    assert resp.status_code == 413


def test_bookmark_crud(client, _mock_mailer):
    _login(client, _mock_mailer, "crud@test.com")
    r = client.post("/api/bookmarks",
                    data={"title": "标题", "url": "http://x.com", "category": "工具"})
    assert r.status_code == 200
    r = client.post("/api/bookmarks", data={"title": "重复", "url": "http://x.com"})
    assert r.status_code == 400
    r = client.put("/api/bookmarks/1", data={"title": "新标题", "url": "http://x.com", "category": "开发"})
    assert r.status_code == 200
    page = client.get("/").text
    assert "新标题" in page and "开发" in page
    assert "category-list" in page and '<option value="开发">' in page
    r = client.delete("/api/bookmarks/1")
    assert r.status_code == 200
    assert "新标题" not in client.get("/").text


def test_bookmark_bad_scheme(client, _mock_mailer):
    _login(client, _mock_mailer, "bad@test.com")
    r = client.post("/api/bookmarks", data={"title": "x", "url": "javascript:alert(1)"})
    assert r.status_code == 400


def test_quick_add(client, _mock_mailer, monkeypatch):
    from app.routers import api

    monkeypatch.setattr(api, "run_quick_complete", lambda bookmark_id: None)
    _login(client, _mock_mailer, "quick@test.com")
    r = client.post("/api/bookmarks/quick", data={"url": "http://quick.com"})
    assert r.status_code == 200
    assert r.json()["pending"] is True
    # 返回完整书签数据，供前端局部插入卡片
    bm = r.json()["bookmark"]
    assert bm["title"] == "quick.com" and bm["category"] is None and bm["category_id"] is None
    page = client.get("/").text
    assert "quick.com" in page


def test_create_bookmark_returns_full_data(client, _mock_mailer):
    """新增/编辑接口返回完整书签数据（含分类名），前端据此做局部 DOM 更新。"""
    _login(client, _mock_mailer, "full-data@test.com")
    r = client.post("/api/bookmarks", data={"title": "标题", "url": "http://fd.com", "category": "工具"})
    assert r.status_code == 200
    bm = r.json()["bookmark"]
    assert bm["title"] == "标题" and bm["url"] == "http://fd.com"
    assert bm["category"] == "工具" and bm["category_id"] is not None
    r2 = client.put(f"/api/bookmarks/{bm['id']}", data={"title": "新题", "url": "http://fd.com", "category": "开发"})
    assert r2.status_code == 200
    bm2 = r2.json()["bookmark"]
    assert bm2["title"] == "新题" and bm2["category"] == "开发"
    # hover 提示显示描述：新增时无描述（前端回退显示 URL），编辑表单提交描述后随响应返回
    assert bm["description"] is None
    r3 = client.put(f"/api/bookmarks/{bm['id']}", data={"title": "新题2", "url": "http://fd.com", "category": "开发", "description": "表单改过的描述"})
    assert r3.json()["bookmark"]["description"] == "表单改过的描述"
    # 首页卡片 hover 提示用描述（无描述时回退 URL）
    page = client.get("/").text
    assert 'title="表单改过的描述"' in page


def test_quick_status(client, _mock_mailer, monkeypatch):
    """快速添加补全状态轮询端点：pending → done 携带最新书签数据；不存在/越权 404。"""
    from app.routers import api

    monkeypatch.setattr(api, "run_quick_complete", lambda bookmark_id: None)
    _login(client, _mock_mailer, "qstatus@test.com")
    r = client.post("/api/bookmarks/quick", data={"url": "http://qs.com"})
    bm_id = r.json()["bookmark"]["id"]
    # 初始为 pending（quick_add 事务内落库，线程未执行也一致）
    assert client.get(f"/api/bookmarks/{bm_id}/quick-status").json() == {"status": "pending", "bookmark": None}
    # 模拟后台补全完成：清 pending 并更新标题/分类
    from sqlmodel import Session as DbSession, select

    from app.db import Bookmark, Category, engine

    with DbSession(engine) as db:
        bm = db.get(Bookmark, bm_id)
        cat = Category(user_id=bm.user_id, name="工具", sort_order=0)
        db.add(cat)
        db.flush()
        bm.quick_status = None
        bm.title = "补全标题"
        bm.description = "自动补全的描述"
        bm.category_id = cat.id
        db.add(bm)
        db.commit()
    j = client.get(f"/api/bookmarks/{bm_id}/quick-status").json()
    assert j["status"] == "done"
    assert j["bookmark"]["title"] == "补全标题" and j["bookmark"]["category"] == "工具"
    # 死链弹窗编辑回填描述依赖此契约：quick-status 必须携带 description
    assert j["bookmark"]["description"] == "自动补全的描述"
    # 越权：其他用户 404
    _login(client, _mock_mailer, "other-qstatus@test.com")
    assert client.get(f"/api/bookmarks/{bm_id}/quick-status").status_code == 404
    # 不存在 404
    assert client.get("/api/bookmarks/99999/quick-status").status_code == 404


def test_edit_clears_quick_pending(client, _mock_mailer, monkeypatch):
    """编辑补全中的快速添加书签：清掉 pending，后台 LLM 结果不再覆盖用户输入。"""
    from app.routers import api

    monkeypatch.setattr(api, "run_quick_complete", lambda bookmark_id: None)
    _login(client, _mock_mailer, "edit-pending@test.com")
    r = client.post("/api/bookmarks/quick", data={"url": "http://ep.com"})
    bm_id = r.json()["bookmark"]["id"]
    # 编辑后 pending 被清除，状态端点直接返回 done
    r2 = client.put(f"/api/bookmarks/{bm_id}", data={"title": "用户标题", "url": "http://ep.com", "category": "工具"})
    assert r2.status_code == 200
    j = client.get(f"/api/bookmarks/{bm_id}/quick-status").json()
    assert j["status"] == "done"
    assert j["bookmark"]["title"] == "用户标题"


def test_export(client, _mock_mailer):
    _login(client, _mock_mailer, "export@test.com")
    client.post("/api/bookmarks", data={"title": "导出书签", "url": "http://export.com", "category": "工具"})
    r = client.get("/api/export?format=html")
    assert r.status_code == 200
    assert "导出书签" in r.text and "NETSCAPE" in r.text
    rj = client.get("/api/export?format=json")
    assert rj.status_code == 200
    assert "http://export.com" in rj.text
    rb = client.get("/api/export?format=xml")
    assert rb.status_code == 400


def test_user_isolation(client, _mock_mailer):
    _login(client, _mock_mailer, "a@iso.com")
    client.post("/api/bookmarks", data={"title": "A的书签", "url": "http://a-iso.com", "category": "A组"})
    _login(client, _mock_mailer, "b@iso.com")
    page = client.get("/").text
    assert "A的书签" not in page
    assert "A组" not in page
    assert "a-iso.com" not in client.get("/api/export?format=json").text


def test_rename_category(client, _mock_mailer):
    _login(client, _mock_mailer, "ren@test.com")
    client.post("/api/bookmarks", data={"title": "书签", "url": "http://ren.com", "category": "旧名"})
    from sqlmodel import Session as DbSession, select

    from app.db import Category, engine

    with DbSession(engine) as db:
        cat = db.exec(select(Category)).first()
        cat_id = cat.id
    r = client.put(f"/api/categories/{cat_id}", data={"name": "新名"})
    assert r.status_code == 200
    page = client.get("/").text
    assert "新名" in page and "旧名" not in page


def test_rename_category_validation(client, _mock_mailer):
    from sqlmodel import Session as DbSession, select

    from app.db import Category, engine

    _login(client, _mock_mailer, "renv@test.com")
    client.post("/api/bookmarks", data={"title": "a", "url": "http://a-ren.com", "category": "工具"})
    client.post("/api/bookmarks", data={"title": "b", "url": "http://b-ren.com", "category": "开发"})
    with DbSession(engine) as db:
        cats = {c.name: c.id for c in db.exec(select(Category)).all()}
    assert client.put(f"/api/categories/{cats['工具']}", data={"name": "   "}).status_code == 400
    assert client.put(f"/api/categories/{cats['工具']}", data={"name": "开发"}).status_code == 400
    assert client.put(f"/api/categories/{cats['工具']}", data={"name": "一二三四五六七八九十一"}).status_code == 400
    assert client.put("/api/categories/99999", data={"name": "x"}).status_code == 404
    # 仍为旧名（校验失败不落库）
    page = client.get("/").text
    assert "工具" in page and "开发" in page


def test_rename_category_isolation(client, _mock_mailer):
    from sqlmodel import Session as DbSession, select

    from app.db import Category, engine

    _login(client, _mock_mailer, "a-iso-ren@test.com")
    client.post("/api/bookmarks", data={"title": "A", "url": "http://a-ren2.com", "category": "A组"})
    with DbSession(engine) as db:
        cat_id = db.exec(select(Category)).first().id
    _login(client, _mock_mailer, "b-iso-ren@test.com")
    assert client.put(f"/api/categories/{cat_id}", data={"name": "入侵"}).status_code == 404


def test_reorganize_suggest_empty(client, _mock_mailer):
    _login(client, _mock_mailer, "reorg-empty@test.com")
    r = client.post("/api/reorganize/suggest")
    assert r.status_code == 200
    data = r.json()
    assert data == {"existing": [], "suggested": [], "total_bookmarks": 0}


def test_reorganize_suggest_with_bookmarks(client, _mock_mailer, monkeypatch):
    from app.routers import api

    monkeypatch.setattr(api, "suggest_categories", lambda titles, existing, session_id: ["技术开发", "生活服务"])
    _login(client, _mock_mailer, "reorg-suggest@test.com")
    client.post("/api/bookmarks", data={"title": "a", "url": "http://a-reorg.com", "category": "工具"})
    r = client.post("/api/reorganize/suggest")
    assert r.status_code == 200
    data = r.json()
    assert data["existing"] == ["工具"]
    assert data["suggested"] == ["技术开发", "生活服务"]
    assert data["total_bookmarks"] == 1


def test_reorganize_start_validation(client, _mock_mailer):
    _login(client, _mock_mailer, "reorg-val@test.com")
    # 无书签时拒绝
    r = client.post("/api/reorganize/start", json={"categories": ["A"]})
    assert r.status_code == 400
    client.post("/api/bookmarks", data={"title": "a", "url": "http://a-val.com"})
    # 空分类列表拒绝
    r = client.post("/api/reorganize/start", json={"categories": []})
    assert r.status_code == 400
    # 超过 20 个分类拒绝
    r = client.post("/api/reorganize/start", json={"categories": [f"c{i}" for i in range(21)]})
    assert r.status_code == 400


def test_reorganize_start_success(client, _mock_mailer, monkeypatch):
    from app.routers import api

    monkeypatch.setattr(api, "run_reorganize_job", lambda job_id, cats: None)
    _login(client, _mock_mailer, "reorg-start@test.com")
    client.post("/api/bookmarks", data={"title": "a", "url": "http://a-start.com", "category": "工具"})
    r = client.post("/api/reorganize/start", json={"categories": ["工具", "技术开发", "技术开发"]})
    assert r.status_code == 200
    data = r.json()
    assert data["ok"] is True
    assert data["job_id"] is not None
    # 任务已创建为 reorganize 类型
    from sqlmodel import Session as DbSession

    from app.db import ImportJob, engine

    with DbSession(engine) as db:
        job = db.get(ImportJob, data["job_id"])
        assert job.job_type == "reorganize"


def test_reorganize_start_rejected_when_job_running(client, _mock_mailer, monkeypatch):
    """已有后台任务进行中时拒绝再启动全量整理（与补描述/建索引保持同一防重规则）。"""
    from app.routers import api

    monkeypatch.setattr(api, "run_reorganize_job", lambda job_id, cats: None)
    _login(client, _mock_mailer, "reorg-busy@test.com")
    client.post("/api/bookmarks", data={"title": "a", "url": "http://a-busy.com"})
    from sqlmodel import Session as DbSession

    from app.db import ImportJob, engine

    with DbSession(engine) as db:
        db.add(ImportJob(user_id=1, status="processing", job_type="describe", total=1))
        db.commit()
    r = client.post("/api/reorganize/start", json={"categories": ["工具"]})
    assert r.status_code == 400
    assert "后台任务" in r.json()["detail"]


def test_edit_url_refreshes_icon(client, _mock_mailer):
    """编辑书签变更 URL 时同步刷新站点图标，避免沿用旧站点 favicon。"""
    _login(client, _mock_mailer, "edit-icon@test.com")
    r = client.post("/api/bookmarks", data={"title": "旧站", "url": "http://old-site.com"})
    bm_id = r.json()["bookmark"]["id"]
    assert r.json()["bookmark"]["icon"] == "/api/favicon/old-site.com"
    r2 = client.put(f"/api/bookmarks/{bm_id}", data={"title": "旧站", "url": "http://new-site.com", "category": ""})
    assert r2.status_code == 200
    assert r2.json()["bookmark"]["icon"] == "/api/favicon/new-site.com"


def test_migrate_icons(client, _mock_mailer):
    from sqlmodel import Session as DbSession, select

    from app import main
    from app.db import Bookmark, engine

    _login(client, _mock_mailer, "migrate@test.com")
    with DbSession(engine) as db:
        db.add(Bookmark(user_id=1, title="旧图标", url="http://old.com",
                        icon="https://www.google.com/s2/favicons?domain=old.com&sz=64"))
        db.add(Bookmark(user_id=1, title="带www", url="http://www.baidu.com/x",
                        icon="/api/favicon/www.baidu.com"))
        db.commit()
    main.migrate_icons()
    with DbSession(engine) as db:
        icons = {b.title: b.icon for b in db.exec(select(Bookmark)).all()}
    assert icons["旧图标"] == "/api/favicon/old.com"
    assert icons["带www"] == "/api/favicon/baidu.com"
    # 幂等：再次执行不报错且不重复改写
    main.migrate_icons()
    with DbSession(engine) as db:
        icons = {b.title: b.icon for b in db.exec(select(Bookmark)).all()}
    assert icons["旧图标"] == "/api/favicon/old.com"
    assert icons["带www"] == "/api/favicon/baidu.com"


def _bm_ids(db):
    from app.db import Bookmark

    from sqlmodel import select

    return {b.title: b.id for b in db.exec(select(Bookmark)).all()}


# ---------- 拖动排序：分类 / 书签（组内、跨组） ----------


def test_reorder_categories(client, _mock_mailer):
    import re

    from sqlmodel import Session as DbSession, select

    from app.db import Category, engine

    _login(client, _mock_mailer, "cat-order@test.com")
    for i, name in enumerate(("甲", "乙", "丙")):
        client.post("/api/bookmarks", data={"title": f"书{i}", "url": f"http://cat{i}.com", "category": name})
    with DbSession(engine) as db:
        ids = {c.name: c.id for c in db.exec(select(Category)).all()}
    order = [ids["丙"], ids["甲"], ids["乙"]]
    r = client.put("/api/categories/order", json={"order": order})
    assert r.status_code == 200
    with DbSession(engine) as db:
        so = {c.id: c.sort_order for c in db.exec(select(Category)).all()}
    assert [so[i] for i in order] == [0, 1, 2]
    # 页面按新顺序渲染分组（未分类置底，此处无）
    page = client.get("/").text
    assert re.findall(r'<section class="group" data-name="([^"]*)"', page) == ["丙", "甲", "乙"]


def test_reorder_categories_rejects_mismatch(client, _mock_mailer):
    from sqlmodel import Session as DbSession, select

    from app.db import Category, engine

    _login(client, _mock_mailer, "cat-order-bad@test.com")
    client.post("/api/bookmarks", data={"title": "a", "url": "http://c0.com", "category": "甲"})
    client.post("/api/bookmarks", data={"title": "b", "url": "http://c1.com", "category": "乙"})
    with DbSession(engine) as db:
        ids = [c.id for c in db.exec(select(Category)).all()]
    assert client.put("/api/categories/order", json={"order": [999]}).status_code == 400
    assert client.put("/api/categories/order", json={"order": ids + [999]}).status_code == 400
    assert client.put("/api/categories/order", json={"order": []}).status_code == 400


def test_reorder_bookmarks_in_group(client, _mock_mailer):
    from sqlmodel import Session as DbSession, select

    from app.db import Bookmark, Category, engine

    _login(client, _mock_mailer, "bm-order@test.com")
    for t in ("a", "b", "c"):
        client.post("/api/bookmarks", data={"title": t, "url": f"http://{t}-ord.com", "category": "组"})
    with DbSession(engine) as db:
        bm = _bm_ids(db)
        cat_id = db.exec(select(Category)).first().id
    order = [bm["c"], bm["a"], bm["b"]]
    assert client.put("/api/bookmarks/order", json={"category_id": cat_id, "order": order}).status_code == 200
    with DbSession(engine) as db:
        so = {b.id: b.sort_order for b in db.exec(select(Bookmark)).all()}
    assert [so[i] for i in order] == [0, 1, 2]
    # 全量校验失败：缺 id / 多 id / 分类不存在
    assert client.put("/api/bookmarks/order", json={"category_id": cat_id, "order": order[:-1]}).status_code == 400
    assert client.put("/api/bookmarks/order", json={"category_id": cat_id, "order": order + [99999]}).status_code == 400
    assert client.put("/api/bookmarks/order", json={"category_id": 99999, "order": order}).status_code == 404


def test_reorder_bookmarks_uncategorized(client, _mock_mailer):
    from sqlmodel import Session as DbSession, select

    from app.db import Bookmark, engine

    _login(client, _mock_mailer, "bm-order-none@test.com")
    for t in ("x", "y"):
        client.post("/api/bookmarks", data={"title": t, "url": f"http://{t}-none.com"})
    with DbSession(engine) as db:
        bm = _bm_ids(db)
    order = [bm["y"], bm["x"]]
    assert client.put("/api/bookmarks/order", json={"category_id": None, "order": order}).status_code == 200
    with DbSession(engine) as db:
        so = {b.id: b.sort_order for b in db.exec(select(Bookmark)).all()}
    assert [so[i] for i in order] == [0, 1]


def test_move_bookmark_cross_group(client, _mock_mailer):
    from sqlmodel import Session as DbSession, select

    from app.db import Bookmark, Category, engine

    _login(client, _mock_mailer, "bm-move@test.com")
    for t, cat in (("a1", "A"), ("a2", "A"), ("b1", "B"), ("b2", "B")):
        client.post("/api/bookmarks", data={"title": t, "url": f"http://{t}.com", "category": cat})
    with DbSession(engine) as db:
        bm = _bm_ids(db)
        cats = {c.name: c.id for c in db.exec(select(Category)).all()}
    r = client.put("/api/bookmarks/move",
                   json={"bookmark_id": bm["a1"], "to_category_id": cats["B"], "to_index": 1})
    assert r.status_code == 200
    with DbSession(engine) as db:
        rows = db.exec(select(Bookmark).where(Bookmark.category_id == cats["B"]).order_by(Bookmark.sort_order)).all()
        assert [b.title for b in rows] == ["b1", "a1", "b2"]
        assert [b.sort_order for b in rows] == [0, 1, 2]
        a_rows = db.exec(select(Bookmark).where(Bookmark.category_id == cats["A"]).order_by(Bookmark.sort_order)).all()
        assert [b.title for b in a_rows] == ["a2"]
        assert a_rows[0].sort_order == 0
        assert _bm_ids(db)["a1"]  # 仍在
    client.get("/")  # 渲染无异常


def test_move_bookmark_within_group(client, _mock_mailer):
    from sqlmodel import Session as DbSession

    from app.db import Bookmark, Category, engine

    _login(client, _mock_mailer, "bm-move-same@test.com")
    for t in ("c1", "c2", "c3"):
        client.post("/api/bookmarks", data={"title": t, "url": f"http://{t}.com", "category": "组"})
    with DbSession(engine) as db:
        from sqlmodel import select

        bm = _bm_ids(db)
        cat_id = db.exec(select(Category)).first().id
    assert client.put("/api/bookmarks/move",
                      json={"bookmark_id": bm["c3"], "to_category_id": cat_id, "to_index": 0}).status_code == 200
    with DbSession(engine) as db:
        from sqlmodel import select

        rows = db.exec(select(Bookmark).order_by(Bookmark.sort_order)).all()
    assert [b.title for b in rows] == ["c3", "c1", "c2"]


def test_move_bookmark_index_clamped(client, _mock_mailer):
    from sqlmodel import Session as DbSession

    from app.db import Bookmark, Category, engine

    _login(client, _mock_mailer, "bm-move-clamp@test.com")
    client.post("/api/bookmarks", data={"title": "a1", "url": "http://cl1.com", "category": "A"})
    client.post("/api/bookmarks", data={"title": "b1", "url": "http://cl2.com", "category": "B"})
    with DbSession(engine) as db:
        from sqlmodel import select

        bm = _bm_ids(db)
        cats = {c.name: c.id for c in db.exec(select(Category)).all()}
    assert client.put("/api/bookmarks/move",
                      json={"bookmark_id": bm["a1"], "to_category_id": cats["B"], "to_index": 999}).status_code == 200
    with DbSession(engine) as db:
        from sqlmodel import select

        rows = db.exec(select(Bookmark).order_by(Bookmark.sort_order)).all()
    assert [b.title for b in rows] == ["b1", "a1"]


def test_move_bookmark_validation(client, _mock_mailer):
    from sqlmodel import Session as DbSession, select

    from app.db import Bookmark, engine

    _login(client, _mock_mailer, "bm-move-bad@test.com")
    client.post("/api/bookmarks", data={"title": "a", "url": "http://mv-a.com", "category": "A"})
    with DbSession(engine) as db:
        bm_id = db.exec(select(Bookmark)).first().id
    assert client.put("/api/bookmarks/move",
                      json={"bookmark_id": 99999, "to_category_id": None, "to_index": 0}).status_code == 404
    assert client.put("/api/bookmarks/move",
                      json={"bookmark_id": bm_id, "to_category_id": 99999, "to_index": 0}).status_code == 404
    # 回收站内书签不可移动
    client.delete(f"/api/bookmarks/{bm_id}")
    assert client.put("/api/bookmarks/move",
                      json={"bookmark_id": bm_id, "to_category_id": None, "to_index": 0}).status_code == 404


def test_move_bookmark_isolation(client, _mock_mailer):
    from sqlmodel import Session as DbSession, select

    from app.db import Bookmark, Category, engine

    _login(client, _mock_mailer, "bm-move-a@test.com")
    client.post("/api/bookmarks", data={"title": "A", "url": "http://iso-mv.com", "category": "A组"})
    with DbSession(engine) as db:
        bm_id = db.exec(select(Bookmark)).first().id
        cat_id = db.exec(select(Category)).first().id
    _login(client, _mock_mailer, "bm-move-b@test.com")
    assert client.put("/api/bookmarks/move",
                      json={"bookmark_id": bm_id, "to_category_id": None, "to_index": 0}).status_code == 404
    # 目标分类属于他人 → 404
    assert client.put("/api/bookmarks/move",
                      json={"bookmark_id": bm_id, "to_category_id": cat_id, "to_index": 0}).status_code == 404


# ---------- 危险操作：清空书签 / 删除账号 ----------


def test_clear_bookmarks(client, _mock_mailer):
    """清空书签：本人全部书签与分类物理删除，含回收站；账号保留。"""
    from sqlmodel import Session as DbSession, select

    from app.db import Bookmark, Category, User, engine

    _login(client, _mock_mailer, "clear-bm@test.com")
    client.post("/api/bookmarks", data={"title": "a", "url": "http://clr-a.com", "category": "组"})
    client.post("/api/bookmarks", data={"title": "b", "url": "http://clr-b.com", "category": "组"})
    with DbSession(engine) as db:
        uid = db.exec(select(User).where(User.email == "clear-bm@test.com")).first().id
        first_id = db.exec(select(Bookmark).order_by(Bookmark.id)).first().id
    # 一条移入回收站，验证清空含回收站
    assert client.delete(f"/api/bookmarks/{first_id}").status_code == 200

    assert client.delete("/api/bookmarks").status_code == 200
    with DbSession(engine) as db:
        assert db.exec(select(Bookmark).where(Bookmark.user_id == uid)).all() == []
        assert db.exec(select(Category).where(Category.user_id == uid)).all() == []
    # 账号仍在、仍可访问
    assert client.get("/", follow_redirects=False).status_code == 200


def test_self_delete_account(client, _mock_mailer):
    """删除账号：本人全部数据物理删除、cookie 清除、原邮箱可重新注册。"""
    from sqlmodel import Session as DbSession, select

    from app.db import Bookmark, Category, Session as SessionModel, User, engine

    _login(client, _mock_mailer, "self-del@test.com")
    client.post("/api/bookmarks", data={"title": "a", "url": "http://self-del.com", "category": "组"})
    with DbSession(engine) as db:
        uid = db.exec(select(User).where(User.email == "self-del@test.com")).first().id

    r = client.delete("/api/account")
    assert r.status_code == 200 and r.json()["ok"] is True
    with DbSession(engine) as db:
        assert db.get(User, uid) is None
        assert db.exec(select(Bookmark).where(Bookmark.user_id == uid)).all() == []
        assert db.exec(select(Category).where(Category.user_id == uid)).all() == []
        assert db.exec(select(SessionModel).where(SessionModel.user_id == uid)).all() == []

    # cookie 已清、旧 session 失效（未登录访问首页渲染默认书签预览版）
    page = client.get("/", follow_redirects=False)
    assert page.status_code == 200 and "仅供预览" in page.text
    # 原邮箱可重新注册为全新账号
    _login(client, _mock_mailer, "self-del@test.com")
    with DbSession(engine) as db:
        rows = db.exec(select(User).where(User.email == "self-del@test.com")).all()
        assert len(rows) == 1
        # 新账号为空的证明：id 虽可能被 SQLite 复用，但原数据已全数清除
        assert db.exec(select(Bookmark).where(Bookmark.user_id == rows[0].id)).all() == []


def test_fail_stale_jobs_marks_residue_failed():
    """启动清理：重启后不存在后台线程，残留的 pending/processing 任务标为 failed（防进度条卡死与防重误挡）。"""
    from sqlmodel import Session as DbSession

    from app.db import ImportJob, User, _fail_stale_jobs, engine

    with DbSession(engine) as db:
        u = User(email="stale-jobs@test.com")
        db.add(u)
        db.commit()
        db.refresh(u)
        job = ImportJob(user_id=u.id, status="processing", job_type="describe")
        db.add(job)
        db.commit()
        jid = job.id
    _fail_stale_jobs()
    with DbSession(engine) as db:
        assert db.get(ImportJob, jid).status == "failed"

def test_bookmark_description_optional_field(client, _mock_mailer):
    """新增/编辑书签的可选描述：传入落库并随响应返回，留空即清除，超长截断。"""
    from sqlmodel import Session as DbSession

    from app.db import Bookmark, engine
    from app.llm import MAX_DESC

    _login(client, _mock_mailer, "desc-field@test.com")
    # 新增带描述
    r = client.post("/api/bookmarks", data={"title": "带描述", "url": "http://d1.com", "description": "一句话描述"})
    assert r.status_code == 200
    bm_id = r.json()["bookmark"]["id"]
    assert r.json()["bookmark"]["description"] == "一句话描述"
    # 编辑改描述
    r = client.put(f"/api/bookmarks/{bm_id}", data={"title": "带描述", "url": "http://d1.com", "description": "改后描述"})
    assert r.status_code == 200
    assert r.json()["bookmark"]["description"] == "改后描述"
    # 编辑留空即清除
    r = client.put(f"/api/bookmarks/{bm_id}", data={"title": "带描述", "url": "http://d1.com", "description": ""})
    assert r.status_code == 200
    with DbSession(engine) as db:
        assert db.get(Bookmark, bm_id).description is None
    # 超长截断到 MAX_DESC
    r = client.post("/api/bookmarks", data={"title": "长描述", "url": "http://d2.com", "description": "描" * 300})
    assert r.status_code == 200
    assert len(r.json()["bookmark"]["description"]) == MAX_DESC
