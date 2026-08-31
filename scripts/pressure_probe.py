#!/usr/bin/env python3
"""Run a bounded concurrent HTTP probe against a staging endpoint."""

from __future__ import annotations

import argparse
import math
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import httpx


def _header(value: str) -> tuple[str, str]:
    name, separator, content = value.partition("=")
    if not separator or not name.strip():
        raise argparse.ArgumentTypeError("header must use NAME=VALUE")
    return name.strip(), content


def _request(base_url: str, path: str, timeout: float, headers: dict[str, str]) -> tuple[int, float]:
    started = time.perf_counter()
    try:
        with httpx.Client(base_url=base_url, timeout=timeout) as client:
            response = client.get(path, headers=headers)
            return response.status_code, time.perf_counter() - started
    except Exception:
        return 0, time.perf_counter() - started


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--path", default="/health/live")
    parser.add_argument("--requests", type=int, default=100)
    parser.add_argument("--concurrency", type=int, default=10)
    parser.add_argument("--timeout", type=float, default=5.0)
    parser.add_argument("--expected-status", type=int, default=200)
    parser.add_argument("--max-p95-ms", type=float, default=1000.0)
    parser.add_argument("--header", action="append", type=_header, default=[])
    args = parser.parse_args()
    if args.requests < 1 or args.concurrency < 1:
        parser.error("--requests and --concurrency must be positive")
    if args.concurrency > args.requests:
        args.concurrency = args.requests

    headers = dict(args.header)
    latencies: list[float] = []
    statuses: list[int] = []
    with ThreadPoolExecutor(max_workers=args.concurrency) as executor:
        futures = [
            executor.submit(_request, args.base_url.rstrip("/"), args.path, args.timeout, headers)
            for _ in range(args.requests)
        ]
        for future in as_completed(futures):
            status, latency = future.result()
            statuses.append(status)
            latencies.append(latency)

    latencies.sort()
    p95_index = max(0, math.ceil(len(latencies) * 0.95) - 1)
    p95_ms = latencies[p95_index] * 1000
    failures = sum(status != args.expected_status for status in statuses)
    if failures or p95_ms > args.max_p95_ms:
        raise SystemExit(
            f"PRESSURE_PROBE_FAILED requests={len(statuses)} failures={failures} "
            f"p95_ms={p95_ms:.2f} limit_ms={args.max_p95_ms:.2f}"
        )
    print(
        f"PRESSURE_PROBE_OK requests={len(statuses)} concurrency={args.concurrency} "
        f"p95_ms={p95_ms:.2f}"
    )


if __name__ == "__main__":
    main()
