"""favicon 代理测试：magic bytes 校验、多源回退、磁盘缓存、API 端点、压缩。"""
import base64
from io import BytesIO

import pytest
from PIL import Image

from app import favicons


@pytest.fixture(autouse=True)
def _clean_favicons():
    """清空磁盘缓存与失败记忆，避免测试间串扰。"""
    favicons._fail_cache._data.clear()
    for f in favicons.cache_dir().iterdir():
        f.unlink()
    yield


@pytest.mark.parametrize("data,ctype", [
    (b"\x89PNG\r\n\x1a\nabc", "image/png"),
    (b"\xff\xd8\xff\xe0...", "image/jpeg"),
    (b"GIF89a...", "image/gif"),
    (b"\x00\x00\x01\x00\x01\x00\x10\x10\x00\x00\x01\x00\x20\x00\x64\x00\x00\x00\x16\x00\x00\x00" + b"\x00" * 100, "image/x-icon"),
    (b"RIFF\x00\x00\x00\x00WEBPVP8 ", "image/webp"),
    (b'<svg xmlns="http://www.w3.org/2000/svg">x</svg>', "image/svg+xml"),
    (b"<?xml version='1.0'?><svg>y</svg>", "image/svg+xml"),
    (b"<html><body>404</body></html>", None),
    (b"", None),
    (b"plain text", None),
])
def test_is_image_and_content_type(data, ctype):
    assert favicons._is_image(data) is (ctype is not None)
    if ctype:
        assert favicons.content_type(data) == ctype


def _ico_bytes() -> bytes:
    return b"\x00\x00\x01\x00\x01\x00\x10\x10\x00\x00\x01\x00\x20\x00\x64\x00\x00\x00\x16\x00\x00\x00" + b"\x00" * 100


def test_decode_data_icon():
    ico = _ico_bytes()
    href = "data:image/x-icon;base64," + base64.b64encode(ico).decode()
    assert favicons._decode_data_icon(href) == ico
    # 非 image/* 拒绝
    assert favicons._decode_data_icon("data:text/plain;base64," + base64.b64encode(b"hi").decode()) is None
    # base64 非法拒绝
    assert favicons._decode_data_icon("data:image/png;base64,!!!not-base64!!!") is None
    # 超 256KB 拒绝
    huge = base64.b64encode(b"\x00" * (256 * 1024 + 1)).decode()
    assert favicons._decode_data_icon(f"data:image/png;base64,{huge}") is None


def test_fetch_html_icon_data_uri(monkeypatch):
    """HTML 仅以 data: URI 提供图标时（52rd 等），应解码命中而非跳过。"""
    ico = _ico_bytes()
    html = '<html><head><link rel="icon" href="data:image/x-icon;base64,{}"></head></html>'.format(
        base64.b64encode(ico).decode())

    class FakeResp:
        status_code = 200
        headers = {"content-type": "text/html"}
        text = html

    class FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url, **kw):
            return FakeResp()

    monkeypatch.setattr(favicons, "_client", lambda follow_redirects=True: FakeClient())
    monkeypatch.setattr(favicons, "_fetch", lambda url, ssrf_check=False: None)
    monkeypatch.setattr(favicons, "_url_allowed", lambda url: True)
    assert favicons._fetch_html_icon("www.52rd.com") == ico


def test_get_favicon_from_data_uri_html(monkeypatch):
    """回归：52rd.com 场景——favicon.ico/聚合源全失败，仅 HTML data URI 可用，仍应命中。"""
    ico = _ico_bytes()
    monkeypatch.setattr(favicons, "_fetch", lambda url, ssrf_check=False: None)
    monkeypatch.setattr(favicons, "_fetch_html_icon", lambda host: ico)
    assert favicons.get_favicon("52rd.com") == ico
    assert (favicons.cache_dir() / "52rd.com").exists()


def _big_png(size: int = 512) -> bytes:
    """生成一张超过 10KB 的随机 RGBA PNG。"""
    import random
    random.seed(1)
    im = Image.new("RGBA", (size, size))
    px = im.load()
    for x in range(0, size, 4):
        for y in range(0, size, 4):
            px[x, y] = (random.randint(0, 255), random.randint(0, 255), random.randint(0, 255), 255)
    buf = BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def test_resize_large_image_shrinks():
    big = _big_png(512)
    assert len(big) > favicons.MAX_ICON_BYTES
    out = favicons._resize(big)
    assert len(out) <= favicons.MAX_ICON_BYTES
    assert favicons._is_image(out)
    # 仍是可识别图片（PNG 或 JPEG）
    assert favicons.content_type(out) in ("image/png", "image/jpeg")


