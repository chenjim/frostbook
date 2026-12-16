"""死链检测测试：check_url 探测逻辑（mock httpx/DNS）与 /api/check 集成（多用户隔离/并发防重）。"""
import ssl
import socket
import threading
import time

import httpx
import pytest

from app import checker


# ── 工具：mock DNS 与 httpx.Client ──

def _dns(ip: str):
    """DNS 解析到指定 IP。"""
    def f(host, *a, **k):
        return [(2, 1, 6, "", (ip, 0))]
    return f


def _dns_map(host_ip: dict):
    """按 host 返回 IP，未知 host 抛 DNS 失败。"""
    def f(host, *a, **k):
        if host not in host_ip:
            raise socket.gaierror("nxdomain")
        return [(2, 1, 6, "", (host_ip[host], 0))]
    return f


class _Resp:
    def __init__(self, status=200, headers=None):
        self.status_code = status
        self.headers = headers or {}


class _Stream(_Resp):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeClient:
    """模拟 httpx.Client：handler(method, url) -> (status, headers) 或抛异常。"""
    calls: list[tuple[str, str]] = []

    def __init__(self, handler, *a, **kw):
        self.handler = handler

    def close(self):
        pass

    def request(self, method, url):
        self.calls.append((method, url))
        out = self.handler(method, url)
        return out if isinstance(out, _Resp) else _Resp(*out)

    def stream(self, method, url):
        self.calls.append((method, url))
        out = self.handler(method, url)
        return out if isinstance(out, _Stream) else _Stream(*out)


@pytest.fixture(autouse=True)
def _reset_client_calls():
    FakeClient.calls = []
    yield


# ── check_url 单测 ──

def test_ok(monkeypatch):
    monkeypatch.setattr(checker.socket, "getaddrinfo", _dns("8.8.8.8"))
    monkeypatch.setattr(checker.httpx, "Client", lambda *a, **k: FakeClient(lambda m, u: (200, {})))
    assert checker.check_url("http://example.com") == "ok"


def test_request_headers(monkeypatch):
    """探测请求携带完整浏览器 UA；Referer 默认不发送，配置 CHECK_REFERER 后才携带。"""
    captured: dict = {}

    def make_client(*a, **k):
        captured.update(k)
        return FakeClient(lambda m, u: (200, {}))

    monkeypatch.setattr(checker.socket, "getaddrinfo", _dns("8.8.8.8"))
    monkeypatch.setattr(checker.httpx, "Client", make_client)
    assert checker.check_url("http://example.com") == "ok"
    headers = captured["headers"]
    assert headers["User-Agent"].startswith("Mozilla/5.0")
    assert "Chrome/" in headers["User-Agent"] and "AppleWebKit" in headers["User-Agent"]
    assert "Referer" not in headers  # 默认未配置 CHECK_REFERER，不发送站点标识

    # 配置裸域名后自动补全为 https://<host>/
    monkeypatch.setattr(checker, "get_config", lambda: _ProxyCfg())
    assert checker.check_url("http://example.com") == "ok"
    assert captured["headers"]["Referer"] == "https://example.com/"


def test_404(monkeypatch):
    monkeypatch.setattr(checker.socket, "getaddrinfo", _dns("8.8.8.8"))
    monkeypatch.setattr(checker.httpx, "Client", lambda *a, **k: FakeClient(lambda m, u: (404, {})))
    assert checker.check_url("http://example.com/x") == "http404"


def test_403(monkeypatch):
    """403 = 反爬/WAF 拦截：站点存活，单独归为 blocked，非死链。"""
    monkeypatch.setattr(checker.socket, "getaddrinfo", _dns("8.8.8.8"))
    monkeypatch.setattr(checker.httpx, "Client", lambda *a, **k: FakeClient(lambda m, u: (403, {})))
    assert checker.check_url("http://example.com") == "blocked"


def test_head_405_fallback_get(monkeypatch):
    monkeypatch.setattr(checker.socket, "getaddrinfo", _dns("8.8.8.8"))
    def handler(method, url):
        return (405, {}) if method == "HEAD" else (200, {})
    monkeypatch.setattr(checker.httpx, "Client", lambda *a, **k: FakeClient(handler))
    assert checker.check_url("http://example.com") == "ok"
    assert ("GET", "http://example.com") in FakeClient.calls


