# 软件架构实现计划

## 技术选型

| 组件 | 选型 | 说明 |
|---|---|---|
| Web 框架 | FastAPI | 异步、类型清晰、自带 API 文档 |
| ORM / 数据模型 | SQLModel | SQLAlchemy + Pydantic，轻量 |
| 数据库 | SQLite | 单文件，Docker 卷持久化 |
| 模板 | Jinja2 | 服务端渲染，无构建步骤 |
| LLM 调用 | openai SDK | 兼容任意 base_url / model |
| 正文抓取 | jina reader + httpx | 抓正文，带两级降级；jina 阶段走外网代理 |
| 站点图标 | 多源回退 + 磁盘缓存 | 站点自身 /favicon.ico → unavatar.io 聚合源，落盘后纯本地服务 |
| 会话 | DB session token + HttpOnly cookie | 服务端状态化 session |
| 验证码邮件 | smtplib | 标准库，零额外依赖 |
| 后台任务 | threading + SQLite 任务表 | 导入分类 / 快速添加补全异步执行（进程内线程）；死链扫描用进程内 job 状态（无表） |
| 缓存 | 进程内 dict + TTL | 零依赖，导航页读缓存、写操作失效 |
| 测试 | pytest + TestClient | 覆盖核心逻辑 |

## 目录结构

```
frostbook/
├── docker-compose.yml      # 服务编排，映射端口 45680，挂载 data 卷
├── Dockerfile              # Python 镜像 + 依赖 + 启动
├── requirements.txt        # Python 依赖
├── .env.example            # 环境变量模板（LLM / SMTP / 端口等）
├── README.md               # 使用说明
├── app/
│   ├── __init__.py
│   ├── main.py             # FastAPI 入口，注册路由与静态资源
│   ├── config.py           # 从环境变量读取配置
│   ├── db.py               # SQLModel 模型 + 建库
│   ├── cache.py            # 进程内 TTL 缓存（按用户），写操作失效
│   ├── mailer.py           # SMTP 发送验证码邮件
│   ├── auth.py             # 登录/登出、验证码生成与校验、session 校验
│   ├── importers.py        # HTML(Netscape) / JSON 书签解析、清洗去重、导出
│   ├── fetcher.py          # jina reader 抓正文（走外网代理）+ 两级降级
│   ├── favicons.py         # 站点图标代理：多源回退抓取 + 磁盘缓存
│   ├── checker.py          # 死链检测：后端批量探测书签可达性（SSRF 前置校验，并发受限）
│   ├── llm.py              # OpenAI 兼容调用：批量分类、快速添加补全（均为后台任务）
│   ├── embeddings.py       # 语义搜索：embedding 向量化、增量索引任务、余弦检索（EMBEDDING_MODEL 配置后启用）
│   ├── defaults.py          # 系统默认书签（首页未登录展示，内置只读不落库）
│   ├── routers/
│   │   ├── __init__.py
│   │   ├── pages.py        # 页面路由（首页/关于/登录/导航页）
│   │   ├── api.py          # API 路由（书签 CRUD、分类重命名、导入/进度、快速添加、favicon 代理）
│   │   └── admin.py        # Admin 后台（管理全部用户：查看/禁用启用/物理删除）
│   ├── templates/          # Jinja2 模板
│   │   ├── base.html       # 布局骨架
│   │   ├── about.html      # 关于页介绍（/about）
│   │   ├── login.html
│   │   ├── index.html      # 首页与导航页（分组 + 搜索/拼音 + 导入/进度 + 主题切换 + 默认书签只读模式）
│   │   └── admin.html      # 管理后台页（/admin，用户列表 + 禁用/删除）
│   └── static/
│       ├── style.css       # 极简样式 + 亮暗主题 CSS 变量
│       ├── theme.js        # 主题切换：跟随系统偏好 + localStorage 覆盖
│       ├── pinyin.js       # 中文拼音映射（pypinyin 生成，heteronym 全读音，纯前端）
│       └── img/
│           ├── favicon.svg               # 站点标签页图标（书签丝带 + AI 星）
│           └── favicon-placeholder.svg   # 无图标时的默认占位图
├── tests/                  # pytest 测试
│   ├── __init__.py
│   ├── conftest.py         # 测试夹具（内存数据库、TestClient）
│   ├── test_importers.py   # HTML/JSON 解析、去重、过滤
│   ├── test_llm.py         # LLM 输出 JSON 解析、分类归一化
│   ├── test_embeddings.py  # 语义搜索：向量打包/余弦/索引失效 + 搜索排序与增删改挂钩（假 embedding）
│   ├── test_auth.py        # 验证码登录/会话/未登录拦截
│   ├── test_rate_limit.py  # IP 限流/全局发送上限
│   ├── test_fetcher.py     # 抓取降级链
│   └── test_cache.py       # 缓存命中 / 写操作失效
└── data/                   # SQLite 数据文件（Docker 卷）
```

## 数据模型

