from __future__ import annotations

import pytest

from reportflow.api import create_app


@pytest.mark.parametrize("environment", ("staging", "production", "invalid"))
def test_local_compatibility_api_refuses_non_development(
    monkeypatch,
    environment: str,
):
    monkeypatch.setenv("REPORTFLOW_ENVIRONMENT", environment)

    with pytest.raises(RuntimeError, match="只允许 development"):
        create_app()


def test_local_compatibility_api_remains_available_for_development(
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("REPORTFLOW_ENVIRONMENT", "development")
    monkeypatch.setenv("REPORTFLOW_DATA_DIR", str(tmp_path))

    app = create_app()

    assert app.title == "ReportFlow Standalone"
