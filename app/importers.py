"""HTML(Netscape) / JSON 书签解析、清洗去重、导出。"""
import html as html_escape
import json
import unicodedata
from html.parser import HTMLParser
from typing import Optional
from urllib.parse import urlparse

MAX_TITLE_WIDTH = 40  # 标题显示宽度上限（东亚全角字符计 2 宽，ASCII 计 1 宽，中文约 20 字）
MAX_URL = 2048
MAX_CATEGORY = 10
MAX_IMPORT_BYTES = 1_000_000


def display_width(text: str) -> int:
    """字符串显示宽度：东亚全角字符（east_asian_width W/F）计 2，其余计 1。"""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in text)


def truncate_by_width(text: str, max_width: int = MAX_TITLE_WIDTH) -> str:
    """按显示宽度截断，避免残留半个全角字符。"""
    out: list[str] = []
    width = 0
    for ch in text.strip():
        w = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        if width + w > max_width:
            break
        out.append(ch)
        width += w
    return "".join(out)

BAD_PREFIXES = (
    "javascript:", "vbscript:", "chrome://", "chrome-extension:", "edge://",
    "opera:", "about:", "data:", "file:", "moz-extension:", "mailto:",
)

# Chrome 标准顶层目录名：不代表用户分类，解析时视为根级忽略
IGNORE_TOP_DIRS = {
    "书签栏", "书签菜单", "其他书签",
    "Bookmarks Bar", "Bookmarks Menu", "Other Bookmarks",
    "Mobile Bookmarks", "移动设备", "手机书签",
}


class BookmarkItem:
    """解析产物：一条书签，含可能为空的可选分类。"""

    def __init__(self, title: str, url: str, category: Optional[str] = None,
                 icon: Optional[str] = None) -> None:
        self.title = title
        self.url = url
        self.category = category
        self.icon = icon