def test_resize_small_image_unchanged():
    small = b"\x89PNG\r\n\x1a\n" + b"\x00" * 100
    assert favicons._resize(small) == small


def test_resize_large_dimension_small_bytes():
    """字节数很小但最长边超限的图也应缩到 ≤128px。"""
    im = Image.new("RGB", (512, 512), (255, 0, 0))
    buf = BytesIO()
    im.save(buf, format="PNG", optimize=True)
    data = buf.getvalue()
    assert len(data) <= favicons.MAX_ICON_BYTES
    out = favicons._resize(data)
    with Image.open(BytesIO(out)) as im2:
        assert max(im2.size) <= favicons.MAX_ICON_SIDE


def test_resize_unparseable_unchanged():
    junk = b"\x00" * 20000  # 超限但无法解码
    assert favicons._resize(junk) == junk


def test_get_favicon_persists_compressed(monkeypatch):
    ico = b"\x00\x00\x01\x00\x01\x00\x10\x10\x00\x00\x01\x00\x20\x00\x64\x00\x00\x00\x16\x00\x00\x00" + b"\x00" * 100
    monkeypatch.setattr(favicons, "_fetch", lambda url, ssrf_check=False: ico)
    data = favicons.get_favicon("big.example.com")
    assert data == ico  # 小图标原样
    assert (favicons.cache_dir() / "big.example.com").read_bytes() == ico


def test_get_favicon_compresses_large(monkeypatch):
    big = _big_png(512)
    monkeypatch.setattr(favicons, "_fetch", lambda url, ssrf_check=False: big)
    data = favicons.get_favicon("huge.example.com")
    assert len(data) <= favicons.MAX_ICON_BYTES
    # 落盘也已压缩
    assert len((favicons.cache_dir() / "huge.example.com").read_bytes()) <= favicons.MAX_ICON_BYTES


def test_get_favicon_site_ico_first(monkeypatch):
    ico = b"\x00\x00\x01\x00\x01\x00\x10\x10\x00\x00\x01\x00\x20\x00\x64\x00\x00\x00\x16\x00\x00\x00" + b"\x00" * 100
    calls: list[str] = []

    def fake_fetch(url, ssrf_check=False):
        calls.append(url)
        return ico if "favicon.ico" in url else None

    monkeypatch.setattr(favicons, "_fetch", fake_fetch)
    assert favicons.get_favicon("example.com") == ico
    assert len(calls) == 1  # /favicon.ico 命中即止，不再请求 unavatar
    assert "favicon.ico" in calls[0]
    assert (favicons.cache_dir() / "example.com").exists()


def test_get_favicon_fallback_to_unavatar(monkeypatch):
    png = b"\x89PNG\r\n\x1a\nunavatar"
    calls: list[str] = []

    def fake_fetch(url, ssrf_check=False):
        calls.append(url)
        return png if "unavatar.io" in url else None

    monkeypatch.setattr(favicons, "_fetch", fake_fetch)
    monkeypatch.setattr(favicons, "_fetch_html_icon", lambda host: None)
    assert favicons.get_favicon("example.org") == png
    # 链路：/favicon.ico(https+http) → HTML解析 → Google → DuckDuckGo → unavatar
    assert "favicon.ico" in calls[0]
    assert any("unavatar.io" in c for c in calls)
    assert calls[-1].find("unavatar.io") != -1


def test_get_favicon_all_fail_and_remember(monkeypatch):
    monkeypatch.setattr(favicons, "_fetch", lambda url, ssrf_check=False: None)
    assert favicons.get_favicon("noicon.example") is None
    assert favicons._fail_cache.get("noicon.example")


def test_get_favicon_base_failure_remembered(monkeypatch):
    """full 与 base 均失败时两者都写入失败记忆，二次访问不再发起网络请求。"""
    calls: list[str] = []

    def fake_fetch(url, ssrf_check=False):
        calls.append(url)
        return None

    monkeypatch.setattr(favicons, "_fetch", fake_fetch)
    monkeypatch.setattr(favicons, "_fetch_html_icon", lambda host: None)
    assert favicons.get_favicon("sub.fail.example") is None
    assert favicons._fail_cache.get("sub.fail.example")
    assert favicons._fail_cache.get("fail.example")
    n = len(calls)
    assert favicons.get_favicon("sub.fail.example") is None
    assert len(calls) == n


