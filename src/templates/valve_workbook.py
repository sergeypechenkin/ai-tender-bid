"""Bind existing numbered valve slots to an ordered, grounded inventory."""

from collections import Counter
from dataclasses import dataclass

from pydantic import Field

from src.shared.schemas import ContractModel, ItemSource
from src.templates.xlsx_parser import ParsedXlsxTemplate


class WorkbookValve(ContractModel):
    item_id: str
    equipment_tag: str
    source: ItemSource


class WorkbookInventoryIssue(ContractModel):
    code: str
    equipment_tag: str | None = None
    source_document: str | None = None
    page: int | None = None
    locator: str | None = None


class WorkbookDatasheetPage(ContractModel):
    file_id: str
    page: int
    equipment_tag: str
    tag_quote: str
    rows: list[str]


class WorkbookInventory(ContractModel):
    items: list[WorkbookValve]
    issues: list[WorkbookInventoryIssue] = Field(default_factory=list)
    datasheet_pages: list[WorkbookDatasheetPage] = Field(default_factory=list)


@dataclass(frozen=True)
class SlotProvenance:
    location: str
    label: str
    valve: WorkbookValve | None = None
    note: str | None = None
    issue: str | None = None


@dataclass(frozen=True)
class ValveBindings:
    slots: dict[str, WorkbookValve]
    provenance: list[SlotProvenance]


def bind_valves(parsed: ParsedXlsxTemplate, inventory: WorkbookInventory) -> ValveBindings:
    slots = parsed.valve_slots
    if not slots:
        raise ValueError("No numbered valve slots to bind")
    items = inventory.items
    if len({item.item_id for item in items}) != len(items) or len(
        {item.equipment_tag.casefold() for item in items}
    ) != len(items):
        raise ValueError("Valve inventory contains duplicate identities")

    assigned: dict[str, WorkbookValve] = {}
    provenance: list[SlotProvenance] = []
    count = Counter((slot.grid, slot.number) for slot in slots)
    grid_limits: dict[str, int] = {}
    bound: set[tuple[str, int]] = set()
    for slot in slots:
        grid_limits[slot.grid] = max(grid_limits.get(slot.grid, 0), slot.number)
        valve = items[slot.number - 1] if slot.number <= len(items) else None
        if not slot.usable or count[slot.grid, slot.number] > 1:
            issue = "Ambiguous numbered slot; no values written"
        elif slot.explicit_tags and (
            valve is None
            or {tag.casefold() for tag in slot.explicit_tags} != {valve.equipment_tag.casefold()}
        ):
            tags = ", ".join(dict.fromkeys(slot.explicit_tags))
            issue = f"Template identity ({tags}) disagrees with the RFQ order; slot not filled"
        else:
            issue = None

        if issue:
            provenance.append(SlotProvenance(slot.location, slot.label, valve, issue=issue))
        elif valve is None:
            provenance.append(SlotProvenance(slot.location, slot.label, note="Unused valve slot"))
        else:
            assigned[slot.key] = valve
            bound.add((slot.grid, slot.number))
            provenance.append(
                SlotProvenance(slot.location, slot.label, valve, note="Bound to requested valve")
            )

    for grid, limit in grid_limits.items():
        for number, valve in enumerate(items, 1):
            if (grid, number) not in bound:
                issue = (
                    "Unassigned: requested valve exceeds this grid's numbered slots"
                    if number > limit
                    else "Unassigned: no unambiguous matching slot in this grid"
                )
                provenance.append(SlotProvenance(grid, f"Valve {number}", valve, issue=issue))
    if not items:
        provenance.append(SlotProvenance("", "", issue="No requested valves could be established"))
    return ValveBindings(assigned, provenance)
