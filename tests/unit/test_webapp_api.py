"""Offline API tests: in-memory fakes, locally signed Entra-style tokens, synthetic data only."""

from __future__ import annotations

import base64
import json
import time
import tracemalloc
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa

from src.shared.config import Settings
from src.shared.schemas import FileRole, Job, JobMessage, PackageFile
from src.webapp.app import Deps, create_app
from src.webapp.auth import TokenVerifier
from src.webapp.models import PackageDocument
from src.webapp.ports import (
    AlreadyExists,
    BlobContent,
    BlobInfo,
    EtagConflict,
    NotFound,
)

TENANT, AUDIENCE, GROUP = "tenant-1", "api://tender-test", "group-1"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
JWK: dict[str, Any] = {
    **jwt.algorithms.RSAAlgorithm.to_jwk(KEY.public_key(), as_dict=True),
    "kid": "k1",
}


def token(*, groups: list[str] | None = None, roles: list[str] | None = None, **over: Any) -> str:
    claims: dict[str, Any] = {
        "oid": "user-1",
        "aud": AUDIENCE,
        "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0",
        "exp": int(time.time()) + 600,
        "groups": [GROUP] if groups is None else groups,
        "roles": roles or [],
        **over,
    }
    return jwt.encode(claims, KEY, algorithm="RS256", headers={"kid": "k1"})


def auth(**kw: Any) -> dict[str, str]:
    return {"Authorization": f"Bearer {token(**kw)}"}


class FakePackages:
    def __init__(self) -> None:
        self.items: dict[str, tuple[PackageDocument, int]] = {}
        self.fail_next_replace = 0

    async def create(self, package: PackageDocument) -> None:
        self.items[package.id] = (package.model_copy(deep=True), 1)

    async def get(self, package_id: str) -> tuple[PackageDocument, str] | None:
        found = self.items.get(package_id)
        return None if found is None else (found[0].model_copy(deep=True), str(found[1]))

    async def list(self, limit: int) -> list[PackageDocument]:
        return [p for p, _ in self.items.values()][:limit]

    async def replace(self, package: PackageDocument, etag: str) -> None:
        if self.fail_next_replace:
            self.fail_next_replace -= 1
            self.items[package.id] = (self.items[package.id][0], self.items[package.id][1] + 1)
            raise EtagConflict
        if str(self.items[package.id][1]) != etag:
            raise EtagConflict
        self.items[package.id] = (package.model_copy(deep=True), self.items[package.id][1] + 1)


class FakeJobs:
    def __init__(self) -> None:
        self.items: dict[str, Job] = {}

    async def create(self, job: Job) -> None:
        if job.job_id in self.items:
            raise AlreadyExists
        self.items[job.job_id] = job

    async def get(self, package_id: str, job_id: str) -> Job | None:
        job = self.items.get(job_id)
        return job if job and job.package_id == package_id else None


class FakeBlobs:
    def __init__(self) -> None:
        self.blobs: dict[tuple[str, str], int] = {}
        self.contents: dict[tuple[str, str], bytes] = {}
        self.max_chunk = 0
        self.chunks = 0

    async def upload(
        self, container: str, blob_name: str, chunks: AsyncIterator[bytes], content_type: str | None
    ) -> None:
        total = 0
        async for chunk in chunks:  # consume and discard: a real store would stage a block
            total += len(chunk)
            self.chunks += 1
            self.max_chunk = max(self.max_chunk, len(chunk))
        self.blobs[(container, blob_name)] = total

    async def delete(self, container: str, blob_name: str) -> None:
        self.blobs.pop((container, blob_name), None)
        self.contents.pop((container, blob_name), None)

    def put(self, container: str, blob_name: str, data: bytes) -> None:
        self.blobs[(container, blob_name)] = len(data)
        self.contents[(container, blob_name)] = data

    async def list(self, container: str, prefix: str, limit: int) -> list[BlobInfo]:
        return [
            BlobInfo(name, size)
            for (c, name), size in sorted(self.blobs.items())
            if c == container and name.startswith(prefix)
        ][:limit]

    async def download(self, container: str, blob_name: str) -> BlobContent:
        if (container, blob_name) not in self.contents:
            raise NotFound
        data = self.contents[(container, blob_name)]

        async def chunks() -> AsyncIterator[bytes]:
            yield data

        return BlobContent(len(data), chunks())


class FakeQueue:
    def __init__(self) -> None:
        self.messages: list[JobMessage] = []
        self.fail = False

    async def send(self, message: JobMessage) -> None:
        if self.fail:
            raise RuntimeError("queue down")
        self.messages.append(message)


