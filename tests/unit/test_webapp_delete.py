"""Manual deletion is a recorded, asynchronous request: the web app never deletes data itself."""

from __future__ import annotations

import pytest

from tests.unit.test_webapp_api import Env, _package


@pytest.fixture
def env() -> Env:
    return Env()


async def test_delete_is_accepted_asynchronously_and_keeps_data_until_cleanup(env: Env) -> None:
    async with env.client() as c:
        pid = await _package(c)
        await c.put(f"/api/packages/{pid}/uploads?filename=a.pdf", content=b"a")

        first = await c.delete(f"/api/packages/{pid}")
        assert first.status_code == 202
        assert first.json()["status"] == "deletion_requested"
        # Nothing is deleted by the web app; the worker cleanup removes the data later.
        assert len(env.blobs.blobs) == 1
        stored = (await c.get(f"/api/packages/{pid}")).json()
        assert stored["deletion_requested_at"] is not None

        again = await c.delete(f"/api/packages/{pid}")
        assert again.status_code == 202
        assert again.json()["requested_at"] == first.json()["requested_at"]

        assert (
            await c.put(f"/api/packages/{pid}/uploads?filename=b.pdf", content=b"b")
        ).status_code == 409
        assert (await c.post(f"/api/packages/{pid}/prepare")).status_code == 409
        assert (await c.delete("/api/packages/missing")).status_code == 404
