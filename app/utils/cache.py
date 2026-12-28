"""
Simple in-memory TTL cache for hot public endpoints.
Keeps Render/MongoDB Atlas fast without requiring an external Redis instance.
"""

import time
from typing import Any, Optional

_STORE: dict[str, tuple[float, Any]] = {}
_MAX_ENTRIES = 256


def cache_get(key: str) -> Optional[Any]:
    """Return cached value if present and not expired, else None."""
    entry = _STORE.get(key)
    if not entry:
        return None
    expires_at, value = entry
    if time.monotonic() > expires_at:
        _STORE.pop(key, None)
        return None
    return value


def cache_set(key: str, value: Any, ttl_seconds: float = 120.0) -> Any:
    """Store value with TTL; evict oldest entry if store exceeds _MAX_ENTRIES."""
    if len(_STORE) >= _MAX_ENTRIES and key not in _STORE:
        oldest_key = next(iter(_STORE), None)
        if oldest_key is not None:
            _STORE.pop(oldest_key, None)
    _STORE[key] = (time.monotonic() + ttl_seconds, value)
    return value


def cache_invalidate_prefix(prefix: str) -> None:
    """Remove all cached entries whose key starts with prefix."""
    keys = [k for k in _STORE if k.startswith(prefix)]
    for k in keys:
        _STORE.pop(k, None)