class Env:
    def __init__(self) -> None:
        self.packages, self.jobs, self.blobs, self.queue = (
            FakePackages(),
            FakeJobs(),
            FakeBlobs(),
            FakeQueue(),
        )
        self.settings = Settings(
            entra_tenant_id=TENANT,
            entra_audience=AUDIENCE,
            allowed_group_id=GROUP,
            max_upload_bytes=1024 * 1024,
        )

        async def jwks() -> dict[str, Any]:
            return {"keys": [JWK]}

        self.app = create_app(
            self.settings,
            TokenVerifier(self.settings, jwks),
            Deps(self.packages, self.jobs, self.blobs, self.queue),
        )

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://test", headers=auth()
        )


@pytest.fixture
def env() -> Iterator[Env]:
    yield Env()


async def _package(c: httpx.AsyncClient) -> str:
    r = await c.post("/api/packages", json={"name": "Synthetic RFQ"})
    assert r.status_code == 201
    return str(r.json()["id"])


async def test_create_list_get_and_auth(env: Env) -> None:
    async with env.client() as c:
        pid = await _package(c)
        assert (await c.get("/api/packages")).json()[0]["id"] == pid
        got = (await c.get(f"/api/packages/{pid}")).json()
        assert got["uploaded_by"] == "user-1" and got["preparation_status"] == "none"
        assert (await c.get("/api/packages/missing")).status_code == 404
        assert (await c.get("/api/packages/bad%20id")).status_code == 422
        for headers, code in [
            ({}, 401),
            (auth(groups=["other"]), 403),
            ({"Authorization": "Bearer junk"}, 401),
            (auth(aud="someone-else"), 401),
        ]:
            r = await c.get("/api/packages", headers=headers if headers else {"Authorization": ""})
            assert r.status_code == code


async def test_upload_prepare_and_retry_safe_handoff(env: Env) -> None:
    async with env.client() as c:
        pid = await _package(c)
        assert (await c.post(f"/api/packages/{pid}/prepare")).status_code == 409
        r = await c.put(f"/api/packages/{pid}/uploads?filename=..\\rfq.zip", content=b"PK" * 10)
        assert r.status_code == 201 and r.json()["filename"] == "rfq.zip"
        assert list(env.blobs.blobs.values()) == [20]

        env.queue.fail = True
        failed = await c.post(f"/api/packages/{pid}/prepare")
        assert failed.status_code == 503
        job_id = next(iter(env.jobs.items))
        assert job_id in failed.json()["detail"] and not env.queue.messages

        env.queue.fail = False
        ok = await c.post(f"/api/packages/{pid}/prepare")
        assert ok.status_code == 202 and ok.json()["job_id"] == job_id
        assert len(env.jobs.items) == 1
        assert env.queue.messages == [JobMessage(job_id=job_id, package_id=pid)]
        assert env.queue.messages[0].model_dump().keys() == {
            "schema_version",
            "job_id",
            "package_id",
        }

        late = await c.put(f"/api/packages/{pid}/uploads?filename=x.pdf", content=b"x")
        assert late.status_code == 409


async def test_upload_conflict_retry_and_orphan_cleanup(env: Env) -> None:
    async with env.client() as c:
        pid = await _package(c)
        env.packages.fail_next_replace = 2
        assert (
            await c.put(f"/api/packages/{pid}/uploads?filename=a.pdf", content=b"a")
        ).status_code == 201
        env.packages.fail_next_replace = 10
        r = await c.put(f"/api/packages/{pid}/uploads?filename=b.pdf", content=b"b")
        assert r.status_code == 409 and len(env.blobs.blobs) == 1  # orphan blob removed


async def test_upload_validation(env: Env) -> None:
    async with env.client() as c:
        pid = await _package(c)
        url = f"/api/packages/{pid}/uploads"
        assert (await c.put(f"{url}?filename=..", content=b"x")).status_code == 400
        assert (await c.put(f"{url}?filename=a.pdf", content=b"")).status_code == 400
        assert not env.blobs.blobs
        assert (
            await c.put(f"{url}?filename=a.pdf", content=b"x" * (1024 * 1024 + 1))
        ).status_code == 413
        assert (
            await c.put("/api/packages/nope/uploads?filename=a.pdf", content=b"x")
        ).status_code == 404


async def test_roles_only_for_prepared_supported_files(env: Env) -> None:
    async with env.client() as c:
        pid = await _package(c)
        await c.put(f"/api/packages/{pid}/uploads?filename=a.zip", content=b"x")
        url = f"/api/packages/{pid}/files/f1/role"
        body = {"role": "template_to_fill"}
        assert (await c.put(url, json=body)).status_code == 409  # not prepared

        doc, _ = (await env.packages.get(pid)) or (None, "")
        assert doc is not None
        doc.preparation_status = "prepared"
        doc.files = [
            PackageFile(id="f1", name="Quote.XLSX", sha256="0" * 64, mime_type="x"),
            PackageFile(id="f2", name="form.pdf", sha256="1" * 64, mime_type="application/pdf"),
        ]
        env.packages.items[pid] = (doc, 5)

        ok = await c.put(url, json=body)
        assert ok.status_code == 200
        assert {f["id"]: f["role"] for f in ok.json()["files"]} == {
            "f1": "template_to_fill",
            "f2": "source",
        }
        pdf = await c.put(f"/api/packages/{pid}/files/f2/role", json=body)
        assert pdf.status_code == 422 and "XLSX and DOCX" in pdf.json()["detail"]
        assert (await c.put(f"/api/packages/{pid}/files/zz/role", json=body)).status_code == 404
        assert (await c.put(url, json={"role": "bogus"})).status_code == 422
        back = await c.put(f"/api/packages/{pid}/files/f1/role", json={"role": FileRole.SOURCE})
        assert back.status_code == 200


