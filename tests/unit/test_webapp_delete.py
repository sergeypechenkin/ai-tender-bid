"""Manual deletion is a recorded, asynchronous request: the web app never deletes data itself."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from src.webapp.models import PackageDocument
from src.webapp.ports import PackageGone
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


@pytest.mark.parametrize(
    ("offset", "naive", "accepted"),
    [
        (timedelta(hours=1), False, True),
        (timedelta(seconds=-1), False, False),
        (timedelta(seconds=-1), True, False),
        (timedelta(hours=1), True, True),
    ],
)
async def test_expiry_cutoff_blocks_changes_without_side_effects(
    env: Env, offset: timedelta, naive: bool, accepted: bool
) -> None:
    async with env.client() as c:
        pid = await _package(c)
        doc, etag = env.packages.items[pid]
        until = datetime.now(UTC).replace(tzinfo=None if naive else UTC) + offset
        doc.retention_until = until
        env.packages.items[pid] = (doc, etag)

        upload = await c.put(f"/api/packages/{pid}/uploads?filename=a.pdf", content=b"a")
        role = await c.put(f"/api/packages/{pid}/files/f1/role", json={"role": "source"})
        if accepted:
            assert upload.status_code == 201
            return
        assert upload.status_code == 409 and role.status_code == 409
        assert not env.blobs.blobs and not env.jobs.items
        assert (await c.post(f"/api/packages/{pid}/prepare")).status_code == 409
        assert env.packages.items[pid][0].uploads == []


async def test_role_change_is_refused_after_a_deletion_request(env: Env) -> None:
    async with env.client() as c:
        pid = await _package(c)
        await c.delete(f"/api/packages/{pid}")
        role = await c.put(f"/api/packages/{pid}/files/f1/role", json={"role": "source"})
        assert role.status_code == 409
        assert env.packages.items[pid][0].files == []


async def test_delete_racing_the_cleanup_is_reported_as_gone(env: Env) -> None:
    async with env.client() as c:
        pid = await _package(c)
        replace = env.packages.replace

        async def cleanup_wins(package: PackageDocument, etag: str) -> None:
            env.packages.items.pop(package.id)
            raise PackageGone

        env.packages.replace = cleanup_wins  # type: ignore[method-assign]
        assert (await c.delete(f"/api/packages/{pid}")).status_code == 404
        env.packages.replace = replace  # type: ignore[method-assign]
