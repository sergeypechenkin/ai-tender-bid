from src.ingestion.extract import Block, markdown_table
from src.ingestion.valve_inventory import discover_requested_valves
from src.shared.schemas import FileRole, PackageFile


def source(
    key: str,
    *,
    name: str | None = None,
    doc_type: str | None = None,
    revision: str | None = None,
    superseded: bool = False,
    duplicate_of: str | None = None,
    role: FileRole = FileRole.SOURCE,
) -> PackageFile:
    return PackageFile(
        id=key,
        name=name or f"{key}.pdf",
        sha256=duplicate_of or key,
        mime_type="application/pdf",
        doc_type=doc_type,
        document_number="RFQ-001" if revision else None,
        revision=revision,
        revision_flags=["superseded"] if superseded else [],
        duplicate_of=duplicate_of,
        role=role,
    )


def test_prepared_rfq_order_and_native_row_order_define_first_seen_slots() -> None:
    schedule = source("schedule", name="z-request.docx", revision="B")
    amendment = source("amendment", name="a-amendment.pdf", revision="C")
    prior = source("prior", name="v-prior.pdf", revision="A", superseded=True)
    duplicate = source("copy", duplicate_of="schedule")
    datasheet = source("datasheet", doc_type="datasheet")
    drawing = source("drawing", doc_type="drawing")
    table = markdown_table(
        [
            ["Equipment Tag", "Type", "Scope", "Set pressure"],
            ["psv-200", "Relief valve", "Required", "10 bar"],
            ["PSV-100", "Relief valve", "Required", "10 bar"],
            ["PSV-500", "Relief valve", "Reference only", "10 bar"],
            ["PSV-600", "Relief valve", "Out of scope", "10 bar"],
        ]
    )
    blocks = {
        schedule.id: [
            Block(
                "# Requested valves", "native", locator="paragraph 1", section="Requested valves"
            ),
            Block(table, "native", locator="table 1", section="Requested valves"),
        ],
        amendment.id: [
            Block("Please quote PSV-200.", "layout", page=10),
            Block("Please quote PSV-100.", "layout", page=2),
        ],
        prior.id: [Block("Please quote PSV-100 and PSV-200.", "layout", page=1)],
        datasheet.id: [Block("Valve tag: PSV-200", "layout", page=1)],
        drawing.id: [Block("Installed PSV-700 shown on drawing.", "layout", page=1)],
    }
    files = [amendment, datasheet, schedule, duplicate, drawing, prior]
    order = ["prior", "schedule", "amendment", "copy", "datasheet", "drawing"]
    inventory = discover_requested_valves(files, blocks, source_order=order)

    assert inventory == discover_requested_valves(
        files[::-1], dict(reversed(list(blocks.items()))), source_order=order
    )
    assert [item.item_id for item in inventory.items] == ["psv-200", "psv-100"]
    assert [item.equipment_tag for item in inventory.items] == ["psv-200", "PSV-100"]
    first = inventory.items[0].evidence[0]
    assert (first.file_id, first.source_document, first.page, first.locator, first.revision) == (
        schedule.id,
        schedule.name,
        None,
        "table 1",
        "B",
    )
    assert first.quote == "| psv-200 | Relief valve | Required | 10 bar |"
    assert first.table_header is not None
    assert first.table_header.quote == "| Equipment Tag | Type | Scope | Set pressure |"
    assert [(e.file_id, e.page, e.revision) for e in inventory.items[0].evidence] == [
        (schedule.id, None, "B"),
        (amendment.id, 10, "C"),
        (prior.id, 1, "A"),
    ]
    assert inventory.issues == ()

    fallback = discover_requested_valves(files, blocks)
    assert fallback == discover_requested_valves(files[::-1], blocks)
    assert [item.equipment_tag for item in fallback.items] == ["PSV-100", "PSV-200"]
    assert [item.evidence[0].page for item in fallback.items] == [2, 10]


