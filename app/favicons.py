"""站点图标代理：分级回退 + HTML 解析 + 磁盘缓存 + 通义独立图标。

首次访问某域名时依次尝试（分级回退）：
  full_host（保留完整子域与非标端口）: https://<full>/favicon.ico → HTML <link rel=icon> → Google s2 → DuckDuckGo → unavatar
  base_host（eTLD+1）                 : 同上
成功后字节落盘本地缓存（按 full_host），此后纯本地服务；
全部失败返回 None（端点回退默认占位图），并做 24h 失败记忆。

通义独立：tongyi.aliyun.com / qianwen.aliyun.com 命中本地静态 SVG 覆盖，
与 aliyun.com 通用图标隔离。
"""
import base64
import re
from html.parser import HTMLParser
from io import BytesIO
from pathlib import Path
from urllib.parse import urljoin, urlparse

import httpx
from PIL import Image

from .cache import TTLCache
from .config import get_config
from .fetcher import _url_allowed
from .importers import _favicon_host, _normalize_host

USER_AGENT = "Mozilla/5.0 (X11; Linux x86_64)"
FETCH_TIMEOUT = 5.0
FAIL_TTL = 24 * 3600  # 抓取失败后 N 秒内不再重试

# 域名白名单：字母数字 + 连字符 + 点，可带 :port
HOST_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*(?::\d{2,5})?$")

# 国内可直连的 favicon 聚合源
UNAVATAR_URL = "https://unavatar.io/{host}"
GOOGLE_S2_URL = "https://www.google.com/s2/favicons?domain={host}&sz=64"
DUCKDUCKGO_URL = "https://icons.duckduckgo.com/ip3/{host}.ico"

# 常见非标 favicon 路径（HTML 解析被墙时兜底）
COMMON_FAVICON_PATHS = [
    "/Public/Img/favicon.ico",           # 常见博客主题路径
    "/usr/themes/default/favicon.ico",   # WordPress/Typecho 默认主题路径
    "/assets/img/favicon.png",           # 常见前后端分离静态资源路径
    "/assets/img/favicon.ico",
    "/static/favicon.ico",
    "/static/img/favicon.png",
    "/img/favicon.ico",
]

_fail_cache = TTLCache()

# 默认占位图标：无可用 favicon 时返回给浏览器，与 static/img/favicon-placeholder.svg 同源
_PLACEHOLDER_PATH = Path(__file__).resolve().parent / "static" / "img" / "favicon-placeholder.svg"
PLACEHOLDER = _PLACEHOLDER_PATH.read_bytes()

# 通义独立图标覆盖（静态 SVG，不经网络）
_TONGYI_PATH = Path(__file__).resolve().parent / "static" / "img" / "favicon-tongyi.svg"
_TONGYI_BYTES = _TONGYI_PATH.read_bytes() if _TONGYI_PATH.exists() else None
_OVERRIDES: dict[str, bytes] = {}
if _TONGYI_BYTES is not None:
    for _h in ("tongyi.aliyun.com", "qianwen.aliyun.com"):
        _OVERRIDES[_h] = _TONGYI_BYTES


def cache_dir() -> Path:
    """图标缓存目录（磁盘）。"""
    path = Path(get_config().favicon_cache_dir)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _sanitize_host(host: str) -> str:
    """将 host 转为安全文件名（: → _）。"""
    return host.replace(":", "_").replace("/", "_")


def _strip_port(host: str) -> str:
    """去掉端口部分，用于 fallback CDN（仅需域名）。"""
    return host.split(":")[0]


def _is_unavatar_placeholder(data: bytes) -> bool:
    """识别聚合源占位图，避免缓存错误图标。

    - SVG：含 <title>unavatar</title>
    - PNG：400x400 为聚合源通用占位（Google/DuckDuckGo/unavatar 对未知域名返回），
      正常 favicon 多为 16/32/48/64/128，400 视为占位。
    """
    if not data:
        return True
    head = data[:2048].lower()
    if b"unavatar" in head:
        return True
    if data.startswith(b"\x89PNG") and b"\x00\x00\x01\x90\x00\x00\x01\x90" in data[:32]:
        return True
    return False


