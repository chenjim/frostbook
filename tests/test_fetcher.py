"""抓取降级链与 SSRF 防护测试（mock httpx 与 DNS）。"""
from types import SimpleNamespace

from app import fetcher

PUBLIC_IP = ("8.8.8.8", 0)


def _fake_dns(*args, **kwargs):
    return [(2, 1, 6, "", PUBLIC_IP)]


def test_forbidden_hosts():
    assert fetcher._target_allowed("169.254.169.254") is False
    assert fetcher._target_allowed("0.0.0.0") is False
    assert fetcher._target_allowed("fe80::1") is False


def test_private_blocked_by_default(monkeypatch):
    monkeypatch.setattr(fetcher, "get_config", lambda: SimpleNamespace(fetch_allow_private=False))
    assert fetcher._target_allowed("127.0.0.1") is False
    assert fetcher._target_allowed("192.168.1.1") is False
    assert fetcher._target_allowed("10.0.0.1") is False


def test_private_allowed_when_enabled(monkeypatch):
    monkeypatch.setattr(fetcher, "get_config", lambda: SimpleNamespace(fetch_allow_private=True))
    assert fetcher._target_allowed("127.0.0.1") is True


def test_url_allowed_scheme(monkeypatch):
    monkeypatch.setattr(fetcher.socket, "getaddrinfo", _fake_dns)
    assert fetcher._url_allowed("javascript:alert(1)") is False
    assert fetcher._url_allowed("ftp://x.com") is False
    assert fetcher._url_allowed("http://example.com") is True


def test_fetch_jina_success(monkeypatch):
    class FakeResp:
        status_code = 200
        text = "jina 正文"

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def get(self, url):
            return FakeResp()

    monkeypatch.setattr(fetcher.httpx, "Client", FakeClient)
    monkeypatch.setattr(fetcher.socket, "getaddrinfo", _fake_dns)
    assert fetcher.fetch_text("http://example.com") == "jina 正文"


def test_fetch_jina_fail_fallback_direct(monkeypatch):
    class FakeResp:
        def __init__(self, code, text=""):
            self.status_code = code
            self.text = text

    class FakeClient:
        def __init__(self, *a, **kw):
            self.follow_redirects = kw.get("follow_redirects", True)

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def close(self):
            pass

        def get(self, url, **kw):
            if self.follow_redirects:
                return FakeResp(500)
            return FakeResp(200, "直抓正文")

    monkeypatch.setattr(fetcher.httpx, "Client", FakeClient)
    monkeypatch.setattr(fetcher.socket, "getaddrinfo", _fake_dns)
    assert fetcher.fetch_text("http://example.com") == "直抓正文"


def test_fetch_all_fail(monkeypatch):
    class FakeResp:
        status_code = 500
        text = ""

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def close(self):
            pass

        def get(self, url, **kw):
            return FakeResp()

    monkeypatch.setattr(fetcher.httpx, "Client", FakeClient)
    monkeypatch.setattr(fetcher.socket, "getaddrinfo", _fake_dns)
    assert fetcher.fetch_text("http://example.com") is None


def test_fetch_private_url_blocked(monkeypatch):
    """默认禁止抓内网：私网 URL 直接返回 None，不发起请求。"""
    called = False

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *a):
            pass

        def get(self, url):
            nonlocal called
            called = True
            raise AssertionError("不应发起请求")

    monkeypatch.setattr(fetcher.httpx, "Client", FakeClient)
    assert fetcher.fetch_text("http://127.0.0.1:8080/x") is None
    assert called is False


# ── meta 描述提取（供 AI 搜索的书签描述）──

def test_extract_meta_desc_variants():
    assert fetcher._extract_meta_desc('<meta name="description" content="页面描述">') == "页面描述"
    # content 在 name 之前
    assert fetcher._extract_meta_desc('<meta content="页面描述" name="description">') == "页面描述"
    # og:description
    assert fetcher._extract_meta_desc('<meta property="og:description" content="OG 描述">') == "OG 描述"
    # HTML 实体解码 + 去首尾空白
    assert fetcher._extract_meta_desc('<meta name="description" content=" A &amp; B ">') == "A & B"
    # 单引号
    assert fetcher._extract_meta_desc("<meta name='description' content='q'>") == "q"
    # 不相关 meta 不误抓
    assert fetcher._extract_meta_desc('<meta name="keywords" content="kw">') is None
    assert fetcher._extract_meta_desc("<html><body>无描述</body></html>") is None


def test_extract_meta_desc_truncated():
    long_desc = "描" * 500
    assert len(fetcher._extract_meta_desc(f'<meta name="description" content="{long_desc}">')) == fetcher.MAX_DESC_CHARS


def test_fetch_meta_description_success(monkeypatch):
    class FakeResp:
        status_code = 200
        text = '<html><head><meta name="description" content="站点描述"></head></html>'

    class FakeClient:
        def __init__(self, *a, **kw):
            pass

        def close(self):
            pass

        def get(self, url, **kw):
            return FakeResp()

    monkeypatch.setattr(fetcher.httpx, "Client", FakeClient)
    monkeypatch.setattr(fetcher.socket, "getaddrinfo", _fake_dns)
    assert fetcher.fetch_meta_description("http://example.com") == "站点描述"


def test_fetch_meta_description_blocked_private(monkeypatch):
    """SSRF 防护同样生效：私网 URL 不发请求直接 None。"""
    monkeypatch.setattr(fetcher, "get_config", lambda: SimpleNamespace(fetch_allow_private=False))
    assert fetcher.fetch_meta_description("http://127.0.0.1/x") is None


def test_fetch_meta_description_uses_proxy(monkeypatch):
    """直抓也走外网代理（与 jina 阶段一致）：被墙站点避免干等直连超时。"""
    captured = {}

    class FakeResp:
        status_code = 200
        text = '<meta name="description" content="站点描述">'

    class FakeClient:
        def __init__(self, *a, **kw):
            captured.update(kw)

        def close(self):
            pass

        def get(self, url, **kw):
            return FakeResp()

    monkeypatch.setattr(fetcher.httpx, "Client", FakeClient)
    monkeypatch.setattr(fetcher.socket, "getaddrinfo", _fake_dns)
    monkeypatch.setattr(fetcher, "get_config",
                        lambda: SimpleNamespace(fetch_allow_private=False, favicon_proxy="http://127.0.0.1:7890"))
    assert fetcher.fetch_meta_description("http://example.com") == "站点描述"
    assert captured.get("proxy") == "http://127.0.0.1:7890"