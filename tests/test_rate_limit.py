"""IP 限流与全局发送上限测试。"""
from unittest.mock import MagicMock, patch
from urllib.parse import unquote

import pytest

from app import auth


def _make_request(ip: str = "1.2.3.4") -> MagicMock:
    """构造模拟 Request，指定客户端 IP。"""
    req = MagicMock()
    req.headers = {}
    req.client = MagicMock()
    req.client.host = ip
    return req


def _send(client, email: str = "x@test.com"):
    """通过 HTTP 触发发送验证码（走 pages.py 路由）。"""
    return client.post("/login", data={"action": "send_code", "email": email}, follow_redirects=False)


# ── 同邮箱 30 秒间隔（原有逻辑，保留） ──
def test_same_email_interval(client, _mock_mailer):
    _send(client, "a@test.com")
    resp = _send(client, "a@test.com")
    assert resp.status_code == 303
    assert "频繁" in unquote(resp.headers["location"])


# ── IP 间隔：同 IP 连续发送不同邮箱，第二次被拒 ──
def test_ip_interval_blocks_rapid_send(client, _mock_mailer):
    _send(client, "a@test.com")
    resp = _send(client, "b@test.com")
    assert resp.status_code == 303
    assert "频繁" in unquote(resp.headers["location"])


# ── 同 IP 每分钟上限 ──
@patch("app.auth.time")
def test_ip_per_minute_limit(mock_time, _mock_mailer):
    """同 IP 每分钟最多 N 次（测试用 N=3）。"""
    t = 1000.0
    mock_time.time.return_value = t
    auth._ip_send.clear()
    auth._send_guard.clear()
    auth._global_send.clear()
    auth._rate_limits_loaded = True
    auth._IP_SEND_INTERVAL = 0
    auth._IP_SEND_PER_MINUTE = 3
    auth._IP_SEND_PER_HOUR = 9999

    req = _make_request("10.0.0.1")
    for i in range(3):
        auth.request_code(f"u{i}@test.com", req)
        auth._send_guard.clear()  # 清邮箱间隔，只测 IP 限制

    # 第 4 次同 IP 触发每分钟上限
    auth._send_guard.clear()
    with pytest.raises(ValueError, match="频繁"):
        auth.request_code("u3@test.com", req)


# ── 同 IP 每小时上限 ──
@patch("app.auth.time")
def test_ip_per_hour_limit(mock_time, _mock_mailer):
    """同 IP 每小时最多 N 次（测试用 N=2）。"""
    t = 1000.0
    mock_time.time.return_value = t
    auth._ip_send.clear()
    auth._send_guard.clear()
    auth._global_send.clear()
    auth._rate_limits_loaded = True
    auth._IP_SEND_INTERVAL = 0
    auth._IP_SEND_PER_MINUTE = 9999  # 不触发分钟限制
    auth._IP_SEND_PER_HOUR = 2

    req = _make_request("10.0.0.2")
    auth.request_code("a@test.com", req)
    auth._send_guard.clear()

    auth.request_code("b@test.com", req)
    auth._send_guard.clear()

    # 第 3 次触发每小时上限
    with pytest.raises(ValueError, match="频繁"):
        auth.request_code("c@test.com", req)


# ── 全局每小时上限 ──
@patch("app.auth.time")
def test_global_per_hour_limit(mock_time, _mock_mailer):
    """全局每小时最多 N 次（测试用 N=2）。"""
    t = 1000.0
    mock_time.time.return_value = t
    auth._ip_send.clear()
    auth._send_guard.clear()
    auth._global_send.clear()
    auth._rate_limits_loaded = True
    auth._IP_SEND_INTERVAL = 0
    auth._IP_SEND_PER_MINUTE = 9999
    auth._IP_SEND_PER_HOUR = 9999
    auth._GLOBAL_PER_HOUR = 2
    auth._GLOBAL_PER_DAY = 9999

    req1 = _make_request("10.0.0.1")
    req2 = _make_request("10.0.0.2")
    auth.request_code("a@test.com", req1)
    auth._send_guard.clear()
    auth.request_code("b@test.com", req2)
    auth._send_guard.clear()

    # 第 3 次（不同 IP）触发全局每小时上限
    req3 = _make_request("10.0.0.3")
    with pytest.raises(ValueError, match="系统发送量已达上限"):
        auth.request_code("c@test.com", req3)


# ── 全局每天上限 ──
@patch("app.auth.time")
def test_global_per_day_limit(mock_time, _mock_mailer):
    """全局每天最多 N 次（测试用 N=1）。"""
    t = 1000.0
    mock_time.time.return_value = t
    auth._ip_send.clear()
    auth._send_guard.clear()
    auth._global_send.clear()
    auth._rate_limits_loaded = True
    auth._IP_SEND_INTERVAL = 0
    auth._IP_SEND_PER_MINUTE = 9999
    auth._IP_SEND_PER_HOUR = 9999
    auth._GLOBAL_PER_HOUR = 9999
    auth._GLOBAL_PER_DAY = 1

    req1 = _make_request("10.0.0.1")
    auth.request_code("a@test.com", req1)
    auth._send_guard.clear()

    # 第 2 次（不同 IP）触发每天上限
    req2 = _make_request("10.0.0.2")
    with pytest.raises(ValueError, match="今日发送量已达上限"):
        auth.request_code("b@test.com", req2)


# ── 每分钟上限按 60 秒滑动窗口：窗口过后放行 ──
@patch("app.auth.time")
def test_ip_per_minute_window_expires(mock_time, _mock_mailer):
    """每分钟上限按 60 秒窗口统计（不能误用每小时窗口导致 5 次/小时封顶）。"""
    t = 1000.0
    mock_time.time.return_value = t
    auth._ip_send.clear()
    auth._send_guard.clear()
    auth._global_send.clear()
    auth._rate_limits_loaded = True
    auth._IP_SEND_INTERVAL = 0
    auth._IP_SEND_PER_MINUTE = 2
    auth._IP_SEND_PER_HOUR = 9999
    auth._GLOBAL_PER_HOUR = 9999
    auth._GLOBAL_PER_DAY = 9999

    req = _make_request("10.0.0.9")
    for i in range(2):
        auth.request_code(f"m{i}@test.com", req)
        auth._send_guard.clear()

    # 61 秒后窗口已滑过，第 3 次放行
    mock_time.time.return_value = t + 61
    auth._send_guard.clear()
    auth.request_code("m2@test.com", req)


# ── 不同 IP 不互相限制 ──
@patch("app.auth.time")
def test_different_ips_no_interference(mock_time, _mock_mailer):
    """不同 IP 之间不共享间隔限制。"""
    t = 1000.0
    mock_time.time.return_value = t
    auth._ip_send.clear()
    auth._send_guard.clear()
    auth._global_send.clear()
    auth._rate_limits_loaded = True
    auth._IP_SEND_INTERVAL = 0
    auth._IP_SEND_PER_MINUTE = 9999
    auth._IP_SEND_PER_HOUR = 9999
    auth._GLOBAL_PER_HOUR = 9999
    auth._GLOBAL_PER_DAY = 9999

    # 同一邮箱不同 IP 连续发送
    req1 = _make_request("10.0.0.1")
    req2 = _make_request("10.0.0.2")
    auth.request_code("a@test.com", req1)
    auth._send_guard.clear()
    auth.request_code("a@test.com", req2)
    # 不应报错
