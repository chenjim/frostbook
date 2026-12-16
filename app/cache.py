"""进程内 TTL 缓存（按用户），写操作失效；单进程部署足够，无需 Redis。"""
import threading
import time
from typing import Any, Optional


class TTLCache:
    def __init__(self, default_ttl: int = 60) -> None:
        self._default_ttl = default_ttl
        self._data: dict[str, tuple[Any, float]] = {}
        self._lock = threading.Lock()

    def get(self, key: str) -> Any:
        with self._lock:
            item = self._data.get(key)
            if item is None:
                return None
            value, expire = item
            if time.time() > expire:
                self._data.pop(key, None)
                return None
            return value

    def set(self, key: str, value: Any, ttl: Optional[int] = None) -> None:
        expire = time.time() + (self._default_ttl if ttl is None else ttl)
        with self._lock:
            self._data[key] = (value, expire)

    def invalidate(self, key: str) -> None:
        with self._lock:
            self._data.pop(key, None)


cache = TTLCache()