def _is_image(data: bytes) -> bool:
    """按 magic bytes 判断是否为可识别图片，拒绝抓到的 HTML/错误页。"""
    if not data:
        return False
    if data.startswith((b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF8")):
        return True
    if data.startswith(b"\x00\x00\x01\x00"):
        # 严格校验 ICO：目录项 size/offset 需在文件范围内，否则视为损坏（如 aliyun.com 旧缓存含 EF BF BD）
        if len(data) < 22:
            return False
        try:
            import struct
            count = struct.unpack("<H", data[4:6])[0]
            if count == 0 or count > 20:
                return False
            # 仅校验首项
            w, h, colors, reserved, planes, bpp, size, offset = struct.unpack("<BBBBHHII", data[6:22])
            if size == 0 or offset == 0 or offset + size > len(data) + 10:
                return False
            # 额外：size 异常大（> 500KB）视为损坏
            if size > 500_000:
                return False
        except Exception:
            return False
        return True
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return True
    head = data[:512].lstrip().lower()
    if head.startswith((b"<svg", b"<?xml")) and b"<svg" in data[:2048].lower():
        return True
    return False


def content_type(data: bytes) -> str:
    """按 magic bytes 推断图标 MIME。"""
    if data.startswith(b"\x89PNG"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"GIF8"):
        return "image/gif"
    if data.startswith(b"\x00\x00\x01\x00"):
        return "image/x-icon"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return "image/svg+xml"


# 图标体积上限（字节）与最长边（px）：favicon 实际 20px 显示，超出即压缩
MAX_ICON_BYTES = 10 * 1024
MAX_ICON_SIDE = 128


def _resize(data: bytes, max_bytes: int = MAX_ICON_BYTES, max_side: int = MAX_ICON_SIDE) -> bytes:
    """将图标缩放/压缩到 ≤max_bytes 且最长边 ≤max_side，返回新字节。

    - SVG 等 Pillow 无法解码的格式原样返回。
    - 字节数与最长边均达标则原样返回，不做无谓重编码。
    - 最长边超限时等比缩放；优先保留透明转 PNG，PNG 仍超限则降采样转 JPEG。
    - ICO 等容器格式由 Pillow 自动取首帧。
    """
    try:
        im = Image.open(BytesIO(data))
        im.load()
    except Exception:
        return data

    w, h = im.size
    if len(data) <= max_bytes and max(w, h) <= max_side:
        return data

    # 缩放到最长边 max_side，保持比例
    if max(w, h) > max_side:
        ratio = max_side / float(max(w, h))
        im = im.convert("RGBA").resize(
            (max(1, round(w * ratio)), max(1, round(h * ratio))), Image.LANCZOS
        )

    def _encode_png(img: Image.Image) -> bytes:
        buf = BytesIO()
        img.save(buf, format="PNG", optimize=True)
        return buf.getvalue()

    out = _encode_png(im)
    if len(out) <= max_bytes:
        return out

    # PNG 仍超限：降采样逐步缩小 + 转 JPEG（透明填白）
    im_rgb = Image.new("RGB", im.size, (255, 255, 255))
    if im.mode == "RGBA":
        im_rgb.paste(im, mask=im.split()[-1])
    else:
        im_rgb.paste(im.convert("RGB"))
    for side in (96, 64, 48, 32):
        if max(im_rgb.size) <= side:
            continue
        ratio = side / float(max(im_rgb.size))
        small = im_rgb.resize((max(1, round(im_rgb.width * ratio)), max(1, round(im_rgb.height * ratio))), Image.LANCZOS)
        buf = BytesIO()
        small.save(buf, format="JPEG", quality=80)
        out = buf.getvalue()
        if len(out) <= max_bytes:
            return out
    return _encode_png(im)



def _client(follow_redirects: bool = True) -> httpx.Client:
    """抓取客户端；配置了 FAVICON_PROXY 时走代理。verify=False 兼容过期证书站点。"""
    proxy = get_config().favicon_proxy or None
    return httpx.Client(timeout=FETCH_TIMEOUT, follow_redirects=follow_redirects, max_redirects=3,
                        proxy=proxy, headers={"User-Agent": USER_AGENT}, verify=False)


def _fetch(url: str, ssrf_check: bool = False) -> bytes | None:
    """GET 返回可识别图片字节；失败返回 None。

    ssrf_check 用于直连目标站点：手动跟随重定向并逐跳做 SSRF 校验，
    避免公网站点通过 302 跳转到内网地址绕过前置校验。
    """
    target = url
    is_unavatar = "unavatar.io" in url
    for _ in range(4):  # 最多跟随 3 次重定向
        if ssrf_check and not _url_allowed(target):
            return None
        try:
            with _client(follow_redirects=False) as client:
                resp = client.get(target)
        except Exception:
            return None
        if resp.status_code in (301, 302, 303, 307, 308):
            location = resp.headers.get("location")
            if not location:
                return None
            target = str(httpx.URL(target).join(location))
            continue
        if resp.status_code == 200 and _is_image(resp.content):
            # 拒绝 unavatar 占位（按原始 URL 判定，避免重定向到 CDN 后域名丢失）
            if is_unavatar and _is_unavatar_placeholder(resp.content):
                return None
            return resp.content
        return None
    return None


class _IconParser(HTMLParser):
    """提取 <link rel=icon> href。"""
    def __init__(self):
        super().__init__()
        self.hrefs: list[str] = []

    def handle_starttag(self, tag, attrs):
        if tag != "link":
            return
        d = dict((k.lower(), v) for k, v in attrs)
        rel = d.get("rel", "").lower()
        if "icon" in rel:
            href = d.get("href")
            if href:
                self.hrefs.append(href.strip())


def _decode_data_icon(href: str) -> bytes | None:
    """解析 HTML 内联的 data:image/...;base64 favicon。

    部分站点（如 52rd.com）仅以 data URI 形式提供图标；仅接受 image/* 且经
    _is_image 校验，原始体积上限 256KB（返回前仍统一 _resize 压缩）。
    """
    m = re.match(r"^data:image/[a-zA-Z0-9.+-]+;base64,(.*)$", href, re.S)
    if not m:
        return None
    try:
        raw = base64.b64decode(re.sub(r"\s+", "", m.group(1)))
    except Exception:
        return None
    if not raw or len(raw) > 256 * 1024:
        return None
    if not _is_image(raw):
        return None
    return raw


def _fetch_html_icon(host: str) -> bytes | None:
    """抓取 HTML 并解析 <link rel=icon>，返回首个可用的图标。"""
    # 尝试 https 与 http，带端口时保留
    for scheme in ("https", "http"):
        base = f"{scheme}://{host}/"
        try:
            with _client(follow_redirects=False) as client:
                target = base
                resp = None
                for _ in range(4):  # 最多跟随 3 次重定向，逐跳做 SSRF 校验
                    if not _url_allowed(target):
                        resp = None
                        break
                    resp = client.get(target, headers={"User-Agent": USER_AGENT})
                    if resp.status_code in (301, 302, 303, 307, 308):
                        location = resp.headers.get("location")
                        if location:
                            target = str(httpx.URL(target).join(location))
                            resp = None
                            continue
                    break
                if resp is None or resp.status_code != 200 or not resp.text:
                    continue
                # 拒绝明显非 HTML
                ctype = resp.headers.get("content-type", "")
                if "text/html" not in ctype and "<html" not in resp.text[:2048].lower() and "<link" not in resp.text.lower():
                    continue
                parser = _IconParser()
                try:
                    parser.feed(resp.text)
                except Exception:
                    continue
                for href in parser.hrefs:
                    if href.startswith("javascript:"):
                        continue
                    # data: 内联图标（52rd 等站点仅以此提供）
                    if href.startswith("data:"):
                        data = _decode_data_icon(href)
                        if data:
                            return data
                        continue
                    icon_url = urljoin(base, href)
                    # 仅允许 http/https，并做 SSRF 校验（_fetch 内部还会逐跳校验重定向）
                    if not icon_url.startswith(("http://", "https://")):
                        continue
                    if not _url_allowed(icon_url):
                        continue
                    data = _fetch(icon_url, ssrf_check=True)
                    if data:
                        return data
        except Exception:
            continue
    return None


def _try_host(host: str) -> bytes | None:
    """对单 host 尝试多源：/favicon.ico → HTML <link> → 常见路径 → Google s2 → DuckDuckGo → unavatar。"""
    # 1. 站点自身 favicon.ico（最权威，含端口）
    data = _fetch(f"https://{host}/favicon.ico", ssrf_check=True)
    if data:
        return data
    # http 降级（部分自托管仅 http）
    data = _fetch(f"http://{host}/favicon.ico", ssrf_check=True)
    if data:
        return data
    # 2. HTML 解析（可发现 /usr/themes/.../favicon.ico、/assets/img/favicon.png 等）
    data = _fetch_html_icon(host)
    if data:
        return data
    # 2b. 常见非标路径兜底（HTML 被墙或 403 时）
    for path in COMMON_FAVICON_PATHS:
        data = _fetch(f"https://{host}{path}", ssrf_check=True)
        if data:
            return data
        data = _fetch(f"http://{host}{path}", ssrf_check=True)
        if data:
            return data
    # 3. 聚合源（需去端口）
    bare = _strip_port(host)
    # Google s2（需代理时走 FAVICON_PROXY）
    data = _fetch(GOOGLE_S2_URL.format(host=bare))
    if data and not _is_unavatar_placeholder(data):
        # Google 对未知域名返回默认 16x16 灰色地球，需进一步判断？暂接受，避免无限回退
        # 若返回过小（< 200 bytes）可能是占位，继续尝试下一源
        if len(data) > 300:
            return data
    # DuckDuckGo
    data = _fetch(DUCKDUCKGO_URL.format(host=bare))
    if data:
        return data
    # unavatar 最后兜底（已过滤占位）
    data = _fetch(UNAVATAR_URL.format(host=bare))
    if data:
        return data
    return None


def get_favicon(host: str, allow_network: bool = True) -> bytes | None:
    """获取域名 favicon 字节；分级回退 full → base，命中磁盘缓存直接返回。

    host 为调用方传入的原始 host（含子域与可选端口），内部做 _favicon_host 归一（仅去 www）
    再算 base = _normalize_host(canonical 去端口后) + 端口（若有）。缓存 key 为 canonical（:→_），base 命中后
    会回写到 canonical 以加速下次访问。落盘与返回前统一 _resize 压缩（≤10KB、最长边 ≤128px）。

    allow_network=False 时仅读磁盘缓存/静态覆盖，不触发任何外网抓取（未登录只读模式，
    未命中直接返回 None，由端点回退占位图）。
    """

    def _persist(path: Path, data: bytes) -> bytes:
        out = _resize(data)
        path.write_bytes(out)
        return out

    canonical = _favicon_host(host)
    if not HOST_RE.match(canonical):
        return None
    # base 去端口后归一，再拼回端口（若 full 带非标端口）
    port = ""
    bare_canonical = canonical
    if ":" in canonical:
        bare_canonical, port = canonical.rsplit(":", 1)
        port = f":{port}"
    base_bare = _normalize_host(bare_canonical)
    base = f"{base_bare}{port}" if port else base_bare

    cdir = cache_dir()
    # 兼容历史缓存：既有文件可能为旧命名（: 未转义），同时尝试
    path_canonical = cdir / _sanitize_host(canonical)
    legacy_path = cdir / canonical if ":" in canonical else None
    if legacy_path and legacy_path.exists() and not path_canonical.exists():
        path_canonical = legacy_path

    # 1. 磁盘缓存（full）直接命中；存量未压缩/超大尺寸缓存在此惰性修正
    if path_canonical.exists():
        data = path_canonical.read_bytes()
        if _is_image(data) and not _is_unavatar_placeholder(data):
            out = _resize(data)
            if out != data:
                path_canonical.write_bytes(out)
            return out
        path_canonical.unlink()

    # 2. 通义等静态覆盖优先（不受失败记忆影响）
    override = _OVERRIDES.get(_strip_port(canonical)) or _OVERRIDES.get(_strip_port(base))
    if override is not None:
        _persist(path_canonical, override)
        if canonical != base:
            (cdir / _sanitize_host(base)).write_bytes(override)
        return override

    # 3. full_host 网络回退（受失败记忆保护，命中则跳过 full 网络）
    full_failed = bool(_fail_cache.get(canonical))
    if allow_network and not full_failed:
        data = _try_host(canonical)
        if data:
            return _persist(path_canonical, data)

    # 4. base_host 回退（仅当 full != base）
    base_attempted = False
    if canonical != base:
        path_base = cdir / _sanitize_host(base)
        legacy_base = cdir / base if ":" in base else None
        if legacy_base and legacy_base.exists() and not path_base.exists():
            path_base = legacy_base
        # base 磁盘缓存命中则回写到 canonical
        if path_base.exists():
            data = path_base.read_bytes()
            if _is_image(data) and not _is_unavatar_placeholder(data):
                out = _resize(data)
                if out != data:
                    path_base.write_bytes(out)
                path_canonical.write_bytes(out)
                return out
            path_base.unlink()
        # base 失败记忆：若 base 已在 24h 内失败则不再请求网络
        if allow_network and not _fail_cache.get(base):
            base_attempted = True
            data = _try_host(base)
            if data:
                _persist(path_base, data)
                return _persist(path_canonical, data)

    # 5. 全部失败，记录失败记忆（对本次实际发起过网络尝试的 host 各记一条）
    if allow_network:
        if not full_failed:
            _fail_cache.set(canonical, True, ttl=FAIL_TTL)
        if base_attempted:
            _fail_cache.set(base, True, ttl=FAIL_TTL)
    return None

