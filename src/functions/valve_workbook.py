"""Processing adapters for the numbered-slot requirements worksheet."""

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from importlib import import_module
from typing import Protocol

from src.extraction.fields import FieldGroup, FieldKey, build_groups, schema_keys
from src.extraction.roles import is_manufacturer_signature
from src.ingestion.extract import Block, output_path
from src.ingestion.index import IndexOutputs, blocks_from_output
from src.response.answers import needs_decision
from src.shared.config import Settings
from src.shared.schemas import FieldValue, ItemSource, LineItem, PackageFile, Status
from src.templates.valve_workbook import (
    ValveBindings,
    WorkbookInventory,
    WorkbookInventoryIssue,
    WorkbookValve,
)
from src.templates.xlsx_parser import ParsedXlsxTemplate

_NON_TECHNICAL = re.compile(
    r"\b(?:sku|commercial|bid bond|payment terms|incoterms|delivery (?:time|schedule)"
    r"|lead time|warrant(?:y|ies)|manufacturer model)\b",
    re.I,
)


class _Evidence(Protocol):
    @property
    def source_document(self) -> str: ...
    @property
    def page(self) -> int | None: ...
    @property
    def locator(self) -> str | None: ...
    @property
    def quote(self) -> str: ...
    @property
    def revision(self) -> str | None: ...


class _RequestedValve(Protocol):
    @property
    def item_id(self) -> str: ...
    @property
    def equipment_tag(self) -> str: ...
    @property
    def evidence(self) -> Sequence[_Evidence]: ...


class _InventoryIssue(Protocol):
    @property
    def code(self) -> str: ...
    @property
    def equipment_tag(self) -> str | None: ...
    @property
    def evidence(self) -> Sequence[_Evidence]: ...
    @property
    def file_id(self) -> str | None: ...


class _Inventory(Protocol):
    @property
    def items(self) -> Sequence[_RequestedValve]: ...
    @property
    def issues(self) -> Sequence[_InventoryIssue]: ...


def discover_inventory(
    files: Sequence[PackageFile], blocks: Mapping[str, Sequence[Block]]
) -> _Inventory:
    # #137 provides this dependency; resolve it only for numbered valve workbooks.
    discover: Callable[[Sequence[PackageFile], Mapping[str, Sequence[Block]]], _Inventory] = (
        import_module("src.ingestion.valve_inventory").discover_requested_valves
    )
    return discover(files, blocks)


async def load_inventory(
    package_id: str, files: Sequence[PackageFile], store: IndexOutputs, settings: Settings
) -> WorkbookInventory:
    blocks: dict[str, Sequence[Block]] = {}
    issues: list[WorkbookInventoryIssue] = []
    for file in files:
        raw = await store.read(output_path(settings, package_id, file.id))
        if raw is not None:
            extracted, complete = blocks_from_output(raw, package_id, file)
            blocks[file.id] = extracted
            if not complete:
                issues.append(
                    WorkbookInventoryIssue(
                        code="source_extraction_incomplete", source_document=file.name
                    )
                )
    inventory = discover_inventory(files, blocks)
    names = {file.id: file.name for file in files}
    for finding in inventory.issues:
        sources: list[tuple[str | None, int | None, str | None]] = list(
            dict.fromkeys((ev.source_document, ev.page, ev.locator) for ev in finding.evidence)
        )
        if not sources:
            sources.append((names.get(finding.file_id or ""), None, None))
        issues.extend(
            WorkbookInventoryIssue(
                code=finding.code,
                equipment_tag=finding.equipment_tag,
                source_document=document,
                page=page,
                locator=locator,
            )
            for document, page, locator in sources
        )
    items = []
    for valve in inventory.items:
        source = valve.evidence[0]
        if not source.quote or not (source.page is not None or source.locator):
            raise ValueError("Requested valve has no located evidence")
        items.append(
            WorkbookValve(
                item_id=valve.item_id,
                equipment_tag=valve.equipment_tag,
                source=ItemSource(
                    source_document=source.source_document,
                    page=source.page,
                    locator=source.locator,
                    quote=source.quote,
                    revision=source.revision,
                ),
            )
        )
    return WorkbookInventory(items=items, issues=issues)


def applicable_keys(parsed: ParsedXlsxTemplate, bindings: ValveBindings) -> set[FieldKey]:
    sections = {s.section_id: s.title for s in parsed.schema.sections}
    return {
        (field.field_id, key)
        for field in parsed.schema.fields
        if field.per_line_item
        and not needs_decision(field)
        and not is_manufacturer_signature(field, sections.get(field.section_id or ""))
        and not any(
            _NON_TECHNICAL.search(text)
            for text in (field.label, *field.synonyms, sections.get(field.section_id or "", ""))
        )
        for key in parsed.slots.get(field.field_id, {})
        if key in bindings.slots
    }


def valve_groups(
    parsed: ParsedXlsxTemplate, bindings: ValveBindings, markers: Mapping[FieldKey, str]
) -> list[FieldGroup]:
    wanted = applicable_keys(parsed, bindings) - markers.keys()
    return build_groups(parsed.schema, set(schema_keys(parsed.schema)) - wanted)


def source_group(
    group: FieldGroup, bindings: ValveBindings, inventory: WorkbookInventory
) -> FieldGroup:
    if group.line_item is None:
        raise ValueError("A valve field group has no slot")
    tag = bindings.slots[group.line_item.key].equipment_tag
    return replace(
        group,
        line_item=LineItem(key=tag, label=tag),
        peers=tuple(valve.equipment_tag for valve in inventory.items),
        grid_title=None,
    )


def valve_values(
    values: Sequence[FieldValue], source: FieldGroup, target: FieldGroup
) -> list[FieldValue]:
    """Keep only evidence-backed requirements and diagnostic states for requested fields."""
    allowed = {source.key(definition) for definition in source.fields}
    if target.line_item is None:
        raise ValueError("A valve field group has no slot")
    found: dict[str, FieldValue] = {}
    for value in values:
        if (value.field_id, value.line_item_key) not in allowed or value.field_id in found:
            raise ValueError("Unexpected valve extraction result")
        verified = (
            value.quote_verified
            and value.quote
            and value.source_document
            and (value.page is not None or value.locator)
        )
        if (
            value.status in (Status.EXTRACTED, Status.VTA, Status.VTC) and verified
        ) or value.status in (Status.NOT_SPECIFIED, Status.CONFLICT):
            found[value.field_id] = value.model_copy(
                update={
                    "line_item_key": target.line_item.key,
                    "value": None
                    if value.status in (Status.NOT_SPECIFIED, Status.CONFLICT)
                    else value.value,
                    "catalog_reference": None,
                    "profile_reference": None,
                }
            )
        else:
            found[value.field_id] = FieldValue(
                field_id=value.field_id,
                line_item_key=target.line_item.key,
                status=Status.NOT_SPECIFIED,
                notes="Result omitted: not a verified Contractor requirement.",
                rejected_reasons=value.rejected_reasons,
            )
    if found.keys() != {field.field_id for field in target.fields}:
        raise ValueError("Valve extraction omitted a required field result")
    return [found[field.field_id] for field in target.fields]
