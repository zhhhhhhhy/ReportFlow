from __future__ import annotations

from pathlib import Path

import pytest

from scripts.check_supply_chain import validate_api_route_authorization_contract


PROJECT_ROOT = Path(__file__).resolve().parents[1]


def _temporary_project(tmp_path: Path, source: str) -> Path:
    target = tmp_path / "src/reportflow/production_api.py"
    target.parent.mkdir(parents=True)
    target.write_text(source, encoding="utf-8")
    return tmp_path


def test_current_api_routes_match_explicit_authorization_policy():
    validate_api_route_authorization_contract(PROJECT_ROOT)


def test_authorization_policy_rejects_route_without_role_gate(tmp_path: Path):
    source = (PROJECT_ROOT / "src/reportflow/production_api.py").read_text(
        encoding="utf-8"
    )
    source = source.replace(
        '''    async def get_template(request: Request, version_id: str):
        user = await principal(request)
        await require_role_or_403(request, user, "member")
''',
        '''    async def get_template(request: Request, version_id: str):
        user = await principal(request)
''',
        1,
    )

    with pytest.raises(SystemExit, match="authorize exactly once"):
        validate_api_route_authorization_contract(
            _temporary_project(tmp_path, source)
        )


def test_authorization_policy_rejects_unreviewed_business_route(tmp_path: Path):
    source = (PROJECT_ROOT / "src/reportflow/production_api.py").read_text(
        encoding="utf-8"
    )
    source = source.replace(
        "\n\n    return app\n",
        '''

    @app.get("/api/v1/unreviewed")
    async def unreviewed(request: Request):
        user = await principal(request)
        await require_role_or_403(request, user, "member")
        return {"status": "ok"}

    return app
''',
        1,
    )

    with pytest.raises(SystemExit, match="lacks reviewed authorization policy"):
        validate_api_route_authorization_contract(
            _temporary_project(tmp_path, source)
        )