```
User
  id          int PK
  email       str unique
  created_at  datetime
  is_admin    bool   # 管理员（登录时若邮箱在 ADMIN_EMAILS 则自动置 1，幂等）
  disabled    bool   # 禁用：无法登录、已登录 session 立即失效；可启用恢复
  deleted_at  datetime nullable # 遗留软删时间（历史数据；登录命中即物理清除，正常账号为 NULL）

Session
  id          int PK
  user_id     FK User（级联删除）
  token       str unique      # secrets.token_urlsafe(32) 生成
  created_at  datetime
  expires_at  datetime        # 默认 30 天后过期

EmailCode
  id          int PK
  email       str
  code        str
  expires_at  datetime
  created_at  datetime

Category
  id          int PK
  user_id     FK User（级联删除）
  name        str
  sort_order  int  # 分组拖动排序，每用户维度，0..n-1
  unique (user_id, name)

Bookmark
  id          int PK
  user_id     FK User（级联删除）
  category_id FK Category    # 可为空，空表示未分类
  title       str
  url         str
  icon        str   # favicon URL，可为空（历史 description 字段保留兼容但不再使用）
  sort_order  int  # 组内/跨组拖动排序，同组内 0..n-1，新书签插末尾
  created_at  datetime
  updated_at  datetime
  deleted_at  datetime nullable # 软删时间，NULL 表示正常，30 天后自动彻底删除
  unique (user_id, url)  # 含回收站数据；应用层对回收站 URL 冲突返回“已在回收站”

BookmarkEmbedding        # 语义向量，与书签一对一（F11 语义搜索）
  id          int PK
  bookmark_id int unique FK Bookmark（级联删除）
  user_id     FK User（级联删除）
  model       str        # 生成向量的模型名，与当前配置不一致视为过期
  dim         int
  text_hash   str        # 嵌入文本（标题+URL+描述）SHA1，内容变化即过期
  vector      bytes      # float32 小端打包（1024 维约 4KB）

ImportJob
  id          int PK
  user_id     FK User（级联删除）
  status      str    # pending / processing / done / failed
  job_type    str    # import / reorganize / embed（语义索引）/ describe（补描述），进度接口复用
  total       int
  processed   int
  created_at  datetime
  finished_at datetime
```

用户数据隔离由 `user_id` 保证，所有查询强制带当前用户过滤。

## 缓存策略

- 导航页数据（用户的分组 + 书签列表）按 `user_id` 缓存于进程内 dict，TTL 60s；回收站不计入分组/配额/导出。
- 读取路径：命中直接返回；未命中查库（`deleted_at IS NULL`）并写入缓存。
- 失效：书签增删改（含软删/还原/彻底删除/清空）、导入、分类任务完成、快速添加等写操作后 `invalidate(user_id)`，下次读取重建。
- 线程安全：dict 访问加锁（请求线程与后台分类线程并发）；单进程部署下足够，无需 Redis。

## 核心流程

### 0. LLM 调用基础设施（llm.py `_chat`）
- 所有 LLM 调用（分类、推荐分类、快速补全、归一化）统一走 `_chat()`，由 `tenacity` 提供应用层退避重试：
  - 最多尝试 4 次，指数退避 1s→2s→4s→8s（封顶 10s）；
  - 仅对可恢复异常重试：`APIConnectionError`（网络）、`RateLimitError`（限流）、`InternalServerError`（LLM 服务端 5xx）；
  - 认证错误、参数错误等不可恢复异常不重试，直接抛出；
  - 4 次仍失败则原样抛出异常，由上层（`run_classify_job`/`run_reorganize_job`/`run_quick_complete`）的 `except Exception` 捕获，标记任务 failed，不影响已处理数据。
- OpenAI SDK 自身也有默认 2 次网络层重试（`max_retries=2`），与应用层重试叠加，进一步降低瞬时网络问题导致任务失败的概率。
- JSON 格式错误（LLM 输出不合规）不属于重试范畴：`extract_json` 解析失败直接返回空结果，该批次书签保留原状态（未分类/旧分类），不阻塞整体任务。

### 1. 导入（api.py → importers.py）
1. 解析 HTML / JSON 文件，提取 `(title, url)` 列表，并尽量提取原始分类（HTML 文件夹层级 / JSON 分类字段）；分类名取书签所在目录路径的「最后 1~2 级」拼接：仅 1 级时用该目录名，≥2 级时取最后两级拼接（A/B →「A-B」，A/B/C →「B-C」）；忽略 Chrome 标准顶层目录（书签栏等），顶层直接书签归未分类。
2. 清洗：去重（同 URL）、过滤 `javascript:` / `chrome://` / `about:` 等无用链接。
3. 逐条落库：有原始分类的关联 / 创建对应 `Category`；无原始分类的 `category_id` 置空（未分类），图标按域名取 favicon。
4. 创建 `ImportJob`（status=pending），启动后台线程执行分类。

### 1.1 后台分类任务（llm.py，threading 线程）
1. 将 `ImportJob` 标记为 processing。
2. 仅对「未分类」书签分批（如 20 条一批）调用 LLM，prompt 提供现有分类清单，要求：
   - 优先归入现有分类；确无合适分类时才新增分类，新分类命名贴近现有风格；
   - 已有分类的书签不做主动重排。