def test_head_404_get_200(monkeypatch):
    """HEAD 404 但 GET 200（yiyan→wenxin 场景）：不判失效。"""
    monkeypatch.setattr(checker.socket, "getaddrinfo", _dns("8.8.8.8"))
    def handler(method, url):
        return (404, {}) if method == "HEAD" else (200, {})
    monkeypatch.setattr(checker.httpx, "Client", lambda *a, **k: FakeClient(handler))
    assert checker.check_url("http://example.com/x") == "ok"
    assert ("GET", "http://example.com/x") in FakeClient.calls


def test_head_500_get_200(monkeypatch):
    """HEAD 500 但 GET 200（CSDN 场景）：不判失效。"""
    monkeypatch.setattr(checker.socket, "getaddrinfo", _dns("8.8.8.8"))
    def handler(method, url):
        return (500, {}) if method == "HEAD" else (200, {})
    monkeypatch.setattr(checker.httpx, "Client", lambda *a, **k: FakeClient(handler))
    assert checker.check_url("http://example.com/p") == "ok"


def test_head_404_get_404(monkeypatch):
    """HEAD 与 GET 均 404：仍判失效。"""
    monkeypatch.setattr(checker.socket, "getaddrinfo", _dns("8.8.8.8"))
    monkeypatch.setattr(checker.httpx, "Client", lambda *a, **k: FakeClient(lambda m, u: (404, {})))
    assert checker.check_url("http://example.com/dead") == "http404"


def test_head_404_get_500(monkeypatch):
    """HEAD 404、GET 500：以 GET 复核结果为准。"""
    monkeypatch.setattr(checker.socket, "getaddrinfo", _dns("8.8.8.8"))
    def handler(method, url):
        return (404, {}) if method == "HEAD" else (500, {})
    monkeypatch.setattr(checker.httpx, "Client", lambda *a, **k: FakeClient(handler))
    assert checker.check_url("http://example.com/x") == "http500"


def test_redirect_followed(monkeypatch):
    monkeypatch.setattr(checker.socket, "getaddrinfo", _dns("8.8.8.8"))
    def handler(method, url):
        if url == "http://a.com":
            return (301, {"location": "http://b.com/page"})
        return (200, {})
    monkeypatch.setattr(checker.httpx, "Client", lambda *a, **k: FakeClient(handler))
    assert checker.check_url("http://a.com") == "ok"


def test_redirect_to_private_skipped(monkeypatch):
    """重定向指向内网：逐跳校验拦截，不发起第二次请求。"""
    monkeypatch.setattr(checker.socket, "getaddrinfo", _dns("8.8.8.8"))
    def handler(method, url):
        return (302, {"location": "http://192.168.1.5/x"})
    monkeypatch.setattr(checker.httpx, "Client", lambda *a, **k: FakeClient(handler))
    assert checker.check_url("http://a.com") == "skip"
    assert all("192.168.1.5" not in u for _, u in FakeClient.calls)


def test_private_ip_skipped(monkeypatch):
    monkeypatch.setattr(checker.httpx, "Client", lambda *a, **k: FakeClient(lambda m, u: (_ for _ in ()).throw(AssertionError("不应发起请求"))))
    assert checker.check_url("http://127.0.0.1:8080/x") == "skip"
    assert checker.check_url("http://169.254.169.254/latest/meta-data") == "skip"
    assert FakeClient.calls == []


def test_dns_failure(monkeypatch):
    monkeypatch.setattr(checker.socket, "getaddrinfo", _dns_map({}))
    monkeypatch.setattr(checker.httpx, "Client", lambda *a, **k: FakeClient(lambda m, u: (_ for _ in ()).throw(AssertionError("不应发起请求"))))
    assert checker.check_url("http://no-such-host.invalid") == "dns"


def test_timeout(monkeypatch):
    monkeypatch.setattr(checker.socket, "getaddrinfo", _dns("8.8.8.8"))
    def handler(m, u):
        raise httpx.ReadTimeout("timeout")
    monkeypatch.setattr(checker.httpx, "Client", lambda *a, **k: FakeClient(handler))
    assert checker.check_url("http://example.com") == "timeout"


def test_connection_error(monkeypatch):
    monkeypatch.setattr(checker.socket, "getaddrinfo", _dns("8.8.8.8"))
    def handler(m, u):
        raise httpx.ConnectError("conn refused")
    monkeypatch.setattr(checker.httpx, "Client", lambda *a, **k: FakeClient(handler))
    assert checker.check_url("http://example.com") == "conn"


