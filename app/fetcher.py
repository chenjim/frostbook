"""正文抓取：jina reader → httpx 直抓（含 SSRF 防护与降级）；另提供页面 meta 描述提取。"""
import html as html_lib
import ipaddress
import re
import socket
from typing import Optional
from urllib.parse import urlparse

import httpx

from .config import get_config

TIMEOUT = 10.0
MAX_RESPONSE_CHARS = 100_000
MAX_REDIRECTS = 5
JINA_PREFIX = "https://r.jina.ai/"

# 任何模式下永不请求的目标
FORBIDDEN_HOSTS = {"169.254.169.254", "0.0.0.0", "::"}


def _is_forbidden(host: str) -> bool:
    """云 metadata / 广播 / 未指定地址，始终禁止。"""
    host = host.strip().lower().rstrip(".")
    if host in FORBIDDEN_HOSTS:
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_link_local or ip.is_unspecified


def _is_private_ip(host: str) -> bool:
    """回环 / 私网 / 链路本地（受 FETCH_ALLOW_PRIVATE 开关控制）。"""
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback or ip.is_link_local


def _target_allowed(host: str) -> bool:
    if _is_forbidden(host):
        return False
    if _is_private_ip(host) and not get_config().fetch_allow_private:
        return False
    return True


def _resolve_allowed(host: str) -> bool:
    """域名解析后校验所有地址；解析失败时拒绝（Fail-Closed）。"""
    if _is_forbidden(host):
        return False
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return False
    for info in infos:
        ip = info[4][0]
        if not _target_allowed(ip):
            return False
    return True


def _url_allowed(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False
    return _resolve_allowed(parsed.hostname)


def _truncate(text: str) -> str:
    return text[:MAX_RESPONSE_CHARS]


def fetch_text(url: str) -> Optional[str]:
    """抓取正文。第一级 jina reader；第二级直抓（手动跟随重定向并逐跳校验）。失败返回 None。

    jina 为海外服务（常被墙），配置了外网代理时走代理，避免干等超时；直抓保持直连。
    """
    if not _url_allowed(url):
        return None
    # 第一级：jina reader（服务端转发，走外网代理，手动跟随重定向逐跳校验）
    proxy = get_config().favicon_proxy or None
    try:
        with httpx.Client(timeout=TIMEOUT, follow_redirects=False, proxy=proxy) as client:
            target = JINA_PREFIX + url
            for _ in range(MAX_REDIRECTS):
                resp = client.get(target)
                if resp.status_code in (301, 302, 303, 307, 308):
                    location = resp.headers.get("location")
                    if not location:
                        break
                    nxt = str(httpx.URL(target).join(location))
                    # 校验重定向后的真实目标（去 jina 前缀后）
                    real = nxt[len(JINA_PREFIX):] if nxt.startswith(JINA_PREFIX) else nxt
                    if not _url_allowed(real):
                        break
                    target = nxt
                    continue
                if resp.status_code == 200 and resp.text.strip():
                    return _truncate(resp.text)
                break
    except Exception:
        pass
    # 第二级：直抓
    return _fetch_direct(url)


def _fetch_direct(url: str) -> Optional[str]:
    client = httpx.Client(timeout=TIMEOUT, follow_redirects=False)
    try:
        for _ in range(MAX_REDIRECTS):
            if not _url_allowed(url):
                return None
            resp = client.get(url, headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64)"})
            if resp.status_code in (301, 302, 303, 307, 308):
                location = resp.headers.get("location")
                if not location:
                    return None
                url = str(httpx.URL(url).join(location))
                continue
            if resp.status_code == 200 and resp.text.strip():
                return _truncate(resp.text)
            return None
        return None
    except Exception:
        return None
    finally:
        client.close()


# meta 描述提取：description 与 og:description 两种，content 在 name/property 前后均可
_META_DESC_PATTERNS = (
    re.compile(
        r'<meta[^>]+(?:name|property)\s*=\s*["\'](?:description|og:description)["\'][^>]*?\scontent\s*=\s*["\'](.*?)["\']',
        re.I | re.S,
    ),
    re.compile(
        r'<meta[^>]+content\s*=\s*["\'](.*?)["\'][^>]*?(?:name|property)\s*=\s*["\'](?:description|og:description)["\']',
        re.I | re.S,
    ),
)

MAX_DESC_CHARS = 200


def _extract_meta_desc(page: str) -> Optional[str]:
    """从 HTML 提取 meta description / og:description；找不到返回 None。"""
    for pattern in _META_DESC_PATTERNS:
        m = pattern.search(page)
        if m:
            desc = html_lib.unescape(m.group(1)).strip()
            if desc:
                return desc[:MAX_DESC_CHARS]
    return None


def fetch_meta_description(url: str) -> Optional[str]:
    """直抓页面 HTML 提取 meta 描述（供 AI 搜索的书签描述）。失败或不存在返回 None。

    不走 jina（返回 markdown 无 meta 标签），仅直抓；SSRF 校验与重定向逐跳检查同 _fetch_direct。
    直抓也走外网代理（与 fetch_text 的 jina 阶段一致），被墙站点避免干等直连超时。
    """
    if not _url_allowed(url):
        return None
    client = httpx.Client(timeout=TIMEOUT, follow_redirects=False,
                          proxy=get_config().favicon_proxy or None)
    try:
        target = url
        for _ in range(MAX_REDIRECTS):
            if not _url_allowed(target):
                return None
            resp = client.get(target, headers={"User-Agent": "Mozilla/5.0 (X11; Linux x86_64)"})
            if resp.status_code in (301, 302, 303, 307, 308):
                location = resp.headers.get("location")
                if not location:
                    return None
                target = str(httpx.URL(target).join(location))
                continue
            if resp.status_code != 200:
                return None
            # 描述标签必在 <head>，只扫前 200KB 足够
            return _extract_meta_desc(resp.text[:200_000])
        return None
    except Exception:
        return None
    finally:
        client.close()