"""死链检测：后端批量探测书签 URL 可达性，识别失效链接。

安全设计（复用 fetcher 的 SSRF 防护基元）：
- 前置 `_precheck` 不发起连接即判定：云 metadata / 广播 / 链路本地一律跳过；
  私网 / 回环在 FETCH_ALLOW_PRIVATE=false 时跳过；DNS 解析失败按「失效」记录。
- 仅 http/https，手动跟随重定向并**逐跳重新做前置校验**，绝不跳向内网。
- 响应只取状态码，不读取 / 不缓存任何页面内容；单请求超时 + 并发受限。

状态 token：ok / skip / dns / timeout / conn / ssl / error / blocked（403 反爬拦截，非死链）/ http<状态码>（如 http404）。
仅 `ok` 视为正常；`skip` 为主动跳过（内网等），不计入失效列表。
"""
import logging
import socket
import ssl
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Optional
from urllib.parse import urlparse

import httpx
from sqlmodel import Session as DbSession, select

from .config import get_config
from .db import Bookmark, Category, engine
from .fetcher import _is_forbidden, _is_private_ip

logger = logging.getLogger(__name__)

MAX_REDIRECTS = 10  # 登录跳转陷阱等长链需更多跳；仍设上限防无限循环
JOB_TTL = 3600  # 扫描结果在内存保留时长（秒）
# 完整浏览器 UA（伪装成桌面 Chrome，减少被目标站点拦截）
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


_SSL_CTX: ssl.SSLContext | None = None


def _ssl_context() -> ssl.SSLContext:
    """宽松 TLS 上下文：关闭证书校验（同 verify=False）并将安全级别降至 1，
    兼容使用旧式 DH 密钥（DH-1024，OpenSSL 3 默认 SECLEVEL=2 会拒绝握手）的站点，
    避免「dh key too small」误判为连接失败。仅取状态码、不读取内容，风险可控。
    进程内缓存复用，避免每本书签重建。"""
    global _SSL_CTX
    if _SSL_CTX is None:
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        try:
            ctx.set_ciphers("DEFAULT:@SECLEVEL=1")
        except ssl.SSLError:
            pass
        _SSL_CTX = ctx
    return _SSL_CTX

# 每用户扫描任务状态（进程内，done 后保留 TTL 供前端查询失效列表）
_jobs: dict[int, dict] = {}
_jobs_lock = threading.Lock()


def _precheck(url: str, relax_dns: bool = False) -> str:
    """SSRF 前置校验（不发起连接）：返回 skip（内网/禁访）/ dns（解析失败）/ ok。
    relax_dns=True（仅代理重试场景）：本地 DNS 解析失败时放行，交由代理远端解析——
    解决「本地 DNS 不可解析但代理可解析」的站点误判；仍不放松内网/禁访校验。"""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return "skip"
    host = parsed.hostname
    if _is_forbidden(host):
        return "skip"
    if _is_private_ip(host):
        # IP 字面量：私网 / 回环 / 链路本地直接跳过（不受 FETCH_ALLOW_PRIVATE 影响）
        return "skip"
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except socket.gaierror:
        return "ok" if relax_dns else "dns"
    for info in infos:
        ip = info[4][0]
        if _is_forbidden(ip):
            return "skip"
        if _is_private_ip(ip) and not get_config().fetch_allow_private:
            return "skip"
    return "ok"


def _classify_exc(exc: BaseException) -> str:
    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    if isinstance(exc, httpx.ConnectError):
        if isinstance(exc.__cause__, ssl.SSLError):
            return "ssl"
        return "conn"
    return "error"


def _referer_headers() -> dict:
    """Referer 请求头：站点来源标识（配置为裸域名时自动补全为 https://<host>/）。"""
    ref = get_config().check_referer
    if not ref:
        return {}
    if not ref.startswith(("http://", "https://")):
        ref = "https://" + ref
    if not ref.endswith("/"):
        ref += "/"
    return {"Referer": ref}


