"""Entra ID bearer-token validation. No keys or secrets; only the tenant's public JWKS."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import httpx
import jwt
from fastapi import HTTPException, Request

from src.shared.config import Settings

JwksFetcher = Callable[[], Awaitable[dict[str, Any]]]
_JWKS_TTL_SECONDS = 3600
_JWKS_MIN_REFRESH_SECONDS = 30


@dataclass(frozen=True)
class Principal:
    user_id: str
    groups: frozenset[str] = field(default_factory=frozenset)
    roles: frozenset[str] = field(default_factory=frozenset)


def http_jwks_fetcher(tenant_id: str) -> JwksFetcher:
    url = f"https://login.microsoftonline.com/{tenant_id}/discovery/v2.0/keys"

    async def fetch() -> dict[str, Any]:
        async with httpx.AsyncClient(timeout=5) as client:
            response = await client.get(url)
            response.raise_for_status()
            data: dict[str, Any] = response.json()
            return data

    return fetch


def _string_claim(claims: dict[str, Any], name: str) -> frozenset[str]:
    value = claims.get(name, [])
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise HTTPException(401, "Invalid token")
    return frozenset(value)


class TokenVerifier:
    def __init__(self, settings: Settings, fetch_jwks: JwksFetcher | None = None) -> None:
        if not (settings.entra_tenant_id and settings.entra_audience and settings.allowed_group_id):
            raise RuntimeError(
                "TRA_ENTRA_TENANT_ID, TRA_ENTRA_AUDIENCE and TRA_ALLOWED_GROUP_ID are required"
            )
        self._settings = settings
        self._issuer = f"https://login.microsoftonline.com/{settings.entra_tenant_id}/v2.0"
        self._fetch = fetch_jwks or http_jwks_fetcher(settings.entra_tenant_id)
        self._keys: dict[str, Any] = {}
        self._fetched_at = 0.0

    async def _key_for(self, kid: str) -> Any:
        stale = time.monotonic() - self._fetched_at > _JWKS_TTL_SECONDS
        unknown = kid not in self._keys
        if stale or (unknown and time.monotonic() - self._fetched_at > _JWKS_MIN_REFRESH_SECONDS):
            jwks = await self._fetch()
            keys: dict[str, Any] = {}
            for k in jwks.get("keys", []):
                if isinstance(k, dict) and isinstance(k.get("kid"), str):
                    try:
                        keys[k["kid"]] = jwt.PyJWK(k).key
                    except jwt.PyJWTError:
                        continue
            self._keys = keys
            self._fetched_at = time.monotonic()
        return self._keys.get(kid)

    async def verify(self, token: str) -> Principal:
        try:
            header = jwt.get_unverified_header(token)
            kid = header.get("kid")
            key = await self._key_for(kid) if isinstance(kid, str) and kid else None
            if key is None or header.get("alg") != "RS256":
                raise HTTPException(401, "Invalid token")
            claims = jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                audience=self._settings.entra_audience,
                issuer=self._issuer,
                options={"require": ["exp", "iss", "aud", "oid"]},
            )
        except (jwt.PyJWTError, httpx.HTTPError, KeyError, ValueError, TypeError, AttributeError):
            raise HTTPException(401, "Invalid token") from None
        names = claims.get("_claim_names")
        if "groups" not in claims and isinstance(names, dict) and "groups" in names:
            raise HTTPException(403, "Group membership cannot be determined from this token")
        oid = claims.get("oid")
        if not isinstance(oid, str) or not oid:
            raise HTTPException(401, "Invalid token")
        groups = _string_claim(claims, "groups")
        roles = _string_claim(claims, "roles")
        if self._settings.allowed_group_id not in groups:
            raise HTTPException(403, "User is not in the allowed security group")
        return Principal(user_id=oid, groups=groups, roles=roles)


async def current_principal(request: Request) -> Principal:
    authorization = request.headers.get("authorization", "")
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(401, "Bearer token required", headers={"WWW-Authenticate": "Bearer"})
    verifier: TokenVerifier = request.app.state.verifier
    principal = await verifier.verify(token)
    request.state.principal = principal
    return principal


async def require_admin(request: Request) -> Principal:
    principal = await current_principal(request)
    settings: Settings = request.app.state.settings
    if settings.admin_role not in principal.roles:
        raise HTTPException(403, "Admin role required")
    return principal
