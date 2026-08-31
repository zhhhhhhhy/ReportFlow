from __future__ import annotations

import math
import os


def apply_process_resource_limits(timeout_seconds: float, memory_limit_bytes: int) -> None:
    if timeout_seconds <= 0:
        raise ValueError("process timeout must be positive")
    if memory_limit_bytes <= 0:
        raise ValueError("process memory limit must be positive")
    if os.name != "posix":
        return
    try:
        import resource
    except ImportError:
        return
    soft_limit = max(1, math.ceil(timeout_seconds) + 1)
    resource.setrlimit(resource.RLIMIT_CPU, (soft_limit, soft_limit + 1))
    if not hasattr(resource, "RLIMIT_AS"):
        raise RuntimeError("address-space resource limit is unavailable")
    resource.setrlimit(resource.RLIMIT_AS, (memory_limit_bytes, memory_limit_bytes))
