from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from azure.core.exceptions import ResourceNotFoundError

from src.shared.config import Settings
from src.shared.profile import (
    ProfileLoadError,
    ProfileValidationError,
    load_profile,
    parse_profile,
    profile_field_value,
)
from src.shared.schemas import TBD, FieldValue, ManufacturerProfile, Status

REPO = Path(__file__).resolve().parents[2]
SYNTHETIC = "Synthetic Manufacturer Ltd"


def synthetic_yaml(**overrides: Any) -> str:
    data = ManufacturerProfile.tbd().model_dump(mode="json")
    data.update(legal_name=SYNTHETIC, quality_certifications=["ISO-SYN"], **overrides)
    return "\n".join(f"{k}: {v!r}" for k, v in data.items())


class FakeBlobService:
    def __init__(self, payload: bytes | Exception) -> None:
        self.payload = payload
        self.requested: tuple[str, str] | None = None

    def get_blob_client(self, container: str, blob: str) -> Any:
        self.requested = (container, blob)
        outer = self

        class _Blob:
            async def download_blob(self) -> Any:
                if isinstance(outer.payload, Exception):
                    raise outer.payload

                class _Stream:
                    async def readall(self) -> bytes:
                        assert isinstance(outer.payload, bytes)
                        return outer.payload

                return _Stream()

        return _Blob()


def settings(blob: str | None = "profile.yaml") -> Settings:
    return Settings(profile_blob=blob)


def test_example_profile_is_all_tbd() -> None:
    text = (REPO / "config" / "manufacturer_profile.example.yaml").read_text()
    assert parse_profile(text) == ManufacturerProfile.tbd()


async def test_unconfigured_profile_is_explicit_tbd() -> None:
    profile = await load_profile(settings(None), blob_service=FakeBlobService(b"unused"))  # type: ignore[arg-type]
    assert profile == ManufacturerProfile.tbd()


async def test_valid_profile_loads_from_configured_blob() -> None:
    fake = FakeBlobService(synthetic_yaml().encode())
    profile = await load_profile(settings(), blob_service=fake)  # type: ignore[arg-type]
    assert profile.legal_name == SYNTHETIC
    assert fake.requested == ("config", "profile.yaml")


async def test_configured_but_inaccessible_profile_raises() -> None:
    fake = FakeBlobService(ResourceNotFoundError("gone"))
    with pytest.raises(ProfileLoadError):
        await load_profile(settings(), blob_service=fake)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "text",
    [
        "legal_name: [unclosed",
        "- just\n- a list",
        synthetic_yaml(standard_quote_validity_days="'soon'"),
        synthetic_yaml(standard_quote_validity_days=True),
        synthetic_yaml(standard_quote_validity_days=30.0),
        synthetic_yaml(standard_quote_validity_days=0),
        "legal_name: Only One Field",
        synthetic_yaml(unexpected="1"),
    ],
)
def test_invalid_profile_raises_clear_error_without_values(text: str) -> None:
    with pytest.raises(ProfileValidationError) as err:
        parse_profile(text)
    assert SYNTHETIC not in str(err.value) and "soon" not in str(err.value)


def test_tbd_maps_to_manufacturer_decision() -> None:
    value = profile_field_value(ManufacturerProfile.tbd(), "vat_no", "f1", "1")
    assert (value.status, value.value) == (Status.MANUFACTURER_DECISION, TBD)
    certs = profile_field_value(ManufacturerProfile.tbd(), "quality_certifications", "f2")
    assert certs.status is Status.MANUFACTURER_DECISION


def test_populated_value_maps_to_profile_with_reference() -> None:
    profile = parse_profile(synthetic_yaml(standard_quote_validity_days=90))
    name = profile_field_value(profile, "legal_name", "f1")
    assert (name.status, name.value) == (Status.PROFILE, SYNTHETIC)
    assert name.profile_reference == "manufacturer_profile.legal_name"
    days = profile_field_value(profile, "standard_quote_validity_days", "f2")
    assert (days.value, days.unit) == ("90", "days")
    with pytest.raises(ValueError):
        profile_field_value(profile, "not_an_attribute", "f3")


def test_profile_never_overrides_existing_values() -> None:
    profile = parse_profile(synthetic_yaml())
    extracted = FieldValue(
        field_id="f1",
        value="From Tender",
        status=Status.EXTRACTED,
        source_document="d",
        page=1,
        quote="From Tender",
        quote_verified=True,
    )
    assert profile_field_value(profile, "legal_name", "f1", existing=extracted) is extracted
    for status in (Status.VTA, Status.VTC, Status.CONFLICT, Status.SUGGESTED):
        kwargs: dict[str, Any] = {}
        if status is Status.SUGGESTED:
            kwargs["catalog_reference"] = {"document": "c", "page": 1}
        if status is Status.CONFLICT:
            kwargs["candidates"] = [
                {"value": "1", "source_document": "a", "page": 1},
                {"value": "2", "source_document": "b", "page": 1},
            ]
        existing = FieldValue.model_validate(
            {"field_id": "f1", "status": status, "value": "x", **kwargs}
        )
        assert profile_field_value(profile, "legal_name", "f1", existing=existing) is existing
    missing = FieldValue(field_id="f1", status=Status.NOT_SPECIFIED)
    assert (
        profile_field_value(profile, "legal_name", "f1", existing=missing).status is Status.PROFILE
    )
    with pytest.raises(ValueError):
        profile_field_value(profile, "legal_name", "other", existing=extracted)


def test_parse_errors_are_content_free_and_unchained() -> None:
    secret = "SYNTHETIC-SECRET-key-99"
    for text in (
        f"legal_name: [{secret}",
        synthetic_yaml(**{secret: "x"}),
        f"{secret}: 1\nlegal_name: ok",
    ):
        with pytest.raises(ProfileValidationError) as err:
            parse_profile(text)
        assert secret not in str(err.value)
        assert err.value.__cause__ is None and err.value.__context__ is None
        assert err.value.__suppress_context__ is False
    with pytest.raises(ProfileValidationError, match="unknown field"):
        parse_profile(synthetic_yaml(surprise="x"))
