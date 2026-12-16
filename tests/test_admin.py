"""Admin 后台：管理员提升 / 权限隔离 / 查看 / 禁用启用 / 物理删除测试。"""
from urllib.parse import unquote

from app import auth


def _resend(client, codes, email):
    """清除限频后重新发送验证码（同一测试内多次发送需绕过 30s 间隔）。"""
    auth._send_guard.clear()
    auth._ip_send.clear()
    client.post("/login", data={"action": "send_code", "email": email}, follow_redirects=False)
    return codes[email]


def _login(client, codes, email):
    auth._ip_send.clear()
    auth._send_guard.clear()
    client.post("/login", data={"action": "send_code", "email": email}, follow_redirects=False)
    resp = client.post("/login", data={"action": "login", "email": email, "code": codes[email]},
                       follow_redirects=False)
    assert resp.status_code == 303
    return resp


def _get_users(client):
    return client.get("/admin/api/users").json()["users"]


def test_admin_promotion_by_whitelist(client, _mock_mailer):
    """管理员邮箱登录后自动提升 is_admin；普通用户非 admin。"""
    _login(client, _mock_mailer, "admin@test.com")
    admin_cookie = dict(client.cookies)
    _login(client, _mock_mailer, "u1@test.com")
    u1_cookie = dict(client.cookies)

    client.cookies.update(admin_cookie)
    users = {u["email"]: u for u in _get_users(client)}
    assert users["admin@test.com"]["is_admin"] is True
    assert users["u1@test.com"]["is_admin"] is False


def test_admin_page_and_api_require_admin(client, _mock_mailer):
    """普通用户访问 /admin 与 /admin/api 返回 403；未登录返回 401。"""
    assert client.get("/admin", follow_redirects=False).status_code == 401
    assert client.get("/admin/api/users").status_code == 401
    _login(client, _mock_mailer, "u1@test.com")
    assert client.get("/admin", follow_redirects=False).status_code == 403
    assert client.get("/admin/api/users").status_code == 403


def test_admin_page_lists_users(client, _mock_mailer):
    _login(client, _mock_mailer, "admin@test.com")
    admin_cookie = dict(client.cookies)
    _login(client, _mock_mailer, "u1@test.com")
    client.cookies.update(admin_cookie)
    resp = client.get("/admin")
    assert resp.status_code == 200
    assert "u1@test.com" in resp.text


def test_disable_user_blocks_login_and_session(client, _mock_mailer):
    """禁用后无法再登录，已登录 session 立即失效。"""
    _login(client, _mock_mailer, "admin@test.com")
    admin_cookie = dict(client.cookies)
    _login(client, _mock_mailer, "u1@test.com")
    u1_cookie = dict(client.cookies)

    # admin 禁用 u1
    client.cookies.update(admin_cookie)
    uid = next(u["id"] for u in _get_users(client) if u["email"] == "u1@test.com")
    assert client.post(f"/admin/api/users/{uid}/toggle").json()["disabled"] is True

    # u1 的旧 session 已失效：用其旧 cookie 访问 / 不再显示其账号
    client.cookies.update(u1_cookie)
    resp = client.get("/", follow_redirects=False)
    assert "u1@test.com" not in resp.text

    # u1 也无法重新登录
    client.cookies.update(admin_cookie)
    code = _resend(client, _mock_mailer, "u1@test.com")
    resp = client.post("/login", data={"action": "login", "email": "u1@test.com", "code": code},
                       follow_redirects=False)
    assert "禁用" in unquote(resp.headers["location"])


def test_enable_user_restores_login(client, _mock_mailer):
    _login(client, _mock_mailer, "admin@test.com")
    admin_cookie = dict(client.cookies)
    _login(client, _mock_mailer, "u1@test.com")
    client.cookies.update(admin_cookie)
    uid = next(u["id"] for u in _get_users(client) if u["email"] == "u1@test.com")
    client.post(f"/admin/api/users/{uid}/toggle")
    assert client.post(f"/admin/api/users/{uid}/toggle").json()["disabled"] is False

    # 启用后能重新登录
    code = _resend(client, _mock_mailer, "u1@test.com")
    resp = client.post("/login", data={"action": "login", "email": "u1@test.com", "code": code},
                       follow_redirects=False)
    assert resp.status_code == 303


def test_delete_user_is_hard_and_frees_email(client, _mock_mailer):
    """物理删除：账号与全部数据清除、邮箱可重新注册、再次操作 404。"""
    from sqlmodel import Session as DbSession, select

    from app.db import Bookmark, Category, Session as SessionModel, User, engine

    _login(client, _mock_mailer, "admin@test.com")
    admin_cookie = dict(client.cookies)
    _login(client, _mock_mailer, "u1@test.com")
    client.post("/api/bookmarks", data={"title": "u1 书签", "url": "http://u1-del.com", "category": "组"})
    with DbSession(engine) as db:
        uid = db.exec(select(User).where(User.email == "u1@test.com")).first().id

    client.cookies.update(admin_cookie)
    assert client.delete(f"/admin/api/users/{uid}").status_code == 200

    with DbSession(engine) as db:
        assert db.get(User, uid) is None
        assert db.exec(select(Bookmark)).all() == []
        assert db.exec(select(Category)).all() == []
        assert db.exec(select(SessionModel).where(SessionModel.user_id == uid)).all() == []

    # 账号已不在：再次删除 / 切换均 404
    assert client.delete(f"/admin/api/users/{uid}").status_code == 404
    assert client.post(f"/admin/api/users/{uid}/toggle").status_code == 404

    # 原邮箱可重新注册为全新账号（旧行已物理删除）
    _login(client, _mock_mailer, "u1@test.com")
    with DbSession(engine) as db:
        rows = db.exec(select(User).where(User.email == "u1@test.com")).all()
        assert len(rows) == 1
        assert db.exec(select(Bookmark).where(Bookmark.user_id == rows[0].id)).all() == []


def test_legacy_soft_deleted_email_re_registers(client, _mock_mailer):
    """遗留软删行：被禁用的旧账号登录时自愈物理清除并建新号。"""
    from datetime import datetime, timezone

    from sqlmodel import Session as DbSession, select

    from app.db import User, engine

    _login(client, _mock_mailer, "legacy@test.com")
    with DbSession(engine) as db:
        u = db.exec(select(User).where(User.email == "legacy@test.com")).first()
        old_id = u.id
        u.disabled = True
        u.deleted_at = datetime.now(timezone.utc)
        db.add(u)
        db.commit()

    _login(client, _mock_mailer, "legacy@test.com")
    with DbSession(engine) as db:
        rows = db.exec(select(User).where(User.email == "legacy@test.com")).all()
        assert len(rows) == 1
        u2 = rows[0]
        assert u2.disabled is False and u2.deleted_at is None


def test_cannot_disable_or_delete_self(client, _mock_mailer):
    _login(client, _mock_mailer, "admin@test.com")
    me = next(u for u in _get_users(client) if u["email"] == "admin@test.com")
    assert client.post(f"/admin/api/users/{me['id']}/toggle").status_code == 400
    assert client.delete(f"/admin/api/users/{me['id']}").status_code == 400