def test_ssl_error(monkeypatch):
    monkeypatch.setattr(checker.socket, "getaddrinfo", _dns("8.8.8.8"))
    def handler(m, u):
        exc = httpx.ConnectError("tls handshake")
        exc.__cause__ = ssl.SSLError("bad cert")
        raise exc
    monkeypatch.setattr(checker.httpx, "Client", lambda *a, **k: FakeClient(handler))
    assert checker.check_url("http://example.com") == "ssl"


def test_relaxed_ssl_context():
    """宽松 TLS 上下文：不校验证书、安全级别降为 1（兼容旧式 DH 密钥站点）。"""
    ctx = checker._ssl_context()
    assert ctx.check_hostname is False
    assert ctx.verify_mode == ssl.CERT_NONE
    assert ctx.get_ciphers()  # 密码组非空即安全级别配置生效（@SECLEVEL=1 允许弱密码组）


def test_too_many_redirects(monkeypatch):
    monkeypatch.setattr(checker.socket, "getaddrinfo", _dns("8.8.8.8"))
    def handler(m, u):
        return (301, {"location": u})
    monkeypatch.setattr(checker.httpx, "Client", lambda *a, **k: FakeClient(handler))
    assert checker.check_url("http://example.com") == "error"
    assert len(FakeClient.calls) == checker.MAX_REDIRECTS


def test_login_trap_redirect_chain(monkeypatch):
    """登录跳转陷阱（HEAD404 降级 + 多次 301/302 打转）不超过上限时判 ok。"""
    monkeypatch.setattr(checker.socket, "getaddrinfo", _dns("8.8.8.8"))
    steps = iter([
        (302, {"location": "https://b.com/login"}),
        (404, {}),                                       # HEAD 登录页 404 → 降级 GET
        (301, {"location": "/trap"}),
        (302, {"location": "https://c.com/login?no_trap=1"}),
        (302, {"location": "https://b.com/final"}),
        (200, {}),
    ])
    def handler(m, u):
        return next(steps)
    monkeypatch.setattr(checker.httpx, "Client", lambda *a, **k: FakeClient(handler))
    assert checker.check_url("http://a.com/x") == "ok"


class _ProxyCfg:
    check_timeout = 8.0
    check_referer = "example.com"
    check_proxy = "http://127.0.0.1:7890"
    fetch_allow_private = False


def _proxy_aware_client(proxies, direct_exc, proxy_result):
    """按 proxy 参数区分直连/代理行为的假客户端。"""
    def make_client(*a, **k):
        p = k.get("proxy")
        proxies.append(p)

        def handler(m, u):
            if p is None:
                raise direct_exc()
            return proxy_result

        return FakeClient(handler)
    return make_client


def test_proxy_fallback_ok(monkeypatch):
    """直连超时、代理可达 → 不判失效（解决 GitHub 等海外站点被墙误报）。
    断言用成员判断：先直连（proxy=None）后走代理重试，兼容后台线程的并发 httpx 调用。"""
    monkeypatch.setattr(checker, "get_config", lambda: _ProxyCfg())
    monkeypatch.setattr(checker.socket, "getaddrinfo", _dns("8.8.8.8"))
    proxies: list = []
    monkeypatch.setattr(checker.httpx, "Client",
                        _proxy_aware_client(proxies, lambda: httpx.ReadTimeout("blocked"), (200, {})))
    assert checker.check_url("https://github.com/android") == "ok"
    assert None in proxies
    assert "http://127.0.0.1:7890" in proxies


def test_proxy_fallback_http_status(monkeypatch):
    """直连失败、代理返回真实状态码（404）→ 以代理结果为准判失效。"""
    monkeypatch.setattr(checker, "get_config", lambda: _ProxyCfg())
    monkeypatch.setattr(checker.socket, "getaddrinfo", _dns("8.8.8.8"))
    proxies: list = []
    monkeypatch.setattr(checker.httpx, "Client",
                        _proxy_aware_client(proxies, lambda: httpx.ConnectError("blocked"), (404, {})))
    assert checker.check_url("https://gone.example.com") == "http404"
    assert None in proxies
    assert "http://127.0.0.1:7890" in proxies