def test_scope_uncertainty_and_revision_conflicts_do_not_get_slots() -> None:
    current = source("current", revision="B")
    prior = source("prior", revision="A", superseded=True)
    competing = source("competing", revision="C")
    inventory = discover_requested_valves(
        [current, prior, competing],
        {
            current.id: [
                Block(
                    "# Requested valves\n"
                    "- PSV-001\n"
                    "Valve tag: [TBD]\n"
                    "Valve tag: PSV-030 / PSV-031\n"
                    "# Reference only\n"
                    "- PSV-090\n"
                    "# Datasheet notes\n"
                    "Valve tag: PSV-050\n"
                    "Do not quote PSV-060.",
                    "layout",
                    page=4,
                ),
                Block("Please quote another relief valve; tag [TBD].", "layout", page=5),
            ],
            prior.id: [
                Block("Please quote PSV-010 and PSV-001.", "layout", page=1),
                Block("Please quote PSV-060.", "layout", page=2),
            ],
            competing.id: [Block("PSV-001 is out of scope.", "layout", page=7)],
        },
        source_order=["prior", "current", "competing"],
    )

    assert inventory.items == ()
    conflict = next(issue for issue in inventory.issues if issue.code == "conflicting_inclusion")
    assert conflict.equipment_tag == "PSV-001"
    assert [(e.revision, e.page, e.quote) for e in conflict.evidence] == [
        ("B", 4, "- PSV-001"),
        ("C", 7, "PSV-001 is out of scope."),
    ]
    assert conflict.evidence[0].scope is not None
    assert conflict.evidence[0].scope.quote == "# Requested valves"
    unresolved = [issue for issue in inventory.issues if issue.code == "unresolved_identity"]
    assert [issue.evidence[0].quote for issue in unresolved] == [
        "Valve tag: [TBD]",
        "Valve tag: PSV-030 / PSV-031",
        "Please quote another relief valve; tag [TBD].",
    ]
    assert {
        issue.equipment_tag for issue in inventory.issues if issue.code == "ambiguous_inclusion"
    } == {
        "PSV-010",
        "PSV-050",
    }


def test_html_rows_and_scope_heading_have_separate_grounded_locations() -> None:
    rfq = source("rfq")
    row = "<tr>\n<td>10-X-01A</td><td>Relief valve</td>\n</tr>"
    table = f"""
    <table><tbody>
      <tr><th>Equipment Tag No.</th><th>Type</th></tr>
      {row}
    </tbody></table>
    """
    inventory = discover_requested_valves(
        [rfq],
        {rfq.id: [Block(table, "layout", page=2), Block("# Requested valves", "layout", page=1)]},
    )
    (item,) = inventory.items
    assert item.item_id == "10-x-01a"
    assert item.equipment_tag == "10-X-01A"
    (evidence,) = item.evidence
    assert (evidence.page, evidence.quote) == (2, row)
    assert evidence.scope is not None
    assert (evidence.scope.page, evidence.scope.quote) == (1, "# Requested valves")
    assert inventory.issues == ()


def test_template_copies_and_unlocated_text_cannot_introduce_tags() -> None:
    copy = source("copy")
    template = source("template", duplicate_of=copy.id, role=FileRole.TEMPLATE_TO_FILL)
    unreadable = source("unreadable")
    unlocated = source("unlocated")
    inventory = discover_requested_valves(
        [copy, template, unreadable, unlocated],
        {
            copy.id: [Block("Please quote PSV-100.", "layout", page=1)],
            unlocated.id: [Block("Please quote PSV-200.", "native")],
        },
    )
    assert inventory.items == ()
    assert [(issue.code, issue.file_id) for issue in inventory.issues] == [
        ("source_unavailable", unlocated.id),
        ("source_unavailable", unreadable.id),
    ]


def test_reference_sections_and_unaligned_tables_never_establish_scope() -> None:
    rfq = source("rfq")
    inventory = discover_requested_valves(
        [rfq],
        {
            rfq.id: [
                Block(
                    "# Reference only\n"
                    "## Example quotation\n"
                    "Please quote PSV-400.\n"
                    "# RFQ\n"
                    "Please quote PSV-500 or PSV-600.\n"
                    "Please quote PSV-700/701.\n"
                    "# Requested valves\n"
                    "<table><tr><th rowspan='2'>Tag</th><th>Scope</th></tr>"
                    "<tr><td>Required</td></tr>"
                    "<tr><td>PSV-800</td><td>Required</td></tr></table>\n"
                    "# Please quote PSV-910\n"
                    "PSV-920 description follows.\n"
                    "PSV-930 is installed upstream.",
                    "layout",
                    page=3,
                ),
            ],
        },
    )
    assert [item.equipment_tag for item in inventory.items] == ["PSV-910"]
    assert {issue.equipment_tag for issue in inventory.issues if issue.equipment_tag} == {
        "PSV-500",
        "PSV-600",
        "PSV-800",
        "PSV-920",
    }
    (unresolved,) = [issue for issue in inventory.issues if issue.code == "unresolved_identity"]
    assert unresolved.evidence[0].quote == "Please quote PSV-700/701."