3. 跨批归一化：仅对明显同义的分类保守合并、修正命名，生成最终分组（分类名不存在则自动创建）。
4. 更新书签 `category_id`，逐条累加 `ImportJob.processed`。
5. 完成后标记 done 并失效 dashboard 缓存；异常标记 failed 并同样失效缓存。

前端 `GET /`（已登录）轮询 `ImportJob` 状态，展示分类进度。

### 1.2 自动整理（全量重分类）（api.py → llm.py 后台线程）
1. **推荐分类方案**：`POST /api/reorganize/suggest` 分析全部书签标题，LLM 推荐新分类（`suggest_categories`：单次最多 5 个，且「现有 + 推荐」总数封顶 12，现有 ≥12 时不再推荐、不发起 LLM 调用），返回现有分类 + 推荐分类（去重，排除同名）。
2. **启动重分类**：`POST /api/reorganize/start`，入参为用户确认的分类清单（≤ 20 个，去重 + 截断），创建 `ImportJob`（job_type=reorganize），启动后台线程 `run_reorganize_job`。
3. **后台任务执行**（llm.py，threading 线程，**先分类后清空保证数据安全**）：
   - 第一阶段：预建/复用分类（旧分类同名则复用其 ID + 更新 `sort_order`，新分类则创建），此阶段**不删除任何旧分类**；
   - 第二阶段：分批（20 条一批）严格分类（`classify_items_strict`，LLM 只能归入允许清单，非法分类名丢弃），更新书签 `category_id` + `sort_order`（插组末尾），累加 `ImportJob.processed`；未被 LLM 归入目标清单的书签保留原 `category_id`（保留旧分类，而非置空）；
   - 第三阶段：清理废弃旧分类（不在目标清单 + 无书签引用），仅在第二阶段**全部成功后**执行；
   - 完成后标记 done 并失效 dashboard 缓存；异常标记 failed（**任何阶段中断，旧分类结构仍完整保留，书签不会丢失**，用户可重新执行整理）。
4. **前端轮询**：`GET /api/import/jobs/{job_id}`（复用现有端点），根据 `job_type=reorganize` 显示「整理中」进度条，done 后自动刷新。

### 2. 快速添加（仅 URL）（api.py → llm.py 后台线程）
1. 同步落库：标题先用域名占位，`quick_status=pending`，图标按域名取 favicon URL（本地代理端点），秒回 `{ok, pending, bookmark}`（bookmark 为完整书签数据，前端据此局部插入占位卡片）。
2. 后台线程 `run_quick_complete`：
   - fetcher 抓正文（jina 走外网代理；降级链：jina → 直抓 → 无正文，DNS失败时 Fail-Closed）；
   - LLM 输出 `{title, category}`，优先归入现有分类，不存在则自动创建；
   - 仅覆盖非空字段（标题非空才替换域名占位）；失败保持域名标题兜底；
   - 结束（成功或异常）时清 `quick_status=None`，避免前端轮询等到超时。
3. 前端提交后不刷新页面：以域名标题就地插入占位卡片（呼吸动画提示补全中），每 1.5s 轮询 `GET /api/bookmarks/{id}/quick-status`，`done` 时按返回的最新数据就地更新卡片（标题/分类归属，归入新分类时动态创建分组）；书签被删（404）移除卡片；30s 超时停止轮询保留兜底标题。

### 2.1 站点图标代理（favicons.py）
- 前端直接引用 `GET /api/favicon/{host}`（软鉴权：已登录用户触发外网抓取；未登录仅读缓存、未命中返回占位图，零外网流量，杜绝刷流量放大）。
- 返回前统一压缩：超出 10KB 或最长边超 128px 的图标经 Pillow 缩放/降质，落盘缓存亦为压缩后字节；存量未压缩缓存按访问惰性压缩覆盖。
- 首页默认书签图标由启动后台线程预取填充缓存（`_prefetch_default_favicons`）。
- 端点按序回退：站点自身 `/favicon.ico`（复用 fetcher 的 SSRF 校验，最权威）→ 解析首页 `<link rel=icon>`（支持 `data:image/*;base64` 内联图标，如 52rd.com）→ 常见非标路径 → Google s2 / DuckDuckGo → unavatar → 默认占位图（200）；full_host 失败再按 eTLD+1 回退 base_host。
- 成功后字节落盘 `data/favicons/`（magic bytes 校验），此后纯本地服务；全部失败返回默认占位 SVG 并做 24h 失败记忆避免反复重试。
- favicon 源均为国内直连，无需外网代理。