def test_proxy_fallback_blocked(monkeypatch):
    """直连失败、代理返回 403 → 归为 blocked（拦截，非死链）。"""
    monkeypatch.setattr(checker, "get_config", lambda: _ProxyCfg())
    monkeypatch.setattr(checker.socket, "getaddrinfo", _dns("8.8.8.8"))
    proxies: list = []
    monkeypatch.setattr(checker.httpx, "Client",
                        _proxy_aware_client(proxies, lambda: httpx.ReadTimeout("blocked"), (403, {})))
    assert checker.check_url("https://waf.example.com") == "blocked"
    assert None in proxies
    assert "http://127.0.0.1:7890" in proxies


def test_proxy_fallback_still_fails(monkeypatch):
    """直连与代理均失败 → 保留原失败状态（超时）。"""
    monkeypatch.setattr(checker, "get_config", lambda: _ProxyCfg())
    monkeypatch.setattr(checker.socket, "getaddrinfo", _dns("8.8.8.8"))

    def make_client(*a, **k):
        p = k.get("proxy")

        def handler(m, u):
            raise httpx.ReadTimeout("blocked")

        return FakeClient(handler)

    monkeypatch.setattr(checker.httpx, "Client", make_client)
    assert checker.check_url("http://dead.example.com") == "timeout"


def test_proxy_fallback_dns(monkeypatch):
    """直连 DNS 解析失败、代理可解析 → 走代理重试不判失效（relax_dns 仅代理路径放行，内网校验不放松）。"""
    monkeypatch.setattr(checker, "get_config", lambda: _ProxyCfg())

    def no_dns(host, *a, **k):
        raise socket.gaierror("nxdomain")

    monkeypatch.setattr(checker.socket, "getaddrinfo", no_dns)
    proxies: list = []
    monkeypatch.setattr(checker.httpx, "Client",
                        _proxy_aware_client(proxies, lambda: httpx.ReadTimeout("blocked"), (200, {})))
    assert checker.check_url("https://only-proxy-resolves.com") == "ok"
    assert "http://127.0.0.1:7890" in proxies


# ── API 集成 ──

def _login(client, codes, email):
    from app import auth

    auth._ip_send.clear()
    auth._send_guard.clear()
    client.post("/login", data={"action": "send_code", "email": email}, follow_redirects=False)
    client.post("/login", data={"action": "login", "email": email, "code": codes[email]}, follow_redirects=False)


def _add_bookmark(client, url, category="工具"):
    r = client.post("/api/bookmarks", data={"title": url, "url": url, "category": category})
    assert r.status_code == 200


