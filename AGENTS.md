# 项目要点

- 本地自托管书签导航：LLM 自动分类整理，多用户隔离，UI 极简
- 技术栈：Python 3.13 / FastAPI / SQLModel / SQLite / Jinja2（无构建步骤）
- 认证：邮箱验证码登录（未注册自动建号），Session token + HttpOnly cookie
- 导入 Chrome/Edge/Firefox 书签（HTML/JSON）：忽略 Chrome 顶层目录，分类名取「最后 1~2 级」拼接（A/B→A-B）；未分类书签由后台线程 LLM 保守分类
- 快速添加（仅 URL）：jina→直抓正文降级（SSRF 防护），LLM 补全标题/分类/描述
- 导出 HTML(Netscape)/JSON，与导入格式闭环
- 页面：首页/登录（单页两步）/导航页（分组+搜索+新增+导入+导出+主题切换）
- 部署：Docker（宿主 45680 → 容器 45620，挂载 `./data` 目录持久化）；HTTPS 45686 由外部 nginx 反代
- 测试：pytest 覆盖解析/鉴权/降级/缓存/API，运行 `pytest`
- 配置：环境变量 + `.env`（LLM/SMTP/PORT 等），详见 `.env.example`
- 需求/实现变更时同步更新 `docs/requirements.md` 与 `docs/architecture.md`
- **数据库安全**：严禁对生产库 `data/bookmarks.db` 执行 `drop_all`/`delete`/`migrate --reset` 等破坏性操作；所有验证/调试脚本必须使用临时库（`tests/conftest.py` 的 `DB_PATH=/tmp/.../test.db` 隔离），`app.db.engine` 默认指向生产库，未显式指定临时路径时直接操作即删真实用户数据；`data/` 已在 `.gitignore` 且仅目录挂载（bind mount）
- 备份不在本仓库内：唯一备份为 `data-backup/ai-bookmark-nav/data/bookmarks-*.sql.gz`（宿主 crontab 每 6h 运行 `data-backup/ai-bookmark-nav/backup-db.sh`，内容与上一份一致时跳过，保留最近 30 份）
- 修改验证无误后，按需 `docker compose build --no-cache app && docker compose up -d app`