### 2.2 死链检测（checker.py，后台线程）
- 入口：用户菜单「检测死链」→ 弹窗 → `POST /api/check` 启动扫描；前端轮询 `GET /api/check` 展示进度，完成后 `GET /api/check/broken` 拉取失效列表。
- 扫描范围：当前用户全部未删除书签；`ThreadPoolExecutor`（默认 8 并发）+ 单请求超时（默认 8s）受限。
- 探测方式：HEAD 优先（流式读取仅取状态码，不下载正文）；HEAD 返回 ≥400（含 404/500/403/405 等）时降级 GET 复核，规避站点不支持 HEAD 导致的状态码不一致误报；手动跟随重定向并逐跳重新做 SSRF 前置校验（上限 10 次请求，覆盖登录跳转陷阱长链）。
- 请求标识：完整浏览器 UA（伪装桌面 Chrome）+ `Accept` / `Accept-Language` + `Referer`（由 `CHECK_REFERER` 配置，默认不发送，裸域名自动补全为 `https://<host>/`），无 Cookie/自定义指纹头。
- 海外站点防误报：直连优先；直连超时 / 连接 / TLS / DNS 失败时，若配置代理（`CHECK_PROXY`，默认沿用 `FAVICON_PROXY`）则走代理重试一次，代理可达不判失效（代理返回真实 HTTP 状态码 / 被拦截时以其为准）；DNS 重试路径以 `relax_dns=True` 放行本地解析（交由代理远端解析），内网/禁访校验不放松；代理仍失败才按原状态标记。
- 状态 token：`ok` / `skip`（内网等主动跳过）/ `dns` / `timeout` / `conn` / `ssl` / `error` / `blocked`（HTTP 403，反爬/WAF 拦截，站点存活，单独归类、**不计入失效**）/ `http<状态码>`；仅 `ok` 正常，`skip` 与 `blocked` 不计入失效。
- 任务统计：`broken_count` 仅计真失效；`blocked` 单独计数；`/api/check/broken` 返回「真失效 + 被拦截」合并列表供弹窗展示，前端以橙色徽标区分。
- 列表顺序：保持检测完成顺序（`as_completed` 并发先后，失效与拦截统一按完成先后记录），不二次排序，保证行与「编辑/删除」操作一一对应。
- 结果存储：扫描期间失效列表存于每用户进程内 job 状态（`_jobs` + 锁，TTL 1 小时），不新增数据库表；扫描完成后前端将结果写入浏览器 localStorage（按用户隔离），弹窗打开不自动扫描、仅展示本地上次结果。
- 并发防重：同一用户已有 running 任务时再触发返回 400。

### 2.3 语义搜索（embeddings.py，EMBEDDING_MODEL 配置后启用）
1. **向量化**：书签「标题+URL+描述」拼为嵌入文本，调 OpenAI 兼容 `/embeddings`（`EMBEDDING_BASE_URL`/`EMBEDDING_API_KEY` 显式配置、缺失启动报错，tenacity 重试），float32 小端打包存 `BookmarkEmbedding.vector`，附模型名与文本 SHA1。
2. **失效判定**：`index_stats` 对比模型名与文本 hash，不一致或缺行即「未索引」；模型变更自动触发全量重建。
3. **索引时机**：手动新增链式单条补描述 `run_describe_bookmark`（meta 优先、LLM 兜底），finally 无论成败都重建该条向量；编辑书签与快速添加补全用 `schedule_embed_bookmark` 直接重嵌；导入分类任务完成后自动起 `job_type=describe` 任务（结束再链式 embed）；回收站还原单条后 `schedule_embed_bookmark`、一键还原链式 embed 任务；存量由 `POST /api/embeddings/reindex` 触发后台任务（`run_embed_job`，批量 64 条/请求，进度复用 `ImportJob` 与 `/api/import/jobs/{id}`）。软删书签时 API 显式删向量行，硬删靠 FK 级联。
4. **书签描述**（仅供嵌入文本，不改前端展示）：快速添加补全与手动新增时生成（`fetch_meta_description` 直抓 meta description / og:description 优先，走 `FAVICON_PROXY` 代理，LLM 一句话兜底；手动新增走单条 `run_describe_bookmark`）；存量由 `POST /api/bookmarks/describe` 触发 `job_type=describe` 后台任务（`run_describe_job`：meta 阶段按 `CHECK_CONCURRENCY` 并发抓取，缺的抓正文走 LLM 批量生成），完成后链式起 embed 任务重建向量。
5. **检索（两阶段）**：`POST /api/search/semantic` 将 query 向量化，与该用户全部未删除书签向量算余弦（纯 Python，≤1000 条毫秒级）；配置 `RERANKER_MODEL` 时对余弦召回 top 30 调网关 Jina 风格 `POST {base_url}/rerank` 按嵌入文本精排（rerank 失败降级回余弦序），返回前 N（≤100）；前端双轨并存：输入时即时过滤照常，防抖 600ms 并行调用，命中在页面顶部显示「✦ AI 语义匹配」区（不替换分组视图），未索引/缺描述时分别提供建索引、补描述入口。

