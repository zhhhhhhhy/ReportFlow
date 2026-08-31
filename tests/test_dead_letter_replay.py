from __future__ import annotations

import asyncio

from scripts.replay_dead_letter import replay_dead_letter


def test_replay_dead_letter_requeues_and_removes_atomically(monkeypatch):
    class FakePipeline:
        def __init__(self):
            self.operations = []

        def xadd(self, *args, **kwargs):
            self.operations.append(("xadd", args, kwargs))
            return self

        def xdel(self, *args, **kwargs):
            self.operations.append(("xdel", args, kwargs))
            return self

        async def execute(self):
            return ["source-2", 1]

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

    class FakeRedis:
        def __init__(self):
            self.pipeline_instance = FakePipeline()

        async def xrange(self, stream, min, max, count):
            assert stream == "dead"
            assert min == max == "1-0"
            assert count == 1
            return [("1-0", {"job_id": "job-1", "kind": "generate_report"})]

        def pipeline(self, transaction=True):
            assert transaction is True
            return self.pipeline_instance

        async def aclose(self):
            return None

    fake = FakeRedis()
    import redis.asyncio

    monkeypatch.setattr(redis.asyncio.Redis, "from_url", lambda *args, **kwargs: fake)

    async def scenario():
        result = await replay_dead_letter(
            "redis://unused",
            source_stream="source",
            dead_letter_stream="dead",
            message_id="1-0",
        )
        assert result == "source-2"

    asyncio.run(scenario())
    assert [item[0] for item in fake.pipeline_instance.operations] == ["xadd", "xdel"]
