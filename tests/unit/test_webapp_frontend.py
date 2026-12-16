"""Frontend checks that need Python: static hosting and the single status colour mapping."""

from __future__ import annotations

import re
from pathlib import Path

import httpx

from src.shared.config import Settings
from src.shared.schemas import STATUS_COLOURS
from src.webapp.app import Deps, create_app
from src.webapp.auth import TokenVerifier
from tests.unit.test_webapp_api import AUDIENCE, GROUP, JWK, TENANT, Env

FRONTEND = Path(__file__).parents[2] / "src" / "webapp" / "frontend"


def test_frontend_status_colours_match_shared_mapping() -> None:
    source = (FRONTEND / "src" / "status.ts").read_text(encoding="utf-8")
    block = source.split("STATUS_COLOURS = {", 1)[1].split("}", 1)[0]
    in_ts = dict(re.findall(r'(\w+):\s*"([0-9A-F]{6})"', block))
    assert in_ts == {status.value: colour for status, colour in STATUS_COLOURS.items()}


async def test_built_frontend_is_served_without_shadowing_the_api(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<title>Tender Response Assistant</title>")
    env = Env()
    settings = Settings(entra_tenant_id=TENANT, entra_audience=AUDIENCE, allowed_group_id=GROUP)

    async def jwks() -> dict[str, object]:
        return {"keys": [JWK]}

    app = create_app(
        settings,
        TokenVerifier(settings, jwks),
        Deps(env.packages, env.jobs, env.blobs, env.queue),
        frontend_dir=tmp_path,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        page = await c.get("/")
        assert page.status_code == 200 and "Tender Response Assistant" in page.text
        assert (await c.get("/healthz")).json() == {"status": "ok"}
        assert (await c.get("/api/packages")).status_code == 401