### 3. 认证（auth.py + mailer.py）
1. 请求验证码：校验邮箱格式与发送频率，生成 6 位验证码存 `EmailCode`（5 分钟有效），mailer 通过 SMTP 发送。
2. 登录：校验邮箱 + 验证码，通过后删除已使用的验证码（防重放）；邮箱不存在则自动创建用户；若邮箱命中 `ADMIN_EMAILS` 白名单则置 `is_admin=True`（幂等）；`disabled` 的账号拒绝登录（提示“账号已被禁用，请联系管理员”）；命中遗留软删（`deleted_at` 非空）的账号则 `purge_user` 物理清除后按新用户建号（邮箱可复用）。
3. 生成 `secrets.token_urlsafe(32)` 写入 `Session` 表（`expires_at` 默认 30 天），Set-Cookie：`session=<token>`（`HttpOnly` + `SameSite=Lax`，HTTPS 下 `Secure`，`Path=/`，`Max-Age` 与服务端 session 同步 30 天；持久化 cookie，避免移动端关浏览器后反复登录）。
4. 登出：删除该 Session 记录，清 cookie。
5. 依赖注入（鉴权）：解析 cookie 中的 token → 查 `Session` 表 → 校验存在且未过期 → 加载当前用户；若用户 `disabled` 或 `deleted_at` 非空则删除其全部 session 并视为未登录（已登录会话立即失效）；页面路由未登录重定向到登录页，API 路由未登录返回 401。
6. 多用户隔离：所有查询强制带当前用户 `user_id` 过滤，书签 / 分类 / 导入任务均属当前用户。

### 3.1 Admin 后台（admin.py）
- 鉴权依赖 `get_admin_user`：基于 `get_api_user` 再校验 `user.is_admin`，非 admin 返回 403。
- `GET /admin`：后台页面，展示全部用户（邮箱、注册时间、书签数、分类数、角色、状态正常/禁用/已删除），标注当前用户。
- `GET /admin/api/users`：返回全部用户 + 书签/分类统计。
- `POST /admin/api/users/{id}/toggle`：禁用/启用切换；遗留软删（`deleted_at` 非空）的用户不可启用；不可对自己操作。
- `DELETE /admin/api/users/{id}`：物理删除（`purge_user`：书签/语义向量/分类/导入任务/session/验证码一并清除），邮箱释放可重新注册、不可恢复；不可对自己操作。
- CSRF 中间件放行 `/admin/api/` 路径。
- 入口：用户菜单在 `is_admin` 时显示「管理后台」链接。

### 3.2 防刷限流（auth.py）
- **应用层 IP 限流**（第一道闸）：基于客户端 IP（尊重 nginx `X-Forwarded-For`）限制发送频率，内存计数器，同 IP 最小间隔 / 每分钟上限 / 每小时上限，超限统一返回"发送过于频繁"。
- **全局发送上限**（第二道闸）：所有 IP 合计每小时 / 每天发送次数上限，防止单攻击者耗尽邮件配额，超限返回"系统发送量已达上限"。
- 与原有邮箱级 30 秒间隔叠加生效，三层限流互相独立。
- 参数可通过环境变量覆盖（`IP_SEND_INTERVAL`/`IP_SEND_PER_MINUTE`/`IP_SEND_PER_HOUR`/`GLOBAL_SEND_PER_HOUR`/`GLOBAL_SEND_PER_DAY`），启动时读取一次。

### 4. 页面路由（pages.py）
- `GET /`：首页。已登录渲染个人导航页；未登录渲染「默认书签」只读模式（`default=True`，数据来自 `defaults.py`，不落库），并展示登录提示横幅；首页可被搜索引擎索引（SEO）。
- `GET /about`：关于页（原首页介绍，未登录可见，公开）。
- `GET /login`、`POST /login`（发验证码 / 提交验证码登录）、`POST /logout`。
- 个人导航页（`/` 已登录）：按分组 `sort_order` 渲染（仅 `deleted_at IS NULL`），组内书签亦按 `sort_order` 排序；顶部栏显示回收站入口（Dialog，无角标）；前端 `pinyin.js` 纯前端拼音检索 + `SortableJS` 拖动（分类手柄 `≡`、书签手柄 `⋮⋮` 支持组内/跨组，`delay:80` 防误触，未分类置底不可拖）+ 单击 `h2` 空白处或单击 `▾` 收起/展开（`▾` 旋转，`max-height` + `opacity` 平滑，`localStorage` 按用户持久化，搜索时临时展开）。回收站为 Dialog，按 `deleted_at` 倒序展示，支持单条还原/彻底删除、一键还原/清空。个人中心菜单含「关于」入口，以及登出上方的危险操作「清空书签」「删除账号」（均二次弹窗确认）。