def test_csv_schedule_keeps_tag_and_scope_column_evidence_across_prepared_blocks() -> None:
    schedule = source("schedule", name="schedule.csv").model_copy(update={"mime_type": "text/csv"})
    inventory = discover_requested_valves(
        [schedule],
        {
            schedule.id: [
                Block(
                    'Equipment Tag,Quote?,Description\nAB-020,Yes,"Relief valve, spring loaded"',
                    "native",
                    locator="lines 1-2",
                ),
                Block(
                    "AB-010,Yes,Relief valve\nAB-030,No,Relief valve",
                    "native",
                    locator="lines 3-4",
                ),
            ],
        },
    )
    assert [item.equipment_tag for item in inventory.items] == ["AB-020", "AB-010"]
    later = inventory.items[1].evidence[0]
    assert later.quote == "AB-010,Yes,Relief valve"
    assert later.locator == "lines 3-4"
    assert later.table_header is not None
    assert later.table_header.locator == "lines 1-2"
    assert inventory.issues == ()


def _datasheet_table(tag: str) -> str:
    return markdown_table(
        [
            ["Row", "Description", "Unit", "Value"],
            ["1", "TAG NUMBER", "", tag],
            ["15", "DESIGN PRESSURE", "bar", "8"],
            ["16", "NOTE", "", "Sample text: Please quote 70-RV-990."],
        ]
    )


def test_valve_datasheet_introduces_primary_tags_in_prepared_page_order() -> None:
    datasheet = source("datasheet", doc_type="datasheet", revision="A")
    html_row = "<tr><td>1</td><td>Tag Number</td><td></td><td>70-rv-247</td></tr>"
    blocks = [
        Block(_datasheet_table("70-RV-142"), "layout", page=2),
        Block(
            "<table><tr><th>Row</th><th>Description</th><th>Unit</th><th>Value</th></tr>"
            f"{html_row}</table>",
            "layout",
            page=3,
        ),
        Block("# Relief Valve Datasheet", "layout", page=1),
    ]
    inventory = discover_requested_valves([datasheet], {datasheet.id: blocks})

    assert [item.equipment_tag for item in inventory.items] == ["70-RV-142", "70-rv-247"]
    assert [item.item_id for item in inventory.items] == ["70-rv-142", "70-rv-247"]
    first = inventory.items[0].evidence[0]
    assert (first.page, first.quote, first.revision) == (
        2,
        "| 1 | TAG NUMBER |  | 70-RV-142 |",
        "A",
    )
    assert first.table_header is not None
    assert first.table_header.quote == "| Row | Description | Unit | Value |"
    assert first.scope is not None
    assert (first.scope.page, first.scope.quote) == (1, "# Relief Valve Datasheet")
    assert inventory.items[1].evidence[0].quote == html_row
    assert inventory.issues == ()


def test_datasheet_qualification_does_not_promote_reference_or_ambiguous_tags() -> None:
    reference = source("reference", doc_type="datasheet").model_copy(
        update={"revision_status": "for_information"}
    )
    excluded = source("excluded", doc_type="datasheet")
    old = source("old", doc_type="datasheet", revision="A", superseded=True)
    generic = source("generic", doc_type="datasheet")
    unclear = source("unclear", doc_type="datasheet")
    reference_footer = source("reference-footer", doc_type="datasheet")
    competing = source("competing", doc_type="datasheet")
    inventory = discover_requested_valves(
        [reference, excluded, old, generic, unclear, reference_footer, competing],
        {
            reference.id: [
                Block(
                    "# Relief Valve Datasheet\n" + _datasheet_table("80-RV-110"), "layout", page=1
                )
            ],
            excluded.id: [
                Block(
                    "# Out of scope\n## Relief Valve Datasheet\n" + _datasheet_table("80-RV-120"),
                    "layout",
                    page=1,
                ),
            ],
            old.id: [
                Block(
                    "# Relief Valve Datasheet\n" + _datasheet_table("80-RV-130"), "layout", page=1
                )
            ],
            generic.id: [
                Block("# Equipment Datasheet\n" + _datasheet_table("80-RV-140"), "layout", page=1)
            ],
            unclear.id: [
                Block(
                    "# Relief Valve Datasheet\n" + _datasheet_table("80-RV-150 / 80-RV-160"),
                    "layout",
                    page=1,
                )
            ],
            reference_footer.id: [
                Block(
                    "# Relief Valve Datasheet\n" + _datasheet_table("80-RV-170"),
                    "layout",
                    page=1,
                ),
                Block("This datasheet is for reference only.", "layout", page=2),
            ],
            competing.id: [
                Block(
                    "# Relief Valve Datasheet\n"
                    + _datasheet_table("80-RV-180")
                    + "\n| 2 | TAG NUMBER | | 80-RV-190 |",
                    "layout",
                    page=1,
                )
            ],
        },
    )
    assert inventory.items == ()
    assert any(
        issue.code == "unresolved_identity" and "80-RV-150 / 80-RV-160" in issue.evidence[0].quote
        for issue in inventory.issues
    )
    assert (
        sum(
            issue.code == "unresolved_identity" and issue.evidence[0].file_id == competing.id
            for issue in inventory.issues
        )
        == 2
    )
