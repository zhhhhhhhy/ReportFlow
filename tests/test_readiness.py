from __future__ import annotations

import asyncio
from types import SimpleNamespace

import httpx
import pytest

from reportflow.config import Settings
from reportflow.readiness import (
    ReadinessDependencyError,
    ReadinessProbeTimeout,
    SingleFlightReadinessProbe,
)


def test_readiness_timeout_configuration_is_fail_closed():
    with pytest.raises(ValueError, match="readiness 总超时"):
        Settings(
            REPORTFLOW_READINESS_TIMEOUT_SECONDS=2,
            REPORTFLOW_S3_HEALTHCHECK_TIMEOUT_SECONDS=1,
            _env_file=None,
        )

    settings = Settings(
        REPORTFLOW_READINESS_TIMEOUT_SECONDS=2.5,
        REPORTFLOW_S3_HEALTHCHECK_TIMEOUT_SECONDS=1,
        _env_file=None,
    )
    assert settings.readiness_timeout_seconds == 2.5
    assert settings.s3_healthcheck_timeout_seconds == 1


def test_singleflight_probe_coalesces_concurrent_callers_and_closes():
    async def scenario() -> None:
        calls = 0
        started = asyncio.Event()
        release = asyncio.Event()

        async def check_object_store() -> None:
            nonlocal calls
            calls += 1
            started.set()
            await release.wait()

        probe = SingleFlightReadinessProbe(
            {"object_store": check_object_store},
            timeout_seconds=1,
        )
        first = asyncio.create_task(probe.check())
        await started.wait()
        second = asyncio.create_task(probe.check())
        await asyncio.sleep(0)
        assert calls == 1
        release.set()
        assert await asyncio.gather(first, second) == [
            ("object_store",),
            ("object_store",),
        ]

        await probe.close()
        await probe.close()
        with pytest.raises(RuntimeError, match="closed"):
            await probe.check()

    asyncio.run(scenario())


def test_singleflight_probe_has_bounded_timeout_and_component_errors():
    async def scenario() -> None:
        calls = 0
        canceled = asyncio.Event()

        async def blocked() -> None:
            nonlocal calls
            calls += 1
            try:
                await asyncio.Event().wait()
            finally:
                canceled.set()

        timeout_probe = SingleFlightReadinessProbe(
            {"database": blocked},
            timeout_seconds=0.02,
        )
        outcomes = await asyncio.gather(
            timeout_probe.check(),
            timeout_probe.check(),
            return_exceptions=True,
        )
        assert calls == 1
        assert all(isinstance(item, ReadinessProbeTimeout) for item in outcomes)
        assert all(item.timed_out_components == ("database",) for item in outcomes)
        assert all(item.failed_components == () for item in outcomes)
        assert all(item.healthy_components == () for item in outcomes)
        await asyncio.wait_for(canceled.wait(), timeout=0.2)
        await timeout_probe.close()

        async def healthy() -> None:
            return None

        async def failed() -> None:
            raise RuntimeError("private endpoint detail")

        dependency_probe = SingleFlightReadinessProbe(
            {
                "database": healthy,
                "object_store": healthy,
                "redis": failed,
            },
            timeout_seconds=1,
        )
        with pytest.raises(ReadinessDependencyError) as caught:
            await dependency_probe.check()
        assert caught.value.failed_components == ("redis",)
        assert caught.value.healthy_components == ("database", "object_store")
        assert "private endpoint detail" not in str(caught.value)
        await dependency_probe.close()

    asyncio.run(scenario())


def test_api_readiness_timeout_is_shared_and_recovers(monkeypatch):
    import reportflow.production_api as production_api
    from reportflow.metrics import API_DEPENDENCY_READY

    async def scenario() -> None:
        database_calls = 0
        database_ready = False
        canceled = asyncio.Event()

        async def fake_ping_database(engine) -> None:
            nonlocal database_calls
            database_calls += 1
            if database_ready:
                return
            try:
                await asyncio.Event().wait()
            finally:
                canceled.set()

        class Redis:
            async def ping(self):
                return True

        class ObjectStore:
            def ping(self):
                return None

        class Runtime:
            def __init__(self):
                self.engine = object()
                self.queue = SimpleNamespace(redis=Redis())
                self.object_store = ObjectStore()
                self.closed = False

            async def close(self):
                self.closed = True

        runtime = Runtime()
        monkeypatch.setattr(production_api, "ping_database", fake_ping_database)
        monkeypatch.setattr(
            production_api.ProductionRuntime,
            "create",
            classmethod(lambda cls, settings=None: runtime),
        )
        settings = Settings(_env_file=None)
        settings.readiness_timeout_seconds = 0.03
        app = production_api.create_production_app(settings)

        async with app.router.lifespan_context(app):
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(
                transport=transport,
                base_url="http://test",
            ) as client:
                first, second = await asyncio.gather(
                    client.get("/health/ready"),
                    client.get("/health/ready"),
                )
                assert database_calls == 1
                assert first.status_code == second.status_code == 503
                assert first.headers["Retry-After"] == "5"
                assert first.json() == {
                    "code": "DEPENDENCY_UNAVAILABLE",
                    "message": "服务暂不可用",
                }
                assert API_DEPENDENCY_READY.labels("database")._value.get() == 0
                assert API_DEPENDENCY_READY.labels("redis")._value.get() == 1
                assert API_DEPENDENCY_READY.labels("object_store")._value.get() == 1
                await asyncio.wait_for(canceled.wait(), timeout=0.2)

                database_ready = True
                recovered = await client.get("/health/ready")
                assert recovered.status_code == 200
                assert recovered.json() == {"status": "ready"}
                assert database_calls == 2
                assert all(
                    API_DEPENDENCY_READY.labels(component)._value.get() == 1
                    for component in ("database", "redis", "object_store")
                )

        assert runtime.closed is True

    asyncio.run(scenario())

def test_readiness_timeout_preserves_completed_component_statuses():
    async def scenario() -> None:
        async def healthy() -> None:
            return None

        async def failed() -> None:
            raise RuntimeError("private redis detail")

        async def blocked() -> None:
            await asyncio.Event().wait()

        probe = SingleFlightReadinessProbe(
            {
                "database": healthy,
                "object_store": blocked,
                "redis": failed,
            },
            timeout_seconds=0.02,
        )
        with pytest.raises(ReadinessProbeTimeout) as caught:
            await probe.check()
        assert caught.value.healthy_components == ("database",)
        assert caught.value.failed_components == ("redis",)
        assert caught.value.timed_out_components == ("object_store",)
        assert "private redis detail" not in str(caught.value)
        await probe.close()

    asyncio.run(scenario())