async def test_catalog_upload_is_admin_only(env: Env) -> None:
    async with env.client() as c:
        url = "/api/catalog/uploads?filename=catalog.xlsx"
        assert (await c.put(url, content=b"x")).status_code == 403
        r = await c.put(url, content=b"abc", headers=auth(roles=["Catalog.Admin"]))
        assert r.status_code == 201
        (container, blob), size = next(iter(env.blobs.blobs.items()))
        assert container == "catalog" and blob.endswith("/catalog.xlsx") and size == 3
        denied = await c.put(url, content=b"x", headers=auth(roles=["Catalog.Admin"], groups=[]))
        assert denied.status_code == 403


async def test_large_upload_streams_with_flat_memory(env: Env) -> None:
    env.settings.max_upload_bytes = 512 * 1024**2
    chunk, count = b"\0" * (1024 * 1024), 100  # 100 MiB

    async def body() -> AsyncIterator[bytes]:
        for _ in range(count):
            yield chunk

    async with env.client() as c:
        pid = await _package(c)
        tracemalloc.start()
        try:
            r = await c.put(f"/api/packages/{pid}/uploads?filename=big.zip", content=body())
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
    assert r.status_code == 201 and r.json()["size_bytes"] == count * len(chunk)
    assert env.blobs.chunks > 1 and env.blobs.max_chunk <= 1024 * 1024
    assert peak < 16 * 1024**2


def _forged(headers: dict[str, Any], **claims: Any) -> dict[str, str]:
    base: dict[str, Any] = {
        "oid": "user-1",
        "aud": AUDIENCE,
        "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0",
        "exp": int(time.time()) + 600,
        "groups": [GROUP],
    }
    if isinstance(headers.get("kid"), str):
        encoded = jwt.encode({**base, **claims}, KEY, algorithm="RS256", headers=headers)
    else:
        # PyJWT refuses to sign a non-string kid, so craft an unsigned-looking token by hand.
        def part(d: dict[str, Any]) -> str:
            return base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()

        encoded = f"{part({'alg': 'RS256', **headers})}.{part({**base, **claims})}.c2ln"
    return {"Authorization": f"Bearer {encoded}"}


@pytest.mark.parametrize(
    ("headers", "claims", "expected"),
    [
        ({"kid": 5}, {}, 401),
        ({"kid": ["k1"]}, {}, 401),
        ({"kid": {"a": 1}}, {}, 401),
        ({"kid": "k1"}, {"groups": GROUP}, 401),
        ({"kid": "k1"}, {"groups": {"x": GROUP}}, 401),
        ({"kid": "k1"}, {"groups": [GROUP, 7]}, 401),
        ({"kid": "k1"}, {"roles": "Catalog.Admin"}, 401),
        ({"kid": "k1"}, {"roles": [["Catalog.Admin"]]}, 401),
        ({"kid": "k1"}, {"oid": 7}, 401),
        ({"kid": "k1"}, {"oid": ["u"]}, 401),
        ({"kid": "k1"}, {"groups": None}, 401),
        ({"kid": "k1"}, {"groups": [], "_claim_names": "x"}, 403),
        ({"kid": "k1"}, {"groups": [], "_claim_names": ["groups"]}, 403),
    ],
)
async def test_malformed_token_shapes_fail_closed(
    env: Env, headers: dict[str, Any], claims: dict[str, Any], expected: int
) -> None:
    async with env.client() as c:
        r = await c.get("/api/packages", headers=_forged(headers, **claims))
        assert r.status_code == expected


async def test_garbage_tokens_and_jwks_fail_closed(env: Env) -> None:
    async def bad_jwks() -> dict[str, Any]:
        return {"keys": [None, "x", {"kid": 3}, {"kid": "k1", "kty": "RSA"}, {"kid": ["k"]}]}

    env.app.state.verifier = TokenVerifier(env.settings, bad_jwks)
    async with env.client() as c:
        for value in ("Bearer a.b.c", "Bearer ", "Basic abc", "Bearer " + token().split(".")[0]):
            assert (
                await c.get("/api/packages", headers={"Authorization": value})
            ).status_code == 401
        assert (await c.get("/api/packages", headers=auth())).status_code == 401
