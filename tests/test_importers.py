"""HTML/JSON 解析、去重、过滤、导出测试。"""
from app import importers


NESTED_HTML = """<!DOCTYPE NETSCAPE-Bookmark-file-1><DL><p>
<DT><H3>A</H3><DL><p>
<DT><A HREF="http://a.com">A 书签</A>
<DT><H3>B</H3><DL><p>
<DT><A HREF="http://b.com">B 书签</A>
<DT><H3>C</H3><DL><p>
<DT><A HREF="http://c.com">C 书签</A>
</DL><p></DL><p></DL><p>
<DT><A HREF="http://root.com">根书签</A>
</DL><p>"""


def test_parse_netscape_category_rules():
    items = importers.parse_bookmarks(NESTED_HTML)
    cats = {i.url: i.category for i in items}
    assert cats["http://a.com"] == "A"
    assert cats["http://b.com"] == "A-B"
    assert cats["http://c.com"] == "B-C"
    assert cats["http://root.com"] is None


def test_parse_chrome_toolbar_ignored():
    html = """<!DOCTYPE NETSCAPE-Bookmark-file-1><DL><p>
<DT><H3>书签栏</H3><DL><p>
<DT><A HREF="http://direct.com">顶层直接书签</A>
<DT><H3>Agent</H3><DL><p>
<DT><A HREF="http://agent.com">Agent 书签</A>
<DT><H3>子类</H3><DL><p>
<DT><A HREF="http://sub.com">子类书签</A>
</DL><p></DL><p></DL><p>
</DL><p>"""
    items = importers.parse_bookmarks(html)
    cats = {i.url: i.category for i in items}
    # 书签栏 被忽略：顶层直接书签未分类，子目录直接用目录名
    assert cats["http://direct.com"] is None
    assert cats["http://agent.com"] == "Agent"
    assert cats["http://sub.com"] == "Agent-子类"


def test_parse_chinese_category_truncated_by_chars():
    """分类名统一按字符截断：中文文件夹名也可保留 10 字（不再按显示宽度只留 5 字）。"""
    html = """<!DOCTYPE NETSCAPE-Bookmark-file-1><DL><p>
<DT><H3>开发工具收藏夹子目录名</H3><DL><p>
<DT><A HREF="http://cn.com">中文分类书签</A>
</DL><p>
</DL><p>"""
    items = importers.parse_bookmarks(html)
    assert items[0].category == "开发工具收藏夹子目录"


def test_parse_bytes():
    items = importers.parse_bookmarks(NESTED_HTML.encode("utf-8"))
    assert len(items) == 4


def test_clean_filters_and_dedup():
    items = [
        importers.BookmarkItem("js", "javascript:void(0)"),
        importers.BookmarkItem("chrome", "chrome://settings"),
        importers.BookmarkItem("about", "about:blank"),
        importers.BookmarkItem("data", "data:text/html,xxx"),
        importers.BookmarkItem("d1", "http://d.com"),
        importers.BookmarkItem("d2", "http://d.com"),
        importers.BookmarkItem("ok", "https://ok.com"),
    ]
    cleaned = importers.clean_items(items)
    assert [i.url for i in cleaned] == ["http://d.com", "https://ok.com"]


def test_clean_truncates_lengths():
    items = [
        importers.BookmarkItem("x" * 50, "http://ok.com", category="c" * 30)
    ]
    cleaned = importers.clean_items(items)
    assert cleaned[0].title == "x" * importers.MAX_TITLE_WIDTH
    assert len(cleaned[0].category) == importers.MAX_CATEGORY


def test_display_width():
    assert importers.display_width("abc") == 3
    assert importers.display_width("中文") == 4
    assert importers.display_width("a中b") == 4


def test_truncate_by_width():
    assert importers.truncate_by_width("a" * 50) == "a" * 40
    assert importers.truncate_by_width("中" * 30) == "中" * 20
    assert importers.truncate_by_width("中文") == "中文"  # 未超限原样返回
    assert importers.truncate_by_width("a中", max_width=2) == "a"  # 不残留半个全角字符
    assert importers.display_width(importers.truncate_by_width("中a" * 30)) <= importers.MAX_TITLE_WIDTH


def test_parse_json():
    content = '[{"title": "t", "url": "http://x.com", "category": "工具"}]'
    items = importers.parse_bookmarks(content)
    assert len(items) == 1
    assert items[0].category == "工具"


def test_parse_invalid_json():
    assert importers.parse_bookmarks("not json at all") == []


def test_export_html_roundtrip():
    items = [
        importers.BookmarkItem("a", "http://a.com", category="工具"),
        importers.BookmarkItem("r", "http://r.com"),
    ]
    html = importers.export_html(items)
    parsed = importers.parse_bookmarks(html)
    assert {(i.title, i.category) for i in parsed} == {("a", "工具"), ("r", None)}


def test_export_json_roundtrip():
    items = [
        importers.BookmarkItem("a", "http://a.com", category="工具"),
        importers.BookmarkItem("r", "http://r.com"),
    ]
    parsed = importers.parse_bookmarks(importers.export_json(items))
    assert {(i.title, i.category) for i in parsed} == {("a", "工具"), ("r", None)}


def test_favicon_url():
    assert importers.favicon_url("http://example.com/x") == "/api/favicon/example.com"
    # www 前缀归一化
    assert importers.favicon_url("http://www.example.com/x") == "/api/favicon/example.com"
    # 任意子域保留完整（通用方案，分级回退由 favicons 处理）
    assert importers.favicon_url("http://a.b.com/") == "/api/favicon/a.b.com"
    # aliyun 产品级独立
    assert importers.favicon_url("https://codeup.aliyun.com/") == "/api/favicon/codeup.aliyun.com"
    assert importers.favicon_url("https://tongyi.aliyun.com/") == "/api/favicon/tongyi.aliyun.com"
    assert importers.favicon_url("https://yundun.console.aliyun.com/") == "/api/favicon/yundun.console.aliyun.com"


def test_normalize_host():
    assert importers._normalize_host("a.b.com") == "b.com"
    assert importers._normalize_host("www.baidu.com") == "baidu.com"
    assert importers._normalize_host("image.baidu.com") == "baidu.com"
    assert importers._normalize_host("baidu.com") == "baidu.com"
    # 公共后缀：com.cn 只归到末三级
    assert importers._normalize_host("a.x.com.cn") == "x.com.cn"
    assert importers._normalize_host("baidu.com.cn") == "baidu.com.cn"
    # 私有托管后缀：github.io 子域保持原样
    assert importers._normalize_host("user.github.io") == "user.github.io"
    # IP 不归一
    assert importers._normalize_host("192.168.1.1") == "192.168.1.1"