### 5. API 路由（api.py，均需登录，未登录返回 401）
- `POST /api/bookmarks`：添加书签（标题、URL、分类、可选描述 ≤120 字），每用户上限 1000 条（回收站不计入），超限 400；新书签插目标分组末尾（`sort_order=max+1`，仅统计 `deleted_at IS NULL`）；若 URL 已在回收站返回“已在回收站”提示；返回 `{ok, bookmark}`（bookmark 含 id/title/url/icon/category_id/category/description，前端据此局部插入卡片，不整页刷新）。
- `POST /api/bookmarks/quick`：快速添加，仅 URL，立即落库（`quick_status=pending`）+ 后台补全（秒回），同受 1000 上限约束，`category_id=None` 组末尾；回收站 URL 冲突同上；返回 `{ok, pending, bookmark}`。
- `GET /api/bookmarks/{id}/quick-status`：快速添加补全状态轮询，`pending`=补全中；`done` 时附带补全后的最新书签数据（供前端就地更新卡片）；不存在/非本人/已删除返回 404（前端据此移除已删卡片并停止轮询）。
- `PUT /api/bookmarks/{id}`：编辑（改分类时移至新组末尾；描述随表单整体提交，留空即清除），仅可编辑未删除书签；返回 `{ok, bookmark}`，前端就地更新卡片（含跨组移动）。
- `PUT /api/categories/order`：拖动重排分类，`{order:[id...]}` 全量校验。
- `PUT /api/bookmarks/order`：同组内重排，`{category_id, order:[id...]}` 全量校验（仅未删除）。
- `PUT /api/bookmarks/move`：跨组（含组内）拖动，`{bookmark_id, to_category_id, to_index}`，越界截断到末尾（仅未删除）。
- 前端搜索态拖动：搜索过滤只做 `display:none`，隐藏项视为钉住，`fillSlots` 把可见项新顺序回填到原全量槽位后再调上述接口（组内重排发全量 order；跨组移动用可见邻居映射 `to_index`），因此搜索中排序同样落库。
- `DELETE /api/bookmarks/{id}`：软删移入回收站（`deleted_at=now`），后重排原组 `sort_order` 连续；30 天后启动时自动彻底删除。
- `DELETE /api/bookmarks`：清空当前用户全部书签与分类（物理删除，含回收站），不可恢复；前端二次确认。
- `DELETE /api/account`：删除自己的账号（`purge_user` 物理清除全部数据），并清 cookie；前端二次确认后跳转登录页，原邮箱可重新注册。
- `PUT /api/categories/{id}`：重命名分类（该分类下所有书签跟随；校验非空、≤10 字、不重名、仅本人）。
- `GET /api/favicon/{host}`：站点图标代理（软鉴权：登录触发多源回退抓取，未登录仅读缓存；返回前压缩 ≤10KB/128px；未命中返回默认占位图）。
- `POST /api/import`：上传书签文件（HTML/JSON），落库后启动后台分类；单文件 ≤ 1 MB，超限返回 413；按每用户 1000 上限（仅计未删除）截断，新条目按组末尾 `sort_order` 追加。
- `GET /api/import/jobs/{job_id}`：查询分类/索引任务进度（job_type=embed 的语义索引任务复用此接口）。
- `POST /api/search/semantic`：AI 语义搜索，`{q, limit=20}` → `{results:[{id,title,url,icon,description,category,score}], unindexed, undescribed}`（description 供 AI 卡片 hover 提示，无描述为空串）；未启用（无 EMBEDDING_MODEL）返回 400，embedding 调用失败返回 502。
- `POST /api/embeddings/reindex`：启动语义索引后台任务（补建/重建缺失或过期向量），返回 `{ok, job_id}`；已全部索引时 `job_id=None`；未启用或无书签返回 400。
- `POST /api/bookmarks/describe`：启动补描述后台任务（缺描述书签生成一句话描述，meta 优先 + LLM 兜底），返回 `{ok, job_id}`；描述已齐全时 `job_id=None`。
- `GET /api/export?format=html|json`：导出当前用户全部书签（含分类，回收站不导出）。
- `GET /api/trash`：回收站列表（`deleted_at IS NOT NULL`，按删除时间倒序）。
- `POST /api/trash/{id}/restore`：还原单条到原分类末尾（若原分类已删则回未分类，受配额与 URL 冲突限制）。
- `DELETE /api/trash/{id}`：彻底删除单条。
- `POST /api/trash/restore_all`：一键还原全部（冲突/超限跳过，返回 restored/skipped）。
- `POST /api/trash/clear`：一键清空回收站。
- `POST /api/check`：启动死链扫描（当前用户全部未删除书签）；已有任务进行中返回 400。
- `GET /api/check`：扫描进度快照 `{status, total, processed, broken_count, skipped}`。
- `GET /api/check/broken`：异常书签列表（真失效 + 被拦截，含分类名与状态 token）。

### 5.1 导出（api.py → importers.py）
1. 查询当前用户全部未删除书签（含分类名，`deleted_at IS NULL`）。
2. `format=html`：渲染 Netscape 书签 HTML，按分组输出 `<DL><H3>分类`，未分类书签放根级；`ICON` 属性保留 favicon。
3. `format=json`：输出数组 `[{title, url, icon, category}]`，与导入格式一致。
4. 返回下载响应（`Content-Disposition: attachment`），文件名 `bookmarks_YYYYMMDD.{html,json}`。