def _status_token(status: int) -> str:
    if status == 403:
        return "blocked"  # 反爬/WAF 拒绝，站点存活但非死链，单独归类
    return "ok" if 200 <= status < 400 else f"http{status}"


def _do_request(client: httpx.Client, method: str, url: str) -> tuple[int, Optional[str]]:
    """发起单次请求，返回 (状态码, Location)；GET 用流式读取仅取状态码，不下载正文。"""
    if method == "GET":
        with client.stream("GET", url) as resp:
            return resp.status_code, resp.headers.get("location")
    resp = client.request("HEAD", url)
    return resp.status_code, resp.headers.get("location")


def _headers() -> dict:
    # 浏览器化请求头：部分站点（反爬/WAF）对缺失 Accept 的非浏览器请求直接 403
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    headers.update(_referer_headers())
    return headers


def _check_once(url: str, proxy: str = "", relax_dns: bool = False) -> str:
    """单次探测（重定向逐跳校验）。HEAD 优先；HEAD 返回非成功状态（404/500/403/405 等）
    时降级 GET 复核——规避站点不支持 HEAD 导致的状态码不一致误报。proxy 非空则走代理。
    长重定向链（登录跳转陷阱）可能消耗多次迭代，故上限取 MAX_REDIRECTS 次请求。"""
    pre = _precheck(url, relax_dns)
    if pre != "ok":
        return pre  # skip / dns
    try:
        cfg = get_config()
        client = httpx.Client(
            timeout=cfg.check_timeout,
            follow_redirects=False,
            headers=_headers(),
            verify=_ssl_context(),
            proxy=proxy or None,
        )
    except Exception:
        return "error"
    try:
        method = "HEAD"
        for _ in range(MAX_REDIRECTS):
            pre = _precheck(url, relax_dns)
            if pre != "ok":
                return pre
            try:
                status, location = _do_request(client, method, url)
            except Exception as exc:
                return _classify_exc(exc)
            if status in (301, 302, 303, 307, 308):
                # 重定向：手动跟随并逐跳校验
                if not location:
                    return "error"
                url = str(httpx.URL(url).join(location))
                continue
            if method == "HEAD" and status >= 400:
                # 站点可能不支持 HEAD（返回 404/500/403/405 等），降级 GET 复核
                method = "GET"
                continue
            return _status_token(status)
        return "error"  # 重定向次数超限
    finally:
        client.close()


# 直连失败可能源于网络封锁（如海外站点被墙）或本地 DNS 不可解析，此类错误才值得走代理重试
_PROXY_RETRY_STATES = ("timeout", "conn", "ssl", "dns")


def check_url(url: str) -> str:
    """探测单个 URL，返回状态 token。

    直连优先；超时 / 连接 / TLS 错误 / DNS 失败时，若配置了代理（CHECK_PROXY，默认沿用
    FAVICON_PROXY）则走代理重试一次——解决 GitHub 等海外站点被墙、以及本地 DNS 无法解析
    但代理可解析的站点误判失效（dns 重试时放行本地解析，交由代理远端解析，内网校验不放松）。
    """
    st = _check_once(url, "")
    if st in _PROXY_RETRY_STATES:
        proxy = get_config().check_proxy
        if proxy:
            st2 = _check_once(url, proxy, relax_dns=(st == "dns"))
            # 代理可达即不判失效（ok / 被拦截 / 真实 HTTP 状态码以代理结果为准）
            if st2 in ("ok", "blocked") or st2.startswith("http"):
                return st2
    return st


def _purge_stale() -> None:
    now = time.time()
    stale = [
        uid for uid, j in _jobs.items()
        if j["status"] != "running" and now - (j.get("finished_at") or now) > JOB_TTL
    ]
    for uid in stale:
        _jobs.pop(uid, None)


