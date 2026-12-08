"""
SapticAI Bounded Thread-Safe LRU + TTL Cache (Phase 2 — 512 MB RAM Protection)
Zero external dependencies (OrderedDict + RLock). Drop-in dict-compatible replacement
for global module caches so process RSS cannot grow unboundedly under user traffic.
"""
import time
import threading
from collections import OrderedDict
from typing import Any, Dict, Iterator, Optional, Tuple


_CACHE_REGISTRY: Dict[str, "BoundedTTLCache"] = {}
_REGISTRY_LOCK = threading.Lock()


class BoundedTTLCache:
    """Thread-safe bounded LRU cache with optional per-entry TTL and observability metrics."""

    def __init__(self, name: str, maxsize: int = 256, ttl: Optional[float] = None, adaptive: bool = True):
        if maxsize <= 0:
            raise ValueError("maxsize must be positive")
        self.name = str(name)
        eff_maxsize = int(maxsize)
        eff_ttl = float(ttl) if ttl is not None and ttl > 0 else None
        if adaptive and eff_maxsize > 64:
            try:
                from core.resource_profile import get_resource_profile
                prof = get_resource_profile()
                if prof.is_free_tier or prof.cache_scale < 1.0:
                    eff_maxsize = min(eff_maxsize, 100)
                elif prof.cache_scale > 1.0:
                    eff_maxsize = min(4096, max(eff_maxsize, int(round(eff_maxsize * prof.cache_scale))))
            except Exception:
                eff_maxsize = min(eff_maxsize, 100)
        self.maxsize = eff_maxsize
        self.ttl = eff_ttl
        self._data: OrderedDict[Any, Tuple[Optional[float], Any]] = OrderedDict()
        self._lock = threading.RLock()
        self.hits = 0
        self.misses = 0
        self.evictions = 0

        with _REGISTRY_LOCK:
            _CACHE_REGISTRY[self.name] = self

    def _is_expired(self, exp_ts: Optional[float], now_ts: float) -> bool:
        return exp_ts is not None and now_ts >= exp_ts

    def _purge_expired_locked(self, now_ts: float) -> None:
        if self.ttl is None:
            return
        expired_keys = [k for k, (exp, _) in self._data.items() if self._is_expired(exp, now_ts)]
        for k in expired_keys:
            self._data.pop(k, None)
            self.evictions += 1

    def get(self, key: Any, default: Any = None) -> Any:
        now_ts = time.time()
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                self.misses += 1
                return default
            exp_ts, val = entry
            if self._is_expired(exp_ts, now_ts):
                self._data.pop(key, None)
                self.evictions += 1
                self.misses += 1
                return default
            self._data.move_to_end(key)
            self.hits += 1
            return val

    def __getitem__(self, key: Any) -> Any:
        sentinel = object()
        val = self.get(key, sentinel)
        if val is sentinel:
            raise KeyError(key)
        return val

    def __setitem__(self, key: Any, value: Any) -> None:
        now_ts = time.time()
        exp_ts = (now_ts + self.ttl) if self.ttl is not None else None
        with self._lock:
            if key in self._data:
                self._data.move_to_end(key)
                self._data[key] = (exp_ts, value)
                return
            self._purge_expired_locked(now_ts)
            while len(self._data) >= self.maxsize:
                self._data.popitem(last=False)
                self.evictions += 1
            self._data[key] = (exp_ts, value)

    def __delitem__(self, key: Any) -> None:
        with self._lock:
            if key not in self._data:
                raise KeyError(key)
            del self._data[key]

    def __contains__(self, key: object) -> bool:
        now_ts = time.time()
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return False
            exp_ts, _ = entry
            if self._is_expired(exp_ts, now_ts):
                self._data.pop(key, None)
                self.evictions += 1
                return False
            return True

    def __len__(self) -> int:
        with self._lock:
            self._purge_expired_locked(time.time())
            return len(self._data)

    def __iter__(self) -> Iterator[Any]:
        with self._lock:
            self._purge_expired_locked(time.time())
            return iter(list(self._data.keys()))

    def __bool__(self) -> bool:
        return len(self) > 0

    def pop(self, key: Any, *args: Any) -> Any:
        with self._lock:
            entry = self._data.pop(key, None)
            if entry is None:
                if args:
                    return args[0]
                raise KeyError(key)
            exp_ts, val = entry
            if self._is_expired(exp_ts, time.time()):
                self.evictions += 1
                if args:
                    return args[0]
                raise KeyError(key)
            return val

    def setdefault(self, key: Any, default: Any = None) -> Any:
        with self._lock:
            sentinel = object()
            existing = self.get(key, sentinel)
            if existing is not sentinel:
                return existing
            self[key] = default
            return default

    def clear(self) -> None:
        with self._lock:
            self._data.clear()

    def keys(self):
        with self._lock:
            self._purge_expired_locked(time.time())
            return list(self._data.keys())

    def values(self):
        with self._lock:
            self._purge_expired_locked(time.time())
            return [v for _, v in self._data.values()]

    def items(self):
        with self._lock:
            self._purge_expired_locked(time.time())
            return [(k, v) for k, (_, v) in self._data.items()]

    def update(self, other: Optional[Dict[Any, Any]] = None, **kwargs: Any) -> None:
        if other:
            for k, v in dict(other).items():
                self[k] = v
        for k, v in kwargs.items():
            self[k] = v

    def invalidate(self, key: Any) -> bool:
        with self._lock:
            return self._data.pop(key, None) is not None

    def invalidate_user(self, chat_id: int) -> int:
        """Remove all entries matching chat_id or tuple/str prefix containing chat_id."""
        removed = 0
        cid_str = str(chat_id)
        with self._lock:
            for k in list(self._data.keys()):
                matched = (k == chat_id or k == cid_str) or (
                    isinstance(k, tuple) and (chat_id in k or cid_str in k)
                ) or (isinstance(k, str) and (k.startswith(f"{cid_str}:") or f"_{cid_str}" in k))
                if matched:
                    self._data.pop(k, None)
                    removed += 1
        return removed

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            self._purge_expired_locked(time.time())
            total_reqs = self.hits + self.misses
            return {
                "name": self.name,
                "size": len(self._data),
                "maxsize": self.maxsize,
                "ttl_s": self.ttl,
                "hits": self.hits,
                "misses": self.misses,
                "hit_rate_pct": round((self.hits / total_reqs) * 100.0, 1) if total_reqs else 0.0,
                "evictions": self.evictions,
            }


