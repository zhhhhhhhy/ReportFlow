from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import parse_qs, urlparse

from .jobs import JobKind, JobMessage
from .metrics import QUEUE_DEAD_LETTERS

logger = logging.getLogger(__name__)


class QueueError(RuntimeError):
    pass


class RedisStreamQueue:
    """At-least-once Redis Streams queue with consumer-group and DLQ semantics."""

    def __init__(
        self,
        redis_url: str,
        stream: str,
        group: str,
        consumer: str,
        socket_timeout: float = 5.0,
        socket_connect_timeout: float = 5.0,
        dead_letter_stream: str = "reportflow:generation:dead-letter",
        dead_letter_maxlen: int = 10_000,
        max_delivery_attempts: int = 5,
    ):
        if not dead_letter_stream or dead_letter_stream == stream:
            raise QueueError("死信流必须存在且不能与任务流相同")
        if dead_letter_maxlen < 1 or max_delivery_attempts < 1:
            raise QueueError("死信配置无效")
        try:
            from redis.asyncio import Redis
        except ImportError as exc:  # pragma: no cover - dependency-gated
            raise QueueError("Redis 队列需要 redis 依赖") from exc
        connection_options: dict[str, Any] = {
            "decode_responses": True,
            "socket_timeout": socket_timeout,
            "socket_connect_timeout": socket_connect_timeout,
            "retry_on_timeout": True,
            "health_check_interval": 30,
        }
        parsed_redis_url = urlparse(redis_url)
        if parsed_redis_url.scheme == "rediss":
            tls_query_overrides = set(
                parse_qs(parsed_redis_url.query, keep_blank_values=True)
            ) & {"ssl_cert_reqs", "ssl_check_hostname"}
            if tls_query_overrides:
                raise QueueError("Redis TLS 验证参数不能通过 URL 覆盖")
            connection_options.update(
                ssl_cert_reqs="required",
                ssl_check_hostname=True,
            )
        self.redis = Redis.from_url(redis_url, **connection_options)
        self.stream = stream
        self.group = group
        self.consumer = consumer
        self.dead_letter_stream = dead_letter_stream
        self.dead_letter_maxlen = dead_letter_maxlen
        self.max_delivery_attempts = max_delivery_attempts

    async def close(self) -> None:
        await self.redis.aclose()

    async def depth(self) -> int:
        await self.ensure_group()
        try:
            groups = await self.redis.xinfo_groups(self.stream)
        except Exception as exc:
            raise QueueError("任务队列深度读取失败") from exc
        for group in groups:
            name = group.get("name") if isinstance(group, dict) else None
            if name != self.group:
                continue
            lag = group.get("lag")
            if isinstance(lag, int) and lag >= 0:
                return lag
            try:
                return int(await self.redis.xlen(self.stream))
            except Exception as exc:
                raise QueueError("任务队列深度读取失败") from exc
        raise QueueError("任务队列 consumer group 不存在")

    async def dead_letter_depth(self) -> int:
        try:
            return int(await self.redis.xlen(self.dead_letter_stream))
        except Exception as exc:
            raise QueueError("死信队列深度读取失败") from exc

    async def pending_count(self) -> int:
        try:
            result = await self.redis.xpending(self.stream, self.group)
        except Exception as exc:
            raise QueueError("任务队列 pending 数读取失败") from exc
        if isinstance(result, dict):
            return int(result.get("pending", 0))
        if isinstance(result, (list, tuple)) and result:
            return int(result[0])
        raise QueueError("任务队列 pending 响应无效")

    async def delivery_count(self, message_id: str) -> int:
        try:
            entries = await self.redis.xpending_range(
                self.stream,
                self.group,
                message_id,
                message_id,
                count=1,
            )
        except Exception as exc:
            raise QueueError("任务投递次数读取失败") from exc
        if not entries:
            return 0
        entry = entries[0]
        if isinstance(entry, dict):
            return int(entry.get("times_delivered", 0))
        if isinstance(entry, (list, tuple)) and len(entry) >= 4:
            return int(entry[3])
        raise QueueError("任务投递次数响应无效")

    async def ensure_group(self) -> None:
        try:
            await self.redis.xgroup_create(
                name=self.stream,
                groupname=self.group,
                id="0-0",
                mkstream=True,
            )
        except Exception as exc:  # redis-py exposes ResponseError dynamically
            if "BUSYGROUP" not in str(exc):
                raise QueueError("Redis consumer group 初始化失败") from exc

    async def enqueue(self, job_id: str, kind: JobKind = JobKind.generate_report) -> str:
        await self.ensure_group()
        try:
            message_id = await self.redis.xadd(
                self.stream,
                {
                    "job_id": job_id,
                    "kind": kind.value,
                },
            )
        except Exception as exc:
            raise QueueError("任务入队失败") from exc
        return str(message_id)

    async def dead_letter(
        self,
        message_id: str,
        values: dict[str, Any] | None,
        reason: str,
    ) -> str:
        fields: dict[str, str] = {
            "original_message_id": str(message_id),
            "reason": reason[:64],
        }
        for key in ("job_id", "kind"):
            value = (values or {}).get(key)
            if value is not None:
                fields[key] = str(value)[:256]
        try:
            # DLQ publish, source ACK and source deletion are one transaction.
            # On failure the source message remains pending and can be retried.
            async with self.redis.pipeline(transaction=True) as pipe:
                pipe.xadd(
                    self.dead_letter_stream,
                    fields,
                    maxlen=self.dead_letter_maxlen,
                    approximate=True,
                )
                pipe.xack(self.stream, self.group, message_id)
                pipe.xdel(self.stream, message_id)
                results = await pipe.execute()
        except Exception as exc:
            QUEUE_DEAD_LETTERS.labels(reason[:64], "failed").inc()
            raise QueueError("死信写入或原消息确认失败") from exc
        QUEUE_DEAD_LETTERS.labels(reason[:64], "published").inc()
        return str(results[0]) if results else ""

    async def _decode_entries(self, entries) -> list[JobMessage]:
        messages: list[JobMessage] = []
        for message_id, values in entries:
            try:
                job_id = values.get("job_id")
                if not isinstance(job_id, str) or not job_id:
                    raise ValueError("job_id missing")
                kind = JobKind(values.get("kind", JobKind.generate_report.value))
            except (AttributeError, TypeError, ValueError, KeyError):
                logger.error(
                    "malformed queue message; moving to dead letter",
                    extra={"message_id": str(message_id)},
                )
                try:
                    await self.dead_letter(
                        str(message_id),
                        values if isinstance(values, dict) else {},
                        "malformed",
                    )
                except QueueError:
                    logger.exception(
                        "malformed queue message dead-letter failed",
                        extra={"message_id": str(message_id)},
                    )
                continue
            messages.append(
                JobMessage(
                    message_id=str(message_id),
                    job_id=job_id,
                    kind=kind,
                )
            )
        return messages

    async def read(self, count: int = 10, block_ms: int = 5000) -> list[JobMessage]:
        await self.ensure_group()
        try:
            records = await self.redis.xreadgroup(
                groupname=self.group,
                consumername=self.consumer,
                streams={self.stream: ">"},
                count=count,
                block=block_ms,
            )
        except Exception as exc:
            raise QueueError("任务读取失败") from exc

        messages: list[JobMessage] = []
        for _, entries in records:
            messages.extend(await self._decode_entries(entries))
        return messages

    async def acknowledge(self, message_id: str) -> None:
        try:
            async with self.redis.pipeline(transaction=True) as pipe:
                pipe.xack(self.stream, self.group, message_id)
                pipe.xdel(self.stream, message_id)
                await pipe.execute()
        except Exception as exc:
            raise QueueError("任务确认失败") from exc

    async def reclaim_idle(self, min_idle_ms: int = 60_000, count: int = 10) -> list[JobMessage]:
        await self.ensure_group()
        try:
            result = await self.redis.xautoclaim(
                self.stream,
                self.group,
                self.consumer,
                min_idle_time=min_idle_ms,
                start_id="0-0",
                count=count,
            )
        except Exception as exc:
            raise QueueError("任务回收失败") from exc
        entries = result[1] if isinstance(result, (list, tuple)) and len(result) > 1 else []
        return await self._decode_entries(entries)


