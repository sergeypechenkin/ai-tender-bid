"""Manufacturer profile loading (architecture section 8) and profile-to-field mapping.

The profile is loaded at runtime from access-controlled Blob Storage with managed identity.
Only its location is configuration; its contents never enter settings, logs or source control.
"""

from __future__ import annotations

from typing import Any, Final

import yaml
from azure.core.exceptions import AzureError
from azure.storage.blob.aio import BlobServiceClient
from pydantic import ValidationError

from src.shared.clients import blob_service_client, get_credential
from src.shared.config import Settings
from src.shared.safe_logging import get_logger
from src.shared.schemas import TBD, FieldValue, ManufacturerProfile, Status

log = get_logger("profile")

PROFILE_ATTRIBUTES: Final = frozenset(ManufacturerProfile.model_fields) - {"schema_version"}


class ProfileError(RuntimeError):
    """Base class for profile problems. Messages never contain profile values."""


class ProfileLoadError(ProfileError):
    """A profile blob is configured but cannot be read."""


class ProfileValidationError(ProfileError):
    """The profile exists but is malformed."""


def parse_profile(data: bytes | str) -> ManufacturerProfile:
    try:
        raw: Any = yaml.safe_load(data)
    except yaml.YAMLError as exc:
        raise ProfileValidationError("Manufacturer profile is not valid YAML") from exc
    if not isinstance(raw, dict):
        raise ProfileValidationError("Manufacturer profile must be a mapping of fields")
    try:
        return ManufacturerProfile.model_validate(raw)
    except ValidationError as exc:
        # Report only field paths and error kinds; never echo input values.
        problems = "; ".join(
            f"{'.'.join(str(p) for p in e['loc']) or 'profile'}: {e['type']}"
            for e in exc.errors(include_input=False)
        )
        raise ProfileValidationError(f"Manufacturer profile is invalid ({problems})") from None


async def load_profile(
    settings: Settings, blob_service: BlobServiceClient | None = None
) -> ManufacturerProfile:
    """Return the configured profile, or the explicit ``[TBD]`` profile when none is configured.

    A configured but unreadable blob raises ``ProfileLoadError``; malformed content raises
    ``ProfileValidationError``. Neither ever falls back to ``[TBD]``.
    """
    if not settings.profile_blob:
        log.info("profile.not_configured")
        return ManufacturerProfile.tbd()

    if blob_service is None:
        credential = get_credential(settings)
        try:
            async with blob_service_client(settings, credential) as service:
                data = await _download(service, settings)
        finally:
            await credential.close()
    else:
        data = await _download(blob_service, settings)

    profile = parse_profile(data)
    log.info("profile.loaded")
    return profile


async def _download(service: BlobServiceClient, settings: Settings) -> bytes:
    try:
        blob = service.get_blob_client(settings.profile_container, str(settings.profile_blob))
        stream = await blob.download_blob()
        return bytes(await stream.readall())
    except AzureError as exc:
        log.error("profile.load_failed", error_type=type(exc).__name__)
        raise ProfileLoadError(
            f"Configured Manufacturer profile could not be read ({type(exc).__name__})"
        ) from None


def profile_field_value(
    profile: ManufacturerProfile,
    attribute: str,
    field_id: str,
    line_item_key: str | None = None,
    existing: FieldValue | None = None,
) -> FieldValue:
    """Fill a template field from a profile attribute.

    Returns ``profile`` for a populated value and ``manufacturer_decision`` with the literal
    ``[TBD]`` otherwise. Profile data never overrides anything already determined: any
    ``existing`` value other than ``not_specified`` (notably ``extracted``) is returned unchanged.
    """
    if attribute not in PROFILE_ATTRIBUTES:
        raise ValueError(f"Unknown profile attribute: {attribute}")
    if existing is not None:
        if existing.field_id != field_id or existing.line_item_key != line_item_key:
            raise ValueError("existing value does not belong to this field")
        if existing.status is not Status.NOT_SPECIFIED:
            return existing

    raw = getattr(profile, attribute)
    items = raw if isinstance(raw, list) else [raw]
    unit = "days" if attribute == "standard_quote_validity_days" else None
    if not items or any(item == TBD for item in items):
        return FieldValue(
            field_id=field_id,
            line_item_key=line_item_key,
            value=TBD,
            unit=unit,
            status=Status.MANUFACTURER_DECISION,
        )
    return FieldValue(
        field_id=field_id,
        line_item_key=line_item_key,
        value="; ".join(str(item) for item in items),
        unit=unit,
        status=Status.PROFILE,
        profile_reference=f"manufacturer_profile.{attribute}",
    )
