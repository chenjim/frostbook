"""验证码登录 / 会话 / 限频 / 未登录拦截测试。"""
from urllib.parse import unquote

from app import auth


def _login(client, codes, email="a@test.com"):
    auth._ip_send.clear()
    auth._send_guard.clear()
    client.post("/login", data={"action": "send_code", "email": email}, follow_redirects=False)
    code = codes[email]
    resp = client.post("/login", data={"action": "login", "email": email, "code": code}, follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"].endswith("/")


def test_home_public_for_anonymous(client):
    resp = client.get("/", follow_redirects=False)
    assert resp.status_code == 200


def test_api_requires_login(client):
    resp = client.get("/api/export", follow_redirects=False)
    assert resp.status_code == 401


def test_login_and_home(client, _mock_mailer):
    _login(client, _mock_mailer)
    resp = client.get("/")
    assert resp.status_code == 200
    assert "a@test.com" in resp.text


def test_login_wrong_code(client, _mock_mailer):
    resp = client.post("/login", data={"action": "login", "email": "w@test.com", "code": "000000"},
                       follow_redirects=False)
    assert resp.status_code == 303
    assert "验证码错误" in unquote(resp.headers["location"])


def test_login_send_rate_limit(client, _mock_mailer):
    email = "rate@test.com"
    client.post("/login", data={"action": "send_code", "email": email})
    resp = client.post("/login", data={"action": "send_code", "email": email}, follow_redirects=False)
    assert "频繁" in unquote(resp.headers["location"])


def test_login_lockout_after_attempts(client, _mock_mailer):
    email = "lock@test.com"
    client.post("/login", data={"action": "send_code", "email": email})
    for _ in range(5):
        client.post("/login", data={"action": "login", "email": email, "code": "000000"}, follow_redirects=False)
    resp = client.post("/login", data={"action": "login", "email": email, "code": "000000"}, follow_redirects=False)
    assert "尝试次数过多" in unquote(resp.headers["location"])


def test_logout(client, _mock_mailer):
    _login(client, _mock_mailer)
    client.post("/logout", follow_redirects=False)
    resp = client.get("/", follow_redirects=False)
    assert resp.status_code == 200
    assert "a@test.com" not in resp.text


def test_auto_register(client, _mock_mailer):
    _login(client, _mock_mailer, email="new@test.com")
    resp = client.get("/")
    assert "new@test.com" in resp.text


def test_invalid_email_format(client):
    resp = client.post("/login", data={"action": "send_code", "email": "not-an-email"}, follow_redirects=False)
    assert "邮箱格式非法" in unquote(resp.headers["location"])


def test_login_cookie_persistent(client, _mock_mailer):
    """登录 cookie 必须带 Max-Age（持久化），否则浏览器关闭即丢、需反复登录。"""
    email = "cookie@test.com"
    auth._ip_send.clear()
    auth._send_guard.clear()
    client.post("/login", data={"action": "send_code", "email": email}, follow_redirects=False)
    resp = client.post(
        "/login", data={"action": "login", "email": email, "code": _mock_mailer[email]}, follow_redirects=False
    )
    assert resp.status_code == 303
    set_cookie = resp.headers["set-cookie"]
    assert "session=" in set_cookie
    assert f"Max-Age={auth.SESSION_COOKIE_MAX_AGE}" in set_cookie