def test_fetch_blocks_redirect_to_private(monkeypatch):
    """直连目标站点跳转时逐跳校验，禁止 302 到内网地址绕过 SSRF 防护。"""

    class Resp:
        status_code = 302
        headers = {"location": "http://10.0.0.5/secret.png"}
        content = b""

    class FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url, **kw):
            return Resp()

    seen: list[str] = []

    def fake_allowed(url):
        seen.append(url)
        return "10.0.0.5" not in url

    monkeypatch.setattr(favicons, "_client", lambda follow_redirects=True: FakeClient())
    monkeypatch.setattr(favicons, "_url_allowed", fake_allowed)
    assert favicons._fetch("https://pub.example/icon.ico", ssrf_check=True) is None
    assert any("10.0.0.5" in u for u in seen)


def test_fetch_blocks_unavatar_placeholder_after_redirect(monkeypatch):
    """unavatar 302 到 CDN 后仍按原始 URL 拒绝占位图，避免占位图落盘。"""
    placeholder = (
        b"\x89PNG\r\n\x1a\n"
        + b"\x00\x00\x00\rIHDR"
        + b"\x00\x00\x01\x90\x00\x00\x01\x90"
    )

    class Resp302:
        status_code = 302
        headers = {"location": "https://cdn.example/placeholder.png"}
        content = b""

    class Resp200:
        status_code = 200
        headers = {}
        content = placeholder

    seen: list[str] = []

    class FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url, **kw):
            seen.append(url)
            return Resp302() if "unavatar.io" in url else Resp200()

    monkeypatch.setattr(favicons, "_client", lambda follow_redirects=True: FakeClient())
    monkeypatch.setattr(favicons, "_url_allowed", lambda url: True)
    assert favicons._fetch("https://unavatar.io/noicon.example") is None
    assert len(seen) == 2 and "cdn.example" in seen[1]


def test_fetch_html_icon_blocks_redirect_to_private(monkeypatch):
    """HTML 抓取重定向到内网地址时逐跳拦截，不能只校验初始 base。"""
    checked: list[str] = []
    requested: list[str] = []

    class Resp302:
        status_code = 302
        headers = {"location": "http://10.0.0.5/page"}
        text = ""
        content = b""

    class FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def get(self, url, **kw):
            requested.append(url)
            return Resp302()

    def fake_allowed(url):
        checked.append(url)
        return "10.0.0.5" not in url

    monkeypatch.setattr(favicons, "_client", lambda follow_redirects=True: FakeClient())
    monkeypatch.setattr(favicons, "_url_allowed", fake_allowed)
    assert favicons._fetch_html_icon("pub.example") is None
    assert any("10.0.0.5" in u for u in checked)
    assert all("10.0.0.5" not in u for u in requested)


def test_get_favicon_disk_cache(monkeypatch):
    png = b"\x89PNG\r\n\x1a\ncache"
    monkeypatch.setattr(favicons, "_fetch", lambda url, ssrf_check=False: png)
    assert favicons.get_favicon("cached.com") == png

    def boom(*_args, **_kwargs):
        raise AssertionError("缓存命中后不应再请求外部")

    monkeypatch.setattr(favicons, "_fetch", boom)
    assert favicons.get_favicon("cached.com") == png


def test_get_favicon_bad_host():
    assert favicons.get_favicon("../etc") is None
    assert favicons.get_favicon("has space") is None


def test_get_favicon_normalizes_www(monkeypatch):
    ico = b"\x00\x00\x01\x00\x01\x00\x10\x10\x00\x00\x01\x00\x20\x00\x64\x00\x00\x00\x16\x00\x00\x00" + b"\x00" * 100
    calls: list[str] = []

    def fake_fetch(url, ssrf_check=False):
        calls.append(url)
        return ico

    monkeypatch.setattr(favicons, "_fetch", fake_fetch)
    assert favicons.get_favicon("www.example.com") == ico
    assert "www" not in calls[0].split("/")[-1]
    # 与 example.com 共用同一磁盘缓存
    assert (favicons.cache_dir() / "example.com").exists()
    assert not (favicons.cache_dir() / "www.example.com").exists()


def test_get_favicon_preserves_subdomain(monkeypatch):
    """通用方案：保留完整子域，a.b.com 独立缓存，不归一到 b.com。"""
    ico = b"\x00\x00\x01\x00\x01\x00\x10\x10\x00\x00\x01\x00\x20\x00\x64\x00\x00\x00\x16\x00\x00\x00" + b"\x00" * 100
    monkeypatch.setattr(favicons, "_fetch", lambda url, ssrf_check=False: ico)
    assert favicons.get_favicon("a.b.com") == ico
    assert (favicons.cache_dir() / "a.b.com").exists()
    # 仅 full_host 缓存，不自动污染 base
    assert not (favicons.cache_dir() / "b.com").exists()


