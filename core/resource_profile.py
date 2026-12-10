"""
SapticAI Resource-Adaptive Configuration Profiles & Runtime Memory Telemetry (Phase 4)
-----------------------------------------------------------------------------------
Supports seamless vertical/horizontal scaling via RESOURCE_PROFILE without code rewrites:
  - free_512mb   (Default): Render Free 512 MB RAM, 1 worker, DB pool 5+5, cloud embeddings only
  - starter_2gb  : Paid 2 GB instance, 2 workers, DB pool 10+10
  - standard_4gb : Paid 4 GB instance, 4 workers, DB pool 20+15, local reranker optional
  - worker_pro   : Dedicated high-memory worker tier, 6 workers, DB pool 25+25

Explicit environment variables (DB_POOL_SIZE, DB_MAX_OVERFLOW, DB_POOL_TIMEOUT,
DB_POOL_RECYCLE, MEMORY_BUDGET_MB, MAX_WORKERS, DISABLE_LOCAL_EMBEDDINGS, CACHE_SCALE)
always take precedence over profile defaults.
"""

from __future__ import annotations

import gc
import logging
import os
import sys
from dataclasses import asdict, dataclass
from typing import Any, Dict, Optional

logger = logging.getLogger("saptic_resource_profile")

DEFAULT_RESOURCE_PROFILE = "free_512mb"


@dataclass(frozen=True)
class ResourceProfile:
    name: str
    memory_budget_mb: int
    db_pool_size: int
    db_max_overflow: int
    db_pool_timeout: int
    db_pool_recycle: int
    disable_local_embeddings: bool
    max_workers: int
    cache_scale: float
    enable_local_reranker: bool
    is_free_tier: bool
    tool_max_items: int = 5
    tool_max_chars: int = 2200
    memory_recall_limit: int = 4
    chat_history_turns: int = 6


RESOURCE_PROFILES: Dict[str, ResourceProfile] = {
    "free_512mb": ResourceProfile(
        name="free_512mb",
        memory_budget_mb=340,
        db_pool_size=3,
        db_max_overflow=2,
        db_pool_timeout=15,
        db_pool_recycle=180,
        disable_local_embeddings=True,
        max_workers=1,
        cache_scale=0.39,
        enable_local_reranker=False,
        is_free_tier=True,
        tool_max_items=5,
        tool_max_chars=2200,
        memory_recall_limit=4,
        chat_history_turns=6,
    ),
    "starter_2gb": ResourceProfile(
        name="starter_2gb",
        memory_budget_mb=1800,
        db_pool_size=10,
        db_max_overflow=10,
        db_pool_timeout=20,
        db_pool_recycle=300,
        disable_local_embeddings=False,
        max_workers=2,
        cache_scale=2.0,
        enable_local_reranker=False,
        is_free_tier=False,
        tool_max_items=10,
        tool_max_chars=4500,
        memory_recall_limit=8,
        chat_history_turns=12,
    ),
    "standard_4gb": ResourceProfile(
        name="standard_4gb",
        memory_budget_mb=3600,
        db_pool_size=20,
        db_max_overflow=15,
        db_pool_timeout=25,
        db_pool_recycle=300,
        disable_local_embeddings=False,
        max_workers=4,
        cache_scale=4.0,
        enable_local_reranker=True,
        is_free_tier=False,
        tool_max_items=15,
        tool_max_chars=8000,
        memory_recall_limit=12,
        chat_history_turns=20,
    ),
    "worker_pro": ResourceProfile(
        name="worker_pro",
        memory_budget_mb=7200,
        db_pool_size=25,
        db_max_overflow=25,
        db_pool_timeout=30,
        db_pool_recycle=300,
        disable_local_embeddings=False,
        max_workers=6,
        cache_scale=6.0,
        enable_local_reranker=True,
        is_free_tier=False,
        tool_max_items=20,
        tool_max_chars=12000,
        memory_recall_limit=16,
        chat_history_turns=24,
    ),
}


def _int_override(env_name: str, default: int, min_val: int, max_val: int) -> int:
    raw = os.getenv(env_name)
    if raw is None or not raw.strip():
        return default
    try:
        val = int(raw.strip())
        return max(min_val, min(max_val, val))
    except Exception:
        return default


def _float_override(env_name: str, default: float, min_val: float, max_val: float) -> float:
    raw = os.getenv(env_name)
    if raw is None or not raw.strip():
        return default
    try:
        val = float(raw.strip())
        return max(min_val, min(max_val, val))
    except Exception:
        return default