JobHandler = Callable[[JobMessage], Awaitable[bool | None]]


class RedisStreamWorker:
    def __init__(self, queue: RedisStreamQueue, handler: JobHandler):
        self.queue = queue
        self.handler = handler

    async def run_once(self, count: int = 10, block_ms: int = 5000) -> int:
        messages = await self.queue.reclaim_idle(count=count)
        messages.extend(await self.queue.read(count=count, block_ms=block_ms))
        for message in messages:
            try:
                handled = await self.handler(message)
            except Exception:  # noqa: BLE001
                logger.exception("generation job failed", extra={"job_id": message.job_id})
                try:
                    deliveries = await self.queue.delivery_count(message.message_id)
                except QueueError:
                    logger.exception(
                        "unable to inspect queue delivery count",
                        extra={"message_id": message.message_id},
                    )
                    continue
                if deliveries < self.queue.max_delivery_attempts:
                    continue
                try:
                    await self.queue.dead_letter(
                        message.message_id,
                        {"job_id": message.job_id, "kind": message.kind.value},
                        "handler",
                    )
                except QueueError:
                    logger.exception(
                        "generation message dead-letter failed",
                        extra={"message_id": message.message_id},
                    )
                else:
                    logger.error(
                        "generation message moved to dead letter",
                        extra={
                            "message_id": message.message_id,
                            "job_id": message.job_id,
                            "delivery_count": deliveries,
                        },
                    )
                continue
            if handled is False:
                logger.info(
                    "leaving active queue message pending",
                    extra={"message_id": message.message_id, "job_id": message.job_id},
                )
                continue
            await self.queue.acknowledge(message.message_id)
        return len(messages)
