# 清霜书签 (FrostBook)

基于 LLM 自动整理书签的本地自托管导航应用。多用户隔离、邮箱验证码登录、导入即分类。

在线体验：<https://abn.h89.cn/>

Self-hosted bookmark manager with LLM-powered auto-categorization: import browser bookmarks and let AI sort them. Multi-user, email-code login, Docker deployment.

## 功能

- 邮箱验证码登录（未注册自动建号），多用户数据隔离
- 导入浏览器书签（Chrome / Edge / Firefox 导出的 HTML 或 JSON），LLM 自动分类（后台异步，保留原分类，保守调整）
- 快速添加：仅填 URL，自动抓正文 + LLM 补全标题 / 分类 / 描述
- 自动整理：LLM 推荐分类方案，确认后全量重分类
- 书签增删改、分组/书签拖动排序、按标题 / URL / 拼音（首字母与全拼）搜索
- AI 语义搜索（可选）：embedding 向量 + reranker 精排，可离线补描述与建索引
- 回收站（30 天自动清理）、死链检测（403 单独归类为被拦截）
- 导出 HTML（Netscape） / JSON，支持导出再导入闭环
- 管理后台（`ADMIN_EMAILS` 指定管理员，可禁用 / 删除用户）
- 亮 / 暗双主题，顶部栏一键切换

## 本地运行

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env      # 填写 LLM / SMTP / SESSION_COOKIE_SECRET
python -m uvicorn app.main:app --host 127.0.0.1 --port 45680
```

浏览器访问 http://127.0.0.1:45680

## Docker 部署

```bash
cp .env.example .env      # 填写配置（PORT 会被容器覆盖为 45620）
docker compose up -d --build
```

浏览器访问 http://<宿主>:45680

## HTTPS

docker-compose 仅提供 HTTP；HTTPS（宿主端口 45686）由外部 nginx 反代，TLS 终结后转发到 `127.0.0.1:45680`，并建议配置接口限流（见 docs/architecture.md「nginx 反代限流建议」）。

## 配置（环境变量）

| 变量 | 说明 |
|---|---|
| LLM_BASE_URL / LLM_API_KEY / LLM_MODEL | OpenAI 兼容 API（必填） |
| SMTP_HOST / SMTP_PORT / SMTP_USER / SMTP_PASS / SMTP_FROM | 验证码邮件发送（必填，465 SSL / 587 STARTTLS） |
| SESSION_COOKIE_SECRET | session cookie 密钥，强随机（必填，`openssl rand -hex 32`） |
| PORT | 监听端口（本地 45680；Docker 内由 compose 覆盖为 45620） |
| DB_PATH | SQLite 路径（默认 ./data/bookmarks.db） |
| FAVICON_CACHE_DIR / FAVICON_PROXY | 图标缓存目录 / 外网抓取代理（jina 抓取、检查代理默认沿用） |
| EMBEDDING_MODEL / EMBEDDING_BASE_URL / EMBEDDING_API_KEY | 语义搜索（可选，配置模型名即启用） |
| RERANKER_MODEL / RERANKER_BASE_URL / RERANKER_API_KEY | reranker 精排（可选，需先启用语义搜索） |
| ADMIN_EMAILS | 管理员邮箱（逗号分隔，登录时自动提升） |
| MAX_BOOKMARKS_PER_USER / TRASH_RETENTION_DAYS / TRASH_MAX_SIZE | 配额与回收站策略（默认 1000 / 30 天 / 100 条） |
| CHECK_TIMEOUT / CHECK_CONCURRENCY / CHECK_REFERER / CHECK_PROXY | 死链检测参数 |
| IP_SEND_* / GLOBAL_SEND_PER_HOUR / GLOBAL_SEND_PER_DAY | 验证码发送限流 |
| FETCH_ALLOW_PRIVATE | 是否允许抓取内网/回环正文，默认 false（SSRF 防护） |
| NOTICE | 顶部通知栏文案，默认空 |

完整变量与注释见 [.env.example](.env.example)。

## 测试

```bash
pytest
```

覆盖：HTML/JSON 解析与分类名规则、去重过滤、导出往返、LLM 输出解析与归一化、验证码登录/限频/锁定、抓取降级链与 SSRF 防护、缓存命中与失效。