### 5.2 回收站（api.py → db.py → pages.py）
- 删除 `DELETE /api/bookmarks/{id}` 改为软删 `deleted_at=now`，原组重排；配额/排序/导入/导出均过滤 `deleted_at IS NOT NULL`。
- 回收站最多 `TRASH_MAX_SIZE`（默认 100），满时 FIFO 硬删最旧；还原时校验配额与 URL 冲突，分类已删则回未分类，`sort_order` 插末尾。
- 启动 `cleanup_startup` 按 `TRASH_RETENTION_DAYS` 彻底删除超期数据 + 按用户 FIFO 裁剪超量（>100），并启动后台每小时周期性清理；回收站仅通过 Dialog 展示（`/api/trash` 按 `deleted_at` 倒序），无独立页面。

### 6. 配置（config.py）
从环境变量读取：`LLM_BASE_URL`、`LLM_API_KEY`、`LLM_MODEL`、`SMTP_HOST`、`SMTP_PORT`、`SMTP_USER`、`SMTP_PASS`、`SMTP_FROM`、`DB_PATH`、`SESSION_COOKIE_SECRET`、`PORT`、`FETCH_ALLOW_PRIVATE`（默认 false）、`FAVICON_CACHE_DIR`（图标缓存目录，默认 `data/favicons`）、`FAVICON_PROXY`（外网代理，favicon 与正文 jina 抓取共用，默认空）、`ADMIN_EMAILS`（管理员邮箱集合，逗号分隔，登录时自动提升）、`MAX_BOOKMARKS_PER_USER`（每用户上限，默认 1000，回收站不计入）、`TRASH_RETENTION_DAYS`（回收站保留天数，默认 30）、`TRASH_MAX_SIZE`（回收站最多保留条数，默认 100，FIFO）、`CHECK_TIMEOUT`（死链检测单请求超时秒数，默认 8）、`CHECK_CONCURRENCY`（死链检测并发数，默认 8）、`CHECK_REFERER`（探测请求 Referer，默认空即不发送）、`CHECK_PROXY`（死链检测代理，默认沿用 FAVICON_PROXY，直连失败时重试一次）。启动时校验必填项。
启动时优先加载根目录 `.env`（标准库解析，不覆盖已存在的环境变量），本地运行与 Docker（`env_file` 注入）共用同一套配置。

## 部署

### 本地运行
- 环境：Python 3.13。
- 步骤：`python -m venv .venv` → `pip install -r requirements.txt` → `cp .env.example .env` 并填写 LLM / SMTP 配置 → `python -m uvicorn app.main:app --host 127.0.0.1 --port 45680`。
- `DB_PATH` 默认 `./data/bookmarks.db`，首次启动自动建库建表。

### Docker 部署
- `Dockerfile`：`python:3.13-slim`，装依赖，复制代码，启动 uvicorn。
- `docker-compose.yml`：
  - 镜像本地构建；
  - 端口映射宿主 45680 → 容器 45620（容器内 `PORT=45620`，覆盖 `.env` 的本地端口）；
  - 挂载宿主 `./data` 目录持久化 SQLite；
  - 通过 `env_file` 读取 `.env`。
- 启动：`docker compose up -d --build`。
- HTTPS：docker-compose 仅提供 HTTP；HTTPS（宿主端口 45686）由后续外部 nginx 服务反代，TLS 终结后转发到应用 HTTP（127.0.0.1:45680），不在本 compose 内。

#### nginx 反代限流建议（IP 级第一道闸，应用层邮箱级限频兜底）

| 接口 | 速率 | burst |
|---|---|---|
| 发验证码 | 1 r/s | 5 |
| 提交验证码登录 | 2 r/s | 10 |
| 导入上传 | 1 r/s | 2 |
| 普通请求 / 静态 | 20 r/s | 40 |

- 超限返回 `429`（`limit_req_status 429;`）。
- 示例：
  ```
  limit_req_zone $binary_remote_addr zone=login:10m rate=1r/s;
  limit_req_zone $binary_remote_addr zone=api:10m rate=20r/s;
  limit_req_status 429;

  location /login { limit_req zone=login burst=5 nodelay; }
  location = /api/import { limit_req zone=login burst=2 nodelay; }
  location / { limit_req zone=api burst=40 nodelay; }
  ```

## 安全措施

### 1. 抓取与保存分离（SSRF 防护）
- 保存书签 URL / icon 仅允许 http/https scheme，**允许内网、回环、`.local` 域名**（由浏览器访问，不经服务端，无 SSRF 风险）。
- fetcher 抓正文（仅快速添加触发，服务端发请求）：
  - `FETCH_ALLOW_PRIVATE=false`（默认）：目标解析后若为回环 `127.0.0.0/8`、私网 `10/8` / `172.16/12` / `192.168/16`、链路本地 `fe80::/10`，**跳过正文抓取**，直接降级为「仅凭 URL 调用 LLM 判断分类」；DNS 解析失败时同样拒绝（Fail-Closed）；
  - `FETCH_ALLOW_PRIVATE=true`：允许抓取内网 / 回环地址（自托管可选开关）；
  - 任何模式下**永不请求** `169.254.169.254`（云 metadata）、`0.0.0.0` / `::`、链路本地；
  - 重定向后对最终目标重新做上述校验（含 jina 阶段）；请求超时（约 10s）、响应大小上限、重定向次数上限。