def get_all_cache_metrics() -> Dict[str, Any]:
    """Return aggregated metrics across all registered BoundedTTLCache instances."""
    with _REGISTRY_LOCK:
        caches = list(_CACHE_REGISTRY.values())
    per_cache = [c.stats() for c in caches]
    return {
        "total_caches": len(per_cache),
        "total_entries": sum(c["size"] for c in per_cache),
        "total_evictions": sum(c["evictions"] for c in per_cache),
        "caches": per_cache,
    }


class BoundedSetCache:
    """Thread-safe, resource-profile-bounded set backed by BoundedTTLCache."""

    def __init__(self, name: str, maxsize: int = 2048, ttl: Optional[float] = 3600.0):
        self._inner = BoundedTTLCache(name=name, maxsize=maxsize, ttl=ttl)

    def add(self, item: Any) -> None:
        self._inner[item] = True

    def discard(self, item: Any) -> None:
        self._inner.pop(item, None)

    def remove(self, item: Any) -> None:
        if item not in self._inner:
            raise KeyError(item)
        self._inner.pop(item, None)

    def clear(self) -> None:
        self._inner.clear()

    def __contains__(self, item: Any) -> bool:
        return item in self._inner

    def __iter__(self):
        return iter(self._inner.keys())

    def __len__(self) -> int:
        return len(self._inner)

    def __bool__(self) -> bool:
        return len(self._inner) > 0

    def __eq__(self, other: object) -> bool:
        if isinstance(other, (set, frozenset)):
            return set(self._inner.keys()) == set(other)
        if isinstance(other, BoundedSetCache):
            return set(self._inner.keys()) == set(other._inner.keys())
        return NotImplemented

