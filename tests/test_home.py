"""首页（默认书签 / about）路由测试。"""
from app import defaults


def _login(client, codes, email="a@test.com"):
    client.post("/login", data={"action": "send_code", "email": email}, follow_redirects=False)
    resp = client.post("/login", data={"action": "login", "email": email, "code": codes[email]},
                       follow_redirects=False)
    assert resp.status_code == 303


def test_anonymous_root_shows_default_bookmarks(client):
    resp = client.get("/")
    assert resp.status_code == 200
    for g in defaults.DEFAULT_BOOKMARKS:
        assert g["name"] in resp.text
        for b in g["bookmarks"]:
            assert b["url"] in resp.text
    # 只读：不应出现新增/导入/删除等管理控件
    assert "btn-add" not in resp.text
    assert "btn-import" not in resp.text
    assert 'data-act="edit"' not in resp.text
    assert 'data-act="del"' not in resp.text
    # 应出现登录入口
    assert "/login" in resp.text


def test_anonymous_root_is_indexable(client):
    resp = client.get("/")
    assert "index, follow" in resp.text
    assert defaults.DEFAULT_TITLE in resp.text


def test_anonymous_root_has_h1(client):
    resp = client.get("/")
    assert 'h1 class="sr-only"' in resp.text


def test_https_forwarded_scheme(client):
    # nginx 反代 https 时，sitemap/canonical/og 均应为 https
    resp = client.get("/sitemap.xml", headers={"x-forwarded-proto": "https"})
    assert "https://" in resp.text
    page = client.get("/", headers={"x-forwarded-proto": "https"}).text
    assert "og:url\" content=\"https://" in page
    assert "og:image\" content=\"https://" in page


def test_about_page(client):
    resp = client.get("/about")
    assert resp.status_code == 200
    assert "清霜书签" in resp.text


def test_logged_in_root_shows_personal_dashboard(client, _mock_mailer):
    _login(client, _mock_mailer)
    resp = client.get("/")
    assert resp.status_code == 200
    assert "a@test.com" in resp.text
    # 个人模式应包含管理控件
    assert "btn-add" in resp.text
    # 不应出现默认书签（个人库为空）
    for g in defaults.DEFAULT_BOOKMARKS:
        assert g["name"] not in resp.text