def _bool_override(env_name: str, default: bool) -> bool:
    raw = os.getenv(env_name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def detect_container_memory_mb() -> Optional[int]:
    """
    Detect container RAM limit (MB) via RENDER_MEMORY_MB or Linux cgroup v2/v1 files.
    Returns None when running unrestricted or unreadable.
    """
    raw_render = os.getenv("RENDER_MEMORY_MB", "").strip()
    if raw_render:
        try:
            mb = int(float(raw_render))
            if 128 <= mb <= 262144:
                return mb
        except Exception:
            pass

    for cg_path in ("/sys/fs/cgroup/memory.max", "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
        try:
            if not os.path.exists(cg_path):
                continue
            with open(cg_path, "r", encoding="utf-8") as fh:
                raw_val = fh.read().strip()
            if not raw_val or raw_val.lower() == "max":
                continue
            bytes_val = int(raw_val)
            # Filter sentinel unlimited cgroup values (>= 512 GB)
            if 64 * 1024 * 1024 <= bytes_val < 512 * 1024 * 1024 * 1024:
                return int(bytes_val // (1024 * 1024))
        except Exception:
            pass
    return None


def _auto_select_profile_name() -> str:
    """Choose the matching ResourceProfile tier from detected container RAM."""
    mem_mb = detect_container_memory_mb()
    if mem_mb is None:
        return DEFAULT_RESOURCE_PROFILE
    if mem_mb <= 768:
        return "free_512mb"
    if mem_mb <= 2800:
        return "starter_2gb"
    if mem_mb <= 5600:
        return "standard_4gb"
    return "worker_pro"


def get_resource_profile(profile_name: Optional[str] = None) -> ResourceProfile:
    """
    Resolve active ResourceProfile with hardware auto-detection & explicit env var overrides.
    Unknown profile names safely fall back to `free_512mb`.
    """
    explicit_env = os.getenv("RESOURCE_PROFILE")
    if profile_name is not None:
        raw_name = profile_name.strip().lower()
    elif explicit_env is not None and explicit_env.strip():
        raw_name = explicit_env.strip().lower()
    else:
        raw_name = _auto_select_profile_name()

    if raw_name not in RESOURCE_PROFILES:
        if raw_name:
            logger.warning("Unknown RESOURCE_PROFILE '%s'; falling back safely to '%s'.", raw_name, DEFAULT_RESOURCE_PROFILE)
        base = RESOURCE_PROFILES[DEFAULT_RESOURCE_PROFILE]
    else:
        base = RESOURCE_PROFILES[raw_name]

    return ResourceProfile(
        name=base.name,
        memory_budget_mb=_int_override("MEMORY_BUDGET_MB", base.memory_budget_mb, 128, 65536),
        db_pool_size=_int_override("DB_POOL_SIZE", base.db_pool_size, 1, 50),
        db_max_overflow=_int_override("DB_MAX_OVERFLOW", base.db_max_overflow, 0, 50),
        db_pool_timeout=_int_override("DB_POOL_TIMEOUT", base.db_pool_timeout, 3, 120),
        db_pool_recycle=_int_override("DB_POOL_RECYCLE", base.db_pool_recycle, 30, 3600),
        disable_local_embeddings=_bool_override("DISABLE_LOCAL_EMBEDDINGS", base.disable_local_embeddings),
        max_workers=_int_override("MAX_WORKERS", base.max_workers, 1, 32),
        cache_scale=_float_override("CACHE_SCALE", base.cache_scale, 0.25, 16.0),
        enable_local_reranker=_bool_override("ENABLE_LOCAL_RERANKER", base.enable_local_reranker),
        is_free_tier=base.is_free_tier,
        tool_max_items=_int_override("TOOL_MAX_ITEMS", base.tool_max_items, 2, 50),
        tool_max_chars=_int_override("TOOL_MAX_CHARS", base.tool_max_chars, 600, 32000),
        memory_recall_limit=_int_override("MEMORY_RECALL_LIMIT", base.memory_recall_limit, 2, 32),
        chat_history_turns=_int_override("CHAT_HISTORY_TURNS", base.chat_history_turns, 4, 40),
    )


def release_memory() -> int:
    """
    Reclaim unreferenced Python objects and return freed glibc heap arenas to the OS
    via malloc_trim(0) on Linux containers so RSS stays under 350 MB.
    """
    collected = 0
    try:
        collected = gc.collect()
    except Exception:
        pass
    if sys.platform.startswith("linux"):
        try:
            import ctypes
            libc = ctypes.CDLL("libc.so.6")
            libc.malloc_trim(0)
        except Exception:
            pass
    return collected


def get_recommended_uvicorn_workers(profile: Optional[ResourceProfile] = None) -> int:
    """Return hardware-adaptive worker count (1 on 512 MB, 2 on 2 GB, 4 on 4 GB+)."""
    prof = profile or get_resource_profile()
    return max(1, int(prof.max_workers))


def get_process_memory_mb() -> Optional[float]:
    """
    Measure current process resident RAM (MB) using zero third-party dependencies.
    Supports Linux (/proc/self/statm + resource) and Windows (GetProcessMemoryInfo).
    """
    # 1. Linux /proc/self/statm (actual live RSS pages)
    try:
        if os.path.exists("/proc/self/statm"):
            with open("/proc/self/statm", "r", encoding="utf-8") as fh:
                parts = fh.read().strip().split()
                if len(parts) >= 2:
                    rss_pages = int(parts[1])
                    page_size = os.sysconf("SC_PAGE_SIZE")
                    return round((rss_pages * page_size) / (1024.0 * 1024.0), 2)
    except Exception:
        pass

    # 2. Windows WorkingSetSize via stdlib ctypes
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes

            class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            k32 = ctypes.windll.kernel32
            k32.GetCurrentProcess.restype = wintypes.HANDLE
            fn = k32.K32GetProcessMemoryInfo
            fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(_PROCESS_MEMORY_COUNTERS), wintypes.DWORD]
            fn.restype = wintypes.BOOL
            counters = _PROCESS_MEMORY_COUNTERS()
            counters.cb = ctypes.sizeof(counters)
            if fn(k32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
                return round(counters.WorkingSetSize / (1024.0 * 1024.0), 2)
        except Exception:
            pass

    # 3. POSIX resource fallback (Linux reports KB, macOS reports bytes)
    try:
        import resource
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        if sys.platform == "darwin":
            return round(rss / (1024.0 * 1024.0), 2)
        return round(rss / 1024.0, 2)
    except Exception:
        return None


def is_local_ml_allowed() -> bool:
    """
    Local FastEmbed / ONNX models are NEVER permitted on the 512 MB free profile or by default.
    Requires BOTH:
      1. Active profile/budget with at least 1800 MB (~2 GB tier) and non-free tier
      2. Explicit opt-in via DISABLE_LOCAL_EMBEDDINGS=0/false/no or ENABLE_LOCAL_EMBEDDINGS=1
    """
    try:
        prof = get_resource_profile()
    except Exception:
        return False
    if prof.is_free_tier or prof.memory_budget_mb < 1800:
        return False
    if prof.disable_local_embeddings:
        if os.getenv("ENABLE_LOCAL_EMBEDDINGS", "").strip().lower() not in {"1", "true", "yes"}:
            return False
    raw_dis = os.getenv("DISABLE_LOCAL_EMBEDDINGS", "1").strip().lower()
    raw_en = os.getenv("ENABLE_LOCAL_EMBEDDINGS", "").strip().lower()
    explicitly_opted_in = (raw_dis in {"0", "false", "no"}) or (raw_en in {"1", "true", "yes"})
    return bool(explicitly_opted_in)


def get_resource_snapshot() -> Dict[str, Any]:
    """Return full active resource configuration and live RSS pressure snapshot."""
    prof = get_resource_profile()
    rss_mb = get_process_memory_mb()
    pressure = "unknown"
    utilization_pct: Optional[float] = None
    if rss_mb is not None and prof.memory_budget_mb > 0:
        utilization_pct = round((rss_mb / float(prof.memory_budget_mb)) * 100.0, 1)
        if utilization_pct >= 90.0:
            pressure = "high"
        elif utilization_pct >= 75.0:
            pressure = "elevated"
        else:
            pressure = "ok"

    snap = asdict(prof)
    snap["rss_mb"] = rss_mb
    snap["memory_utilization_pct"] = utilization_pct
    snap["memory_pressure"] = pressure
    snap["recommended_workers"] = get_recommended_uvicorn_workers(prof)
    snap["detected_container_mb"] = detect_container_memory_mb()
    return snap