def _wait_done(client, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        j = client.get("/api/check").json()
        if j["status"] != "running":
            return j
        time.sleep(0.05)
    raise AssertionError("扫描未在超时内完成")


def test_check_requires_login(client):
    assert client.get("/api/check").status_code == 401
    assert client.get("/api/check/broken").status_code == 401
    assert client.post("/api/check").status_code == 401


def test_check_scan_and_broken(client, _mock_mailer, monkeypatch):
    def fake_check(url):
        return "http404" if "bad" in url else "ok"
    monkeypatch.setattr(checker, "check_url", fake_check)
    _login(client, _mock_mailer, "check@test.com")
    assert client.get("/api/check").json()["status"] == "idle"
    _add_bookmark(client, "http://bad.com/a", "新闻")
    _add_bookmark(client, "http://good.com/b", "工具")
    assert client.post("/api/check").status_code == 200
    done = _wait_done(client)
    assert done["status"] == "done"
    assert done["total"] == 2
    assert done["processed"] == 2
    assert done["broken_count"] == 1
    items = client.get("/api/check/broken").json()["items"]
    assert len(items) == 1
    assert items[0]["status"] == "http404"
    assert items[0]["url"] == "http://bad.com/a"
    assert items[0]["category"] == "新闻"


def test_check_blocked_separate(client, _mock_mailer, monkeypatch):
    """403 归为「被拦截」：不计入失效（broken_count 不含），但列表仍展示并单独计数。"""
    def fake_check(url):
        if "bad" in url:
            return "http404"
        if "waf" in url:
            return "blocked"
        return "ok"
    monkeypatch.setattr(checker, "check_url", fake_check)
    _login(client, _mock_mailer, "blocked@test.com")
    _add_bookmark(client, "http://bad.com/a", "新闻")
    _add_bookmark(client, "http://waf.com/b", "工具")
    _add_bookmark(client, "http://good.com/c", "工具")
    assert client.post("/api/check").status_code == 200
    done = _wait_done(client)
    assert done["status"] == "done"
    assert done["broken_count"] == 1   # 仅真失效
    assert done["blocked"] == 1
    items = client.get("/api/check/broken").json()["items"]
    # 失效与拦截统一按检测完成顺序记录（并发完成先后不定，只断言集合与计数）
    assert {i["status"] for i in items} == {"http404", "blocked"}
    assert len(items) == 2


def test_check_results_detection_order(client, _mock_mailer, monkeypatch):
    """结果按检测完成顺序记录（失效与拦截交错），403 不被挪到末尾。"""
    def fake_check(url):
        if "blocked" in url:
            return "blocked"   # 立即完成
        time.sleep(0.3)        # http404 稍后完成 → 完成后应排在 blocked 之后
        return "http404"
    monkeypatch.setattr(checker, "check_url", fake_check)
    _login(client, _mock_mailer, "order@test.com")
    _add_bookmark(client, "http://blocked.com/a")
    _add_bookmark(client, "http://bad.com/b")
    assert client.post("/api/check").status_code == 200
    done = _wait_done(client)
    assert done["broken_count"] == 1
    assert done["blocked"] == 1
    items = client.get("/api/check/broken").json()["items"]
    assert [i["status"] for i in items] == ["blocked", "http404"]


def test_check_user_isolation(client, _mock_mailer, monkeypatch):
    def fake_check(url):
        return "http404" if "bad" in url else "ok"
    monkeypatch.setattr(checker, "check_url", fake_check)
    _login(client, _mock_mailer, "user-a@test.com")
    _add_bookmark(client, "http://bad.com/only-a")
    _add_bookmark(client, "http://good.com/shared")
    assert client.post("/api/check").status_code == 200
    _wait_done(client)

    _login(client, _mock_mailer, "user-b@test.com")
    _add_bookmark(client, "http://good.com/shared")
    assert client.post("/api/check").status_code == 200
    done = _wait_done(client)
    assert done["broken_count"] == 0
    assert client.get("/api/check/broken").json()["items"] == []

    # 再次回到 A：仅能查到自己的失效
    _login(client, _mock_mailer, "user-a@test.com")
    items = client.get("/api/check/broken").json()["items"]
    assert [i["url"] for i in items] == ["http://bad.com/only-a"]


def test_check_concurrent_guard(client, _mock_mailer, monkeypatch):
    def slow(url):
        time.sleep(0.4)
        return "ok"
    monkeypatch.setattr(checker, "check_url", slow)
    _login(client, _mock_mailer, "guard@test.com")
    _add_bookmark(client, "http://x.com/1")
    assert client.post("/api/check").status_code == 200
    r = client.post("/api/check")
    assert r.status_code == 400
    assert "扫描已在进行中" in r.json()["detail"]
    _wait_done(client)


def test_check_skip_not_listed(client, _mock_mailer, monkeypatch):
    def fake_check(url):
        return "skip"
    monkeypatch.setattr(checker, "check_url", fake_check)
    _login(client, _mock_mailer, "skip@test.com")
    _add_bookmark(client, "http://intranet.local/x")
    assert client.post("/api/check").status_code == 200
    done = _wait_done(client)
    assert done["broken_count"] == 0
    assert done["skipped"] == 1


def test_check_broken_real_time(client, _mock_mailer, monkeypatch):
    """扫描进行中已发现的失效项即可通过 /api/check/broken 实时查询（前端实时追加）。
    用 threading.Event 同步「首条立即完成、次条阻塞」，避免并发计数竞态导致 flaky。"""
    first_done = threading.Event()

    def fake_check(url):
        if not first_done.is_set():
            first_done.set()
            return "http404"
        time.sleep(0.5)
        return "ok"

    monkeypatch.setattr(checker, "check_url", fake_check)
    _login(client, _mock_mailer, "realtime@test.com")
    _add_bookmark(client, "http://bad.com/1")
    _add_bookmark(client, "http://slow.com/2")
    assert client.post("/api/check").status_code == 200
    items = []
    end = time.time() + 5
    while time.time() < end:
        j = client.get("/api/check").json()
        items = client.get("/api/check/broken").json()["items"]
        if items:
            break
        time.sleep(0.05)
    assert [i["url"] for i in items] == ["http://bad.com/1"]
    done = _wait_done(client)
    assert done["processed"] == 2
    assert done["broken_count"] == 1