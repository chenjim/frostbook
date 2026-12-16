"""进程内 TTL 缓存测试。"""
import time

from app.cache import TTLCache


def test_get_set():
    c = TTLCache()
    c.set("k", "v")
    assert c.get("k") == "v"


def test_miss():
    c = TTLCache()
    assert c.get("missing") is None


def test_expire():
    c = TTLCache(default_ttl=1)
    c.set("k", "v")
    time.sleep(1.1)
    assert c.get("k") is None


def test_custom_ttl():
    c = TTLCache()
    c.set("k", "v", ttl=1)
    time.sleep(1.1)
    assert c.get("k") is None


def test_invalidate():
    c = TTLCache()
    c.set("k", "v")
    c.invalidate("k")
    assert c.get("k") is None