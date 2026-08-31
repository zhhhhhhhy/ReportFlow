#!/usr/bin/env python3
"""Replay one ReportFlow Redis dead-letter message after operator review."""

from __future__ import annotations

import argparse
import asyncio
import os

from reportflow.jobs import JobKind


class ReplayError(RuntimeError):
    pass


async def replay_dead_letter(
    redis_url: str,
    *,
    source_stream: str,
    dead_letter_stream: str,
    message_id: str,
    socket_timeout: float = 5.0,
    socket_connect_timeout: float = 5.0,
) -> str:
    if not source_stream or source_stream == dead_letter_stream:
        raise ReplayError("source stream must differ from dead-letter stream")
    try:
        from redis.asyncio import Redis
    except ImportError as exc:  # pragma: no cover
        raise ReplayError("Redis replay requires redis dependency") from exc
    redis = Redis.from_url(
        redis_url,
        decode_responses=True,
        socket_timeout=socket_timeout,
        socket_connect_timeout=socket_connect_timeout,
    )
    try:
        entries = await redis.xrange(
            dead_letter_stream,
            min=message_id,
            max=message_id,
            count=1,
        )
        if not entries:
            raise ReplayError("dead-letter message not found")
        _, values = entries[0]
        job_id = values.get("job_id")
        kind_value = values.get("kind", JobKind.generate_report.value)
        if not isinstance(job_id, str) or not job_id:
            raise ReplayError("dead-letter message has no valid job_id")
        try:
            kind = JobKind(kind_value)
        except ValueError as exc:
            raise ReplayError("dead-letter message has invalid kind") from exc
        fields = {"job_id": job_id, "kind": kind.value}
        async with redis.pipeline(transaction=True) as pipe:
            pipe.xadd(source_stream, fields)
            pipe.xdel(dead_letter_stream, message_id)
            results = await pipe.execute()
        return str(results[0]) if results else ""
    except ReplayError:
        raise
    except Exception as exc:
        raise ReplayError("dead-letter replay failed") from exc
    finally:
        await redis.aclose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--message-id", required=True)
    parser.add_argument("--source-stream", default=os.getenv("REPORTFLOW_QUEUE_STREAM", "reportflow:generation"))
    parser.add_argument(
        "--dead-letter-stream",
        default=os.getenv(
            "REPORTFLOW_QUEUE_DEAD_LETTER_STREAM",
            "reportflow:generation:dead-letter",
        ),
    )
    args = parser.parse_args()
    redis_url = os.getenv("REPORTFLOW_REDIS_URL", "").strip()
    if not redis_url:
        raise SystemExit("REPORTFLOW_REDIS_URL must be injected")
    source_id = asyncio.run(
        replay_dead_letter(
            redis_url,
            source_stream=args.source_stream,
            dead_letter_stream=args.dead_letter_stream,
            message_id=args.message_id,
        )
    )
    print(f"DEAD_LETTER_REPLAYED source_message_id={source_id}")


if __name__ == "__main__":
    try:
        main()
    except ReplayError as exc:
        raise SystemExit(f"DEAD_LETTER_REPLAY_FAILED: {exc}")
