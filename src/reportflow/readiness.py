from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping


ReadinessCheck = Callable[[], Awaitable[None]]


class ReadinessProbeError(RuntimeError):
    """Base class for bounded dependency-readiness failures."""


class ReadinessProbeTimeout(ReadinessProbeError):
    def __init__(
        self,
        timed_out_components: tuple[str, ...],
        failed_components: tuple[str, ...],
        healthy_components: tuple[str, ...],
    ):
        super().__init__("dependency readiness check timed out")
        self.timed_out_components = timed_out_components
        self.failed_components = failed_components
        self.healthy_components = healthy_components


class ReadinessDependencyError(ReadinessProbeError):
    def __init__(
        self,
        failed_components: tuple[str, ...],
        healthy_components: tuple[str, ...],
    ):
        super().__init__("dependency readiness check failed")
        self.failed_components = failed_components
        self.healthy_components = healthy_components


class SingleFlightReadinessProbe:
    """Run one bounded dependency check and share it across concurrent callers."""

    def __init__(
        self,
        checks: Mapping[str, ReadinessCheck],
        timeout_seconds: float,
    ):
        if not checks or timeout_seconds <= 0:
            raise ValueError("readiness checks and timeout must be configured")
        self._checks = tuple(sorted(checks.items()))
        self._timeout_seconds = timeout_seconds
        self._lock = asyncio.Lock()
        self._task: asyncio.Task[tuple[str, ...]] | None = None
        self._closed = False

    async def _run(self) -> tuple[str, ...]:
        async def run_component(name: str, check: ReadinessCheck):
            try:
                await check()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001
                return name, False
            return name, True

        tasks = {
            name: asyncio.create_task(run_component(name, check))
            for name, check in self._checks
        }
        try:
            done, pending = await asyncio.wait(
                tasks.values(),
                timeout=self._timeout_seconds,
            )
        except asyncio.CancelledError:
            for task in tasks.values():
                task.cancel()
            await asyncio.gather(*tasks.values(), return_exceptions=True)
            raise

        results = [task.result() for task in done]
        healthy = tuple(sorted(name for name, ready in results if ready))
        failed = tuple(sorted(name for name, ready in results if not ready))
        if pending:
            timed_out = tuple(
                name for name, task in tasks.items() if task in pending
            )
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            raise ReadinessProbeTimeout(timed_out, failed, healthy)
        if failed:
            raise ReadinessDependencyError(failed, healthy)
        return healthy

    @staticmethod
    def _consume_exception(task: asyncio.Task[tuple[str, ...]]) -> None:
        if not task.cancelled():
            task.exception()

    async def check(self) -> tuple[str, ...]:
        async with self._lock:
            if self._closed:
                raise RuntimeError("readiness probe is closed")
            if self._task is None or self._task.done():
                self._task = asyncio.create_task(self._run())
                self._task.add_done_callback(self._consume_exception)
            task = self._task
        return await asyncio.shield(task)

    async def close(self) -> None:
        async with self._lock:
            if self._closed:
                return
            self._closed = True
            task = self._task
            self._task = None
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