def test_get_favicon_tiered_fallback_to_base(monkeypatch):
    """分级回退：full 失败 → base 成功，回写到 full。"""
    calls: list[str] = []

    def fake_fetch(url, ssrf_check=False):
        calls.append(url)
        # full_host 全部失败
        if "a.b.com" in url:
            return None
        if "b.com" in url:
            return b"\x89PNG\r\n\x1a\nbase"
        return None

    monkeypatch.setattr(favicons, "_fetch", fake_fetch)
    # 清除 tongyi 等覆盖影响，此域名无覆盖
    assert favicons.get_favicon("a.b.com") == b"\x89PNG\r\n\x1a\nbase"
    # full 与 base 均落盘
    assert (favicons.cache_dir() / "a.b.com").exists()
    assert (favicons.cache_dir() / "b.com").exists()
    assert any("a.b.com" in c for c in calls)
    assert any("b.com" in c for c in calls)


def test_get_favicon_tongyi_override(monkeypatch):
    """通义独立图标：命中静态覆盖，无需网络。"""
    monkeypatch.setattr(favicons, "_fetch", lambda url, ssrf_check=False: (_ for _ in ()).throw(AssertionError("覆盖命中不应请求网络")))
    data = favicons.get_favicon("tongyi.aliyun.com")
    assert data == favicons._TONGYI_BYTES
    assert (favicons.cache_dir() / "tongyi.aliyun.com").exists()
    # qianwen 同属通义覆盖
    assert favicons.get_favicon("qianwen.aliyun.com") == favicons._TONGYI_BYTES


def test_client_proxy(monkeypatch):
    from app.config import get_config

    cfg = get_config()
    monkeypatch.setattr(cfg, "favicon_proxy", "http://proxy:7890")
    with favicons._client() as c:
        assert len(c._mounts) == 1  # 配置代理时仅挂载一个代理 transport
    monkeypatch.setattr(cfg, "favicon_proxy", "")
    with favicons._client() as c:
        assert len(c._mounts) > 1  # 直连模式为多 scheme 默认 transport


def _login(client, codes, email):
    client.post("/login", data={"action": "send_code", "email": email}, follow_redirects=False)
    client.post("/login", data={"action": "login", "email": email, "code": codes[email]}, follow_redirects=False)


def test_api_favicon(client, _mock_mailer, monkeypatch):
    png = b"\x89PNG\r\n\x1a\napi"
    monkeypatch.setattr("app.routers.api.get_favicon", lambda host, allow_network=True: png)
    _login(client, _mock_mailer, "icon@test.com")
    r = client.get("/api/favicon/example.com")
    assert r.status_code == 200
    assert r.content == png
    assert r.headers["content-type"] == "image/png"
    assert "max-age=2592000" in r.headers["cache-control"]


def test_api_favicon_missing_returns_placeholder(client, _mock_mailer, monkeypatch):
    monkeypatch.setattr("app.routers.api.get_favicon", lambda host, allow_network=True: None)
    _login(client, _mock_mailer, "miss@test.com")
    r = client.get("/api/favicon/example.com")
    assert r.status_code == 200
    assert r.headers["content-type"] == "image/svg+xml"
    assert r.content == favicons.PLACEHOLDER
    assert "max-age=21600" in r.headers["cache-control"]


def test_api_favicon_bad_host(client, _mock_mailer):
    _login(client, _mock_mailer, "badhost@test.com")
    assert client.get("/api/favicon/bad_host!").status_code == 400


def test_api_favicon_anonymous_no_network(client, monkeypatch):
    # 未登录：favicon 只读缓存，绝不触发外网抓取（allow_network=False）
    seen: list[bool] = []

    def fake_get(host, allow_network=True):
        seen.append(allow_network)
        return None

    monkeypatch.setattr("app.routers.api.get_favicon", fake_get)
    r = client.get("/api/favicon/example.com")
    assert r.status_code == 200  # 未登录不返回 401，回退占位图
    assert r.content == favicons.PLACEHOLDER
    assert seen == [False]


def test_get_favicon_allow_network_false_skips_fetch(monkeypatch):
    # 直接调用：allow_network=False 不触发 _try_host，返回 None
    calls: list[str] = []
    monkeypatch.setattr(favicons, "_fetch", lambda url, ssrf_check=False: (calls.append(url) or None))
    assert favicons.get_favicon("anon.example.com", allow_network=False) is None
    assert calls == []


def test_api_favicon_public(client):
    # favicon 公开访问（首页未登录也需展示默认书签图标），未登录不应返回 401
    assert client.get("/api/favicon/example.com").status_code != 401