def start_check(user_id: int) -> bool:
    """启动扫描（同一用户已在扫描则返回 False），后台线程执行。"""
    with _jobs_lock:
        _purge_stale()
        job = _jobs.get(user_id)
        if job and job["status"] == "running":
            return False
        _jobs[user_id] = {
            "status": "running", "total": 0, "processed": 0,
            "results": [], "blocked": 0, "skipped": 0,
            "started_at": time.time(), "finished_at": None,
        }
    threading.Thread(target=_run_job, args=(user_id,), daemon=True).start()
    return True


def _finish(user_id: int, results: list[dict] | None = None, blocked: int = 0,
            skipped: int = 0, processed: int = 0) -> None:
    with _jobs_lock:
        job = _jobs.get(user_id)
        if job is None:
            return
        job["status"] = "done"
        job["processed"] = processed or job["total"]
        job["results"] = results or []
        job["blocked"] = blocked
        job["skipped"] = skipped
        job["finished_at"] = time.time()


def _fail(user_id: int) -> None:
    with _jobs_lock:
        job = _jobs.get(user_id)
        if job is None:
            return
        job["status"] = "failed"
        job["finished_at"] = time.time()


def _run_job(user_id: int) -> None:
    """后台线程：并发扫描该用户全部未删除书签，收集失效列表。"""
    try:
        with DbSession(engine) as db:
            rows = db.exec(
                select(Bookmark).where(Bookmark.user_id == user_id, Bookmark.deleted_at.is_(None))
            ).all()
            cat_ids = {r.category_id for r in rows if r.category_id}
            cats = (db.exec(select(Category).where(
                Category.id.in_(cat_ids), Category.user_id == user_id)).all() if cat_ids else [])
            name_by_id = {c.id: c.name for c in cats}
            items = [(b.id, b.title, b.url, name_by_id.get(b.category_id) or "") for b in rows]
        total = len(items)
        with _jobs_lock:
            job = _jobs.get(user_id)
            if job is None:
                return
            job["total"] = total
        if not items:
            _finish(user_id)
            return

        results: list[dict] = []
        skipped = 0
        blocked = 0
        processed = 0
        concurrency = min(max(1, get_config().check_concurrency), 32)
        with ThreadPoolExecutor(max_workers=concurrency) as pool:
            futures = {pool.submit(check_url, url): (bid, title, url, cat) for bid, title, url, cat in items}
            for fut in as_completed(futures):
                bid, title, url, cat = futures[fut]
                processed += 1
                try:
                    st = fut.result()
                except Exception:
                    st = "error"
                if st == "ok":
                    pass
                elif st == "skip":
                    skipped += 1
                else:
                    # 失效与被拦截按检测完成顺序统一记录（不二次排序，保证行与操作一一对应）
                    if st == "blocked":
                        blocked += 1
                    results.append({"id": bid, "title": title, "url": url, "category": cat, "status": st})
                # 每个结果即时写回进度与结果列表，便于前端实时追加
                with _jobs_lock:
                    job = _jobs.get(user_id)
                    if job is None:
                        return
                    job["processed"] = processed
                    job["results"] = list(results)
                    job["blocked"] = blocked
                    job["skipped"] = skipped
        _finish(user_id, results=results, blocked=blocked, skipped=skipped, processed=processed)
    except Exception:
        _fail(user_id)
        logger.exception("死链检测任务 user=%s 失败", user_id)


def get_check(user_id: int) -> dict:
    """扫描任务状态快照（不含结果列表，仅计数）。"""
    with _jobs_lock:
        _purge_stale()
        job = _jobs.get(user_id)
        if job is None:
            return {"status": "idle", "total": 0, "processed": 0,
                    "broken_count": 0, "blocked": 0, "skipped": 0}
        results = job["results"]
        return {
            "status": job["status"],
            "total": job["total"],
            "processed": job["processed"],
            "broken_count": len(results) - job["blocked"],
            "blocked": job["blocked"],
            "skipped": job["skipped"],
        }


def get_broken(user_id: int) -> list[dict]:
    """异常书签列表（失效 + 被拦截，按检测完成顺序，含分类名），无任务返回空列表。"""
    with _jobs_lock:
        _purge_stale()
        job = _jobs.get(user_id)
        return list(job["results"]) if job else []