class _NetscapeParser(HTMLParser):
    """解析 Netscape 书签 HTML，维护文件夹栈。

    分类名规则：书签取所在目录路径「最后 1~2 级」拼接；
    仅 1 级用该目录名（A），≥2 级取最后两级拼接（A/B → A-B，A/B/C → B-C）。
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.folders: list[str] = []
        self.items: list[BookmarkItem] = []
        self._h3_text: Optional[str] = None
        self._a: Optional[dict] = None

    def handle_starttag(self, tag: str, attrs) -> None:
        attrs = dict(attrs)
        if tag == "h3":
            self._h3_text = ""
        elif tag == "a" and attrs.get("href"):
            self._a = {"href": attrs["href"], "icon": attrs.get("icon"), "title": ""}
        elif tag == "dl":
            if self._h3_text is not None:
                name = self._h3_text.strip()
                self._h3_text = None
                if name:
                    # 忽略 Chrome 标准顶层目录（如书签栏），视为根级
                    if not (not self.folders and name in IGNORE_TOP_DIRS):
                        self.folders.append(name)

    def handle_data(self, data: str) -> None:
        if self._h3_text is not None:
            self._h3_text += data
        elif self._a is not None:
            self._a["title"] += data

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self._a is not None:
            self.items.append(BookmarkItem(
                title=self._a["title"].strip(),
                url=self._a["href"],
                category=self._category(),
                icon=self._a.get("icon"),
            ))
            self._a = None
        elif tag == "dl" and self.folders:
            self.folders.pop()

    def _category(self) -> Optional[str]:
        if not self.folders:
            return None
        if len(self.folders) == 1:
            return self.folders[0][:MAX_CATEGORY]
        combined = f"{self.folders[-2]}-{self.folders[-1]}"
        # 分类名统一按字符数截断（与其他入口一致），中文也可保留 10 字
        return combined[:MAX_CATEGORY]


def sniff_type(content: str) -> str:
    """按内容特征判断类型（不信任 Content-Type）。"""
    stripped = content.lstrip()
    if stripped.startswith("[") or stripped.startswith("{"):
        return "json"
    return "html"


def parse_bookmarks(content: str | bytes) -> list[BookmarkItem]:
    """解析 HTML(Netscape) 或 JSON（数组 [{title,url,icon,category}]）。"""
    if isinstance(content, bytes):
        try:
            content = content.decode("utf-8")
        except UnicodeDecodeError:
            content = content.decode("latin-1")
    if sniff_type(content) == "json":
        try:
            data = json.loads(content)
        except json.JSONDecodeError:
            return []
        return [
            BookmarkItem(
                title=str(x.get("title", "")),
                url=str(x.get("url", "")),
                category=x.get("category") or None,
                icon=x.get("icon"),
            )
            for x in data
            if isinstance(x, dict) and x.get("url")
        ]
    parser = _NetscapeParser()
    parser.feed(content)
    return parser.items


def is_useful(url: str) -> bool:
    """过滤无用链接：非 http(s) 协议一律丢弃。"""
    if url.startswith(BAD_PREFIXES):
        return False
    scheme = url.split(":", 1)[0].lower()
    return scheme in ("http", "https")


def clean_items(items: list[BookmarkItem]) -> list[BookmarkItem]:
    """去重（同 URL 保留第一个）并截断字段到上限。"""
    seen: set[str] = set()
    result: list[BookmarkItem] = []
    for it in items:
        url = it.url.strip()
        if not is_useful(url) or url in seen:
            continue
        if len(url) > MAX_URL:
            continue
        seen.add(url)
        it.url = url
        it.title = truncate_by_width(it.title or "")
        if it.category:
            it.category = it.category.strip()[:MAX_CATEGORY]
        result.append(it)
    return result


# 多级公共后缀 + 私有托管后缀：命中时注册域取末三级（如 a.x.com.cn → x.com.cn），
# 否则取末两级（a.b.com → b.com）；避免把 com.cn / github.io 等误归到宿主。
PUBLIC_SUFFIXES = {
    "com.cn", "net.cn", "org.cn", "gov.cn", "edu.cn", "ac.cn", "mil.cn",
    "com.hk", "com.tw", "com.mo",
    "co.uk", "org.uk", "ac.uk", "gov.uk",
    "com.au", "net.au", "org.au",
    "co.jp", "ne.jp", "or.jp", "ac.jp", "go.jp",
    "com.sg", "com.my", "com.ph", "com.vn", "co.kr", "co.th",
    "com.br", "com.mx", "com.tr", "co.in", "co.za", "com.ua",
    "github.io", "gitlab.io", "appspot.com", "herokuapp.com", "vercel.app",
    "pages.dev", "web.app", "cloudfront.net", "azurewebsites.net",
    "netlify.app", "surge.sh", "firebaseapp.com", "readthedocs.io",
}


def _normalize_host(host: str) -> str:
    """主机名归一化到注册域（eTLD+1）：去 www. 前缀，子域归一到主域。

    如 a.b.com → b.com、www.baidu.com → baidu.com；但 a.x.com.cn → x.com.cn
    （com.cn 为公共后缀，不归到 com.cn），user.github.io 保持原样。
    """
    host = host.lower().strip()
    if host.startswith("www."):
        host = host[4:]
    if not host or host.replace(".", "").isdigit():  # IP 地址不归一
        return host
    parts = host.split(".")
    if len(parts) <= 2:
        return host
    if ".".join(parts[-2:]) in PUBLIC_SUFFIXES:
        return ".".join(parts[-3:])
    return ".".join(parts[-2:])


def _favicon_host(host: str) -> str:
    """favicon 专用归一：仅小写 + 去 www.，保留完整子域与非标端口。

    通用方案：不做 eTLD+1 归一，所有域名均保留 full_host，
    由 favicons.get_favicon 负责分级回退（full → base）。
    host 可为 `hostname` 或 `hostname:port`（如 example.com:3456）。
    """
    host = host.lower().strip()
    # 分离端口
    port = ""
    if ":" in host:
        # 处理 IPv6 带方括号的情况暂不考虑，书签多为域名
        h, p = host.rsplit(":", 1)
        if p.isdigit():
            host, port = h, p
            if port in ("80", "443"):
                port = ""
        # 非数字端口保持原样（不常见）
    if host.startswith("www."):
        host = host[4:]
    if not host:
        return ""
    return f"{host}:{port}" if port else host


def favicon_url(url: str) -> str:
    """站点 favicon：本地代理端点（保留完整子域与非标端口，服务端分级回退）。"""
    parsed = urlparse(url)
    # netloc 保留端口，hostname 丢端口；需保留非标端口以区分同域不同服务（如 example.com:3456）
    host = parsed.hostname or ""
    port = str(parsed.port) if parsed.port else ""
    # 80/443 视为默认端口不保留
    if port in ("80", "443", ""):
        raw = host
    else:
        raw = f"{host}:{port}"
    host = _favicon_host(raw)
    return f"/api/favicon/{host}" if host else ""


def export_html(bookmarks: list[BookmarkItem]) -> str:
    """导出为 Netscape 书签 HTML：按分类输出 H3 分组，未分类放根级；ICON 写入 favicon。"""
    lines = [
        "<!DOCTYPE NETSCAPE-Bookmark-file-1>",
        '<META HTTP-EQUIV="Content-Type" CONTENT="text/html; charset=UTF-8">',
        "<TITLE>Bookmarks</TITLE>",
        "<H1>Bookmarks</H1>",
        "<DL><p>",
    ]
    grouped: dict[str, list[BookmarkItem]] = {}
    for b in bookmarks:
        grouped.setdefault(b.category or "", []).append(b)
    for cat in sorted(grouped):
        if cat:
            lines.append(f'    <DT><H3>{html_escape.escape(cat)}</H3>')
            lines.append("    <DL><p>")
            for b in grouped[cat]:
                icon_attr = f' ICON="{html_escape.escape(b.icon, quote=True)}"' if b.icon else ""
                lines.append(f'        <DT><A HREF="{html_escape.escape(b.url, quote=True)}"{icon_attr}>{html_escape.escape(b.title)}</A>')
            lines.append("    </DL><p>")
        else:
            for b in grouped[cat]:
                icon_attr = f' ICON="{html_escape.escape(b.icon, quote=True)}"' if b.icon else ""
                lines.append(f'    <DT><A HREF="{html_escape.escape(b.url, quote=True)}"{icon_attr}>{html_escape.escape(b.title)}</A>')
    lines.append("</DL><p>")
    return "\n".join(lines)


def export_json(bookmarks: list[BookmarkItem]) -> str:
    """导出为 JSON 数组，结构与导入格式一致（导出 → 再导入闭环）。"""
    return json.dumps(
        [
            {
                "title": b.title,
                "url": b.url,
                "icon": b.icon or "",
                "category": b.category or "",
            }
            for b in bookmarks
        ],
        ensure_ascii=False,
        indent=2,
    )