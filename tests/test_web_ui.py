from __future__ import annotations

import asyncio

import httpx

from reportflow.config import Settings
from reportflow.production_api import create_production_app


def test_production_app_serves_same_origin_ui_with_security_headers():
    async def scenario() -> None:
        app = create_production_app(Settings(_env_file=None))
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            page = await client.get("/")
            script = await client.get("/ui/app.js")
        assert page.status_code == 200
        assert "ReportFlow" in page.text
        assert page.headers["Cache-Control"] == "no-store"
        assert "Content-Security-Policy" in page.headers
        assert script.status_code == 200
        assert "localStorage" not in script.text
        assert "api/v1/image-assets" in script.text
        assert "generation-jobs/${state.jobId}/cancel" in script.text
        assert "cancelGeneration" in page.text

    asyncio.run(scenario())
