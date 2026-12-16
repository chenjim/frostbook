"""系统默认书签：首页未登录时展示，只读、内置不可修改（不落库）。

内容为精心挑选的常用站点示例，仅用于首页演示与 SEO，不影响个人数据。
"""

# 首页（未登录）SEO 元信息
DEFAULT_TITLE = "清霜书签 — 免费在线书签收藏与整理"
DEFAULT_DESCRIPTION = (
    "清霜书签是本地自托管的智能书签管理工具，支持 Chrome/Edge/Firefox 书签一键导入、"
    "LLM 自动保守分类、URL 秒级添加补全，多用户隔离、数据完全私有。首页展示精选常用站点导航。"
)
DEFAULT_KEYWORDS = (
    "清霜书签,书签管理,书签分类,Chrome书签导入,Firefox书签,Edge书签,LLM分类,"
    "自托管书签,书签整理,在线书签,网址导航"
)
DEFAULT_OG_TITLE = "清霜书签 — 精选常用站点导航"
DEFAULT_OG_DESCRIPTION = (
    "基于 LLM 的本地自托管书签工具，浏览器书签一键导入、智能去重与保守分类，"
    "URL 秒级添加，数据完全私有。首页提供精选常用站点导航。"
)

# 默认书签：分组 -> 站点列表。结构对齐 dashboard_data 的 groups。
DEFAULT_BOOKMARKS: list[dict] = [
    {
        "name": "AI 工具",
        "bookmarks": [
            {"title": "ChatGPT", "url": "https://chat.openai.com"},
            {"title": "Claude", "url": "https://claude.ai"},
            {"title": "Google Gemini", "url": "https://gemini.google.com"},
            {"title": "DeepSeek", "url": "https://chat.deepseek.com"},
            {"title": "文心一言", "url": "https://yiyan.baidu.com"},
            {"title": "通义千问", "url": "https://tongyi.aliyun.com"},
            {"title": "Kimi", "url": "https://kimi.moonshot.cn"},
            {"title": "智谱清言", "url": "https://chatglm.cn"},
            {"title": "豆包", "url": "https://www.doubao.com"},
        ],
    },
    {
        "name": "开发",
        "bookmarks": [
            {"title": "GitHub", "url": "https://github.com"},
            {"title": "GitLab", "url": "https://gitlab.com"},
            {"title": "Gitee", "url": "https://gitee.com"},
            {"title": "Stack Overflow", "url": "https://stackoverflow.com"},
            {"title": "MDN Web Docs", "url": "https://developer.mozilla.org"},
            {"title": "菜鸟教程", "url": "https://www.runoob.com"},
            {"title": "掘金", "url": "https://juejin.cn"},
            {"title": "V2EX", "url": "https://www.v2ex.com"},
            {"title": "Hacker News", "url": "https://news.ycombinator.com"},
        ],
    },
    {
        "name": "效率",
        "bookmarks": [
            {"title": "Notion", "url": "https://www.notion.so"},
            {"title": "飞书", "url": "https://www.feishu.cn"},
            {"title": "印象笔记", "url": "https://www.yinxiang.com"},
            {"title": "ProcessOn", "url": "https://www.processon.com"},
            {"title": "石墨文档", "url": "https://shimo.im"},
            {"title": "语雀", "url": "https://www.yuque.com"},
            {"title": "滴答清单", "url": "https://www.dida365.com"},
            {"title": "幕布", "url": "https://mubu.com"},
        ],
    },
    {
        "name": "设计",
        "bookmarks": [
            {"title": "Figma", "url": "https://www.figma.com"},
            {"title": "Dribbble", "url": "https://dribbble.com"},
            {"title": "Behance", "url": "https://www.behance.net"},
            {"title": "iconfont", "url": "https://www.iconfont.cn"},
            {"title": "UI 中国", "url": "https://www.ui.cn"},
            {"title": "站酷", "url": "https://www.zcool.com.cn"},
            {"title": "花瓣", "url": "https://huaban.com"},
            {"title": "ColorHunt", "url": "https://colorhunt.co"},
        ],
    },
    {
        "name": "资讯",
        "bookmarks": [
            {"title": "少数派", "url": "https://sspai.com"},
            {"title": "知乎", "url": "https://www.zhihu.com"},
            {"title": "36氪", "url": "https://36kr.com"},
            {"title": "虎嗅", "url": "https://www.huxiu.com"},
            {"title": "澎湃新闻", "url": "https://www.thepaper.cn"},
            {"title": "IT 之家", "url": "https://www.ithome.com"},
            {"title": "Solidot", "url": "https://www.solidot.org"},
            {"title": "开源中国", "url": "https://www.oschina.net"},
        ],
    },
    {
        "name": "影音",
        "bookmarks": [
            {"title": "哔哩哔哩", "url": "https://www.bilibili.com"},
            {"title": "YouTube", "url": "https://www.youtube.com"},
            {"title": "网易云音乐", "url": "https://music.163.com"},
            {"title": "QQ 音乐", "url": "https://y.qq.com"},
            {"title": "Spotify", "url": "https://open.spotify.com"},
            {"title": "爱奇艺", "url": "https://www.iqiyi.com"},
            {"title": "腾讯视频", "url": "https://v.qq.com"},
            {"title": "优酷", "url": "https://www.youku.com"},
        ],
    },
    {
        "name": "购物",
        "bookmarks": [
            {"title": "淘宝", "url": "https://www.taobao.com"},
            {"title": "京东", "url": "https://www.jd.com"},
            {"title": "拼多多", "url": "https://www.pinduoduo.com"},
            {"title": "天猫", "url": "https://www.tmall.com"},
            {"title": "闲鱼", "url": "https://www.goofish.com"},
            {"title": "唯品会", "url": "https://www.vip.com"},
            {"title": "苏宁易购", "url": "https://www.suning.com"},
            {"title": "Amazon", "url": "https://www.amazon.com"},
        ],
    },
]


def default_groups() -> list[dict]:
    """返回默认书签的分组结构，含分类 id（用索引占位）与书签字段（icon 走本地 favicon 代理）。"""
    from .importers import favicon_url

    groups = []
    for idx, g in enumerate(DEFAULT_BOOKMARKS):
        groups.append(
            {
                "id": None,
                "name": g["name"],
                "bookmarks": [
                    {
                        "id": None,
                        "title": b["title"],
                        "url": b["url"],
                        "icon": favicon_url(b["url"]),
                    }
                    for b in g["bookmarks"]
                ],
            }
        )
    return groups


def default_categories() -> list[str]:
    return [g["name"] for g in DEFAULT_BOOKMARKS]