- checker 死链检测复用同一套校验基元（`_is_forbidden` / `_is_private_ip`）做**前置校验，不发起连接即判定**：云 metadata 等一律跳过；IP 字面量的私网/回环地址一律跳过（不受开关影响），域名解析出的私网地址默认跳过（受 `FETCH_ALLOW_PRIVATE` 控制）；DNS 解析失败按失效记录（代理重试路径仅放行本地解析）；重定向逐跳重新校验；只取状态码不落内容，并发与超时受限。
- 已知残余风险（接受）：前置校验与 httpx 实际连接各自独立解析域名，存在 **DNS rebinding / TOCTOU** 间隙——攻击者可在校验后、连接前切换解析指向内网。逐跳重定向亦复用该校验模式。此为 fetcher 既有加固基元的局限，不引入新的绕过面；若需彻底收敛，应改为「解析一次并 pin IP 连接」（当前未实现）。

### 2. URL scheme 白名单
- 书签 URL 与 favicon 仅允许 http/https，前后端双重校验，杜绝 `javascript:` / `data:` 等协议绕过转义触发 XSS；超长 URL（>2048）直接拒绝。
- LLM 补全产出的标题 / 分类渲染前经 Jinja2 转义。

### 3. 会话与 CSRF
- session cookie：`HttpOnly` + `SameSite=Lax`；经 nginx HTTPS 反代时加 `Secure`。
- 表单 POST（增删改、登出、上传）校验 Origin / Referer 与站点一致。

### 4. 验证码防爆破与滥用
- 单邮箱 / 单 IP 验证码错误次数限制（如 5 次后锁定 10 分钟）。
- 发送限频（防变相垃圾邮件）；登录响应统一「验证码已发送」，不区分邮箱是否注册（防枚举）。
- 过期验证码定期清理。
- 应用层 IP 限流：同 IP 最小间隔 30s、每分钟 5 次、每小时 30 次（可配置）。
- 全局发送上限：每小时 200 次、每天 1000 次（可配置），防止单攻击者耗尽邮件配额。

### 5. LLM 注入防护
- 分类 / 补全 prompt 强制输出严格 JSON，并对输出做强校验（字段缺失 / 非法值拒绝，test_llm 覆盖）。
- 恶意网页正文可能注入指令，以输出校验 + 渲染转义兜底，LLM 输出不做特权操作。

### 6. 导入解析
- 上传 Content-Type 不可信，按内容特征 sniff 判断 HTML / JSON。
- 不信任、不保存原始文件名；单文件 ≤ 1 MB。

### 7. 后台任务健壮性
- 分类线程捕获异常，`ImportJob` 正确落 done / failed。
- 进程重启后遗留 pending 任务处理策略：启动时将 pending 标记为 failed（不自动重试）。

### 8. 密钥与日志
- `SESSION_COOKIE_SECRET` 使用强随机值；API key / SMTP 密码仅存于 `.env`，不入库、不进日志。
- 日志不输出验证码、session token、Cookie 明文。

### 9. Docker 加固
- 容器内以非 root 用户运行（`USER` 指令）；`data/` 卷权限收紧；镜像基于 `python:3.13-slim`。

## 验证计划

- pytest 单元测试覆盖：
  - HTML / JSON 解析（构造样本），去重与过滤规则，导出 HTML/JSON（含分类，可回导入），上传超限（>1MB）被拒；
  - LLM 响应解析（合法 JSON、字段缺失、分类归一化、保留原分类）；
  - 验证码生成 / 校验 / 过期 / 重发限频，登录 / 登出 / 未登录拦截（页面重定向 / API 401）、session 过期；
  - 抓取降级链（mock jina 失败 → 直抓 → LLM 兜底）；
  - 死链检测（mock httpx/DNS）：状态分类、SSRF 前置拦截（私网/重定向逐跳）、HEAD→GET 降级、多用户隔离、并发防重；
  - 缓存命中 / 写操作后失效。
- 集成验证：`docker compose up -d --build` 后 curl 健康检查，浏览器走通 邮箱验证码登录 → 导入 → 异步分类 → 增删改 → 快速添加。

## 实施顺序

1. 脚手架：目录、requirements.txt、config.py、db.py（模型）、cache.py（TTL 缓存）。
2. mailer.py + auth.py（验证码登录）+ 页面路由 + 模板骨架。
3. importers.py（导入 + 导出）+ test_importers.py。
4. llm.py（含后台分类任务）+ fetcher.py + 对应测试。
5. api.py（CRUD / 导入 / 分类进度轮询 / 导出 / 快速添加）+ dashboard 模板（分组 + 搜索 + 分类进度）。
6. Dockerfile + docker-compose.yml + .env.example + README.md。
7. 全量 pytest + Docker 集成验证。