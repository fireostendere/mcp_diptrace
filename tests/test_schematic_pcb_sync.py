from __future__ import annotations

import math
import shutil
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from diptrace_mcp.config import Settings
from diptrace_mcp.errors import EditError, LockedObjectError
from diptrace_mcp.operations import SyncSchematicToPcbOperation
from diptrace_mcp.scaffolding import build_pcb_document
from diptrace_mcp.semantic_compiler import (
    _append_sync_component_markings,
    _normalize_sync_pattern_for_pcb_cache,
    _sync_pattern_pad_ids,
    apply_semantic_operations,
)
from diptrace_mcp.service import DipTraceService
from diptrace_mcp.synchronization import ComponentSyncMapping, SyncPlacement, build_sync_plan
from diptrace_mcp.xml_document import DipTraceDocument

FIXTURES = Path(__file__).parent / "fixtures"
MAX_BYTES = 10_000_000


def _load(name: str) -> DipTraceDocument:
    return DipTraceDocument.load(FIXTURES / name, MAX_BYTES)


def _mapping() -> list[ComponentSyncMapping]:
    return [
        ComponentSyncMapping(
            refdes="R1", pattern_style="PatType0",
            pin_map=[
                {"part_id": "0", "pin": 0, "pad_number": "1"},
                {"part_id": "0", "pin": 1, "pad_number": "2"},
            ],
        ),
        ComponentSyncMapping(
            refdes="U1",
            pattern_style="PatType1",
            pin_map=[
                {"part_id": "1", "pin": 0, "pad_number": "1"},
                {"part_id": "2", "pin": 0, "pad_number": "2"},
            ],
        ),
    ]


def test_sync_compiler_rejects_entity_in_pattern_xml_even_if_model_is_bypassed() -> None:
    pcb = DipTraceDocument.from_bytes(Path("board.dip"), build_pcb_document())
    operation = SyncSchematicToPcbOperation.model_construct(
        schematic_sha256="0" * 64,
        components=[],
        pattern_xml=[
            '<!DOCTYPE Pattern [<!ENTITY x "boom">]>'
            '<Pattern PatternStyle="unsafe">&x;</Pattern>'
        ],
    )

    with pytest.raises(
        EditError,
        match="DTD and ENTITY declarations are forbidden in pattern definitions",
    ):
        apply_semantic_operations(pcb, [operation])


def test_sync_populates_empty_pcb_and_copies_patterns() -> None:
    schematic = _load("schematic.xml")
    pcb = DipTraceDocument.from_bytes(Path("board.dip"), build_pcb_document())
    plan = build_sync_plan(
        schematic,
        pcb,
        mappings=_mapping(),
        pattern_documents=[_load("pattern_library.xml")],
    )
    result = apply_semantic_operations(pcb, [plan.operation])
    root = ET.fromstring(result.raw_bytes)
    components = root.findall("./Board/Components/Component")
    assert [item.findtext("./RefDes") for item in components] == ["R1", "U1"]
    assert [item.get("PatternStyle") for item in components] == ["PatType0", "PatType1"]
    embedded_patterns = root.findall(
        "./Library[@Type='DipTrace-ComponentLibrary']/"
        "Library[@Type='DipTrace-PatternLibrary']/Patterns/Pattern"
    )
    assert [item.get("PatternStyle") for item in embedded_patterns] == [
        "PatType0",
        "PatType1",
    ]
    assert [item.get("Id") for item in embedded_patterns] == ["0", "1"]
    assert all(item.get("LockTypeChange") == "N" for item in embedded_patterns)
    assert all(item.get("Float1") == "0" for item in embedded_patterns)
    assert all(item.get("Float2") == "0" for item in embedded_patterns)
    assert all(item.get("Float3") == "0" for item in embedded_patterns)
    assert all(item.get("Int1") == "0" for item in embedded_patterns)
    assert all(item.get("Int2") == "0" for item in embedded_patterns)
    assert {
        item.get("Name")
        for item in root.findall(
            "./Library[@Type='DipTrace-ComponentLibrary']/"
            "Library[@Type='DipTrace-PatternLibrary']/PadStyles/PadStyle"
        )
    } == {"SMD_0603", "THT_1MM"}
    outer_library = root.find("./Library[@Type='DipTrace-ComponentLibrary']")
    assert outer_library is not None
    assert outer_library.get("Version") is None
    pattern_library = outer_library.find("./Library[@Type='DipTrace-PatternLibrary']")
    assert pattern_library is not None
    assert pattern_library.get("Version") is None
    assert root.find("./Library[@Type='DipTrace-PatternLibrary']") is None
    nets = {
        net.findtext("./Name"): {
            (item.get("Comp"), item.get("Pad"))
            for item in net.findall("./Pads/Item")
        }
        for net in root.findall("./Board/Nets/Net")
    }
    assert nets == {
        "VCC": {("0", "1"), ("1", "1")},
        "SIGNAL": {("0", "2"), ("1", "2")},
    }
    assert {
        (component.get("Id"), pad.get("Id")): (
            pad.get("NetId"),
            pad.get("InternalConnection"),
        )
        for component in components
        for pad in component.findall("./Pads/Pad")
    } == {
        ("0", "1"): ("0", "-1"),
        ("0", "2"): ("1", "-1"),
        ("1", "1"): ("0", "-1"),
        ("1", "2"): ("1", "-1"),
    }
    ratlines = root.findall("./Board/Ratlines/Ratline")
    assert len(ratlines) == 2
    assert {
        (item.get("Comp1"), item.get("Pad1"), item.get("Comp2"), item.get("Pad2"))
        for item in ratlines
    } == {
        ("0", "1", "1", "1"),
        ("0", "2", "1", "2"),
    }
    assert all(item.get("Hidden") == "N" for item in ratlines)
    assert all(
        item.get(axis) is not None
        for item in ratlines
        for axis in ("X1", "Y1", "X2", "Y2")
    )
    assert [net.get("HiddenId") for net in root.findall("./Board/Nets/Net")] == [
        "0",
        "1",
    ]
    for component in components:
        assert component.get("MarkingFontSize") == "10"
        assert component.get("MarkingFontSizeFloat") == "10"
        assert component.get("GridAlign") == "Pad"
        refdes_silk = component.find("./RefDesMarking/Silk")
        name_silk = component.find("./NameMarking/Silk")
        value_silk = component.find("./ValueMarking/Silk")
        assert refdes_silk is not None and refdes_silk.get("Align") == "Position"
        assert name_silk is not None and name_silk.get("Align") == "Position"
        assert value_silk is not None and value_silk.get("Align") == "Position"


def test_sync_emits_native_pad_ids_ratline_mode_and_marking_positions() -> None:
    schematic = _load("schematic.xml")
    pcb = DipTraceDocument.from_bytes(Path("board.dip"), build_pcb_document())
    plan = build_sync_plan(
        schematic,
        pcb,
        mappings=_mapping(),
        pattern_documents=[_load("pattern_library.xml")],
    )
    result = apply_semantic_operations(pcb, [plan.operation])
    root = ET.fromstring(result.raw_bytes)
    patterns = {
        pattern.get("PatternStyle"): pattern
        for pattern in root.findall(
            "./Library[@Type='DipTrace-ComponentLibrary']/"
            "Library[@Type='DipTrace-PatternLibrary']/Patterns/Pattern"
        )
    }
    assert [pad.get("Id") for pad in patterns["PatType0"].findall("./Pads/Pad")] == [
        "1",
        "2",
    ]
    assert [pad.get("Id") for pad in patterns["PatType1"].findall("./Pads/Pad")] == [
        "1",
        "2",
    ]
    components = root.findall("./Board/Components/Component")
    assert [
        [pad.get("Id") for pad in component.findall("./Pads/Pad")]
        for component in components
    ] == [["1", "2"], ["1", "2"]]
    assert all(
        pad.get("Number") is None
        for component in components
        for pad in component.findall("./Pads/Pad")
    )
    assert {net.get("RouteMode") for net in root.findall("./Board/Nets/Net")} == {
        "Ratlines"
    }
    board = root.find("./Board")
    assert board is not None
    child_tags = [child.tag for child in board]
    assert child_tags.index("Ratlines") < child_tags.index("Nets")
    ratlines = root.findall("./Board/Ratlines/Ratline")
    assert len(ratlines) == 2
    assert [item.get("Id") for item in ratlines] == ["0", "1"]
    components_by_refdes = {
        component.findtext("./RefDes"): component for component in components
    }
    assert math.isclose(
        float(components_by_refdes["R1"].get("Angle", "0")),
        math.pi / 2.0,
        rel_tol=0.0,
        abs_tol=1e-9,
    )
    assert math.isclose(
        float(components_by_refdes["U1"].get("Angle", "0")),
        math.pi / 2.0,
        rel_tol=0.0,
        abs_tol=1e-9,
    )
    vcc = next(item for item in ratlines if item.get("Pad1") == "1")
    signal = next(item for item in ratlines if item.get("Pad1") == "2")
    pad2_center = (float(signal.get("X1", "0")), float(signal.get("Y1", "0")))
    start_point = (float(vcc.get("X1", "0")), float(vcc.get("Y1", "0")))
    end_point = (float(vcc.get("X2", "0")), float(vcc.get("Y2", "0")))
    dx = end_point[0] - start_point[0]
    dy = end_point[1] - start_point[1]
    projection = (
        (pad2_center[0] - start_point[0]) * dx
        + (pad2_center[1] - start_point[1]) * dy
    ) / (dx * dx + dy * dy)
    projection = min(1.0, max(0.0, projection))
    nearest = (
        start_point[0] + projection * dx,
        start_point[1] + projection * dy,
    )
    assert math.hypot(
        pad2_center[0] - nearest[0], pad2_center[1] - nearest[1]
    ) > 0.475

    for component in components:
        refdes = component.find("./RefDesMarking/Silk")
        name = component.find("./NameMarking/Silk")
        value = component.find("./ValueMarking/Silk")
        assert refdes is not None and refdes.get("Align") == "Position"
        assert name is not None and name.get("Align") == "Position"
        assert value is not None and value.get("Align") == "Position"
        assert float(refdes.get("Y", "0")) < 0
        assert float(name.get("Y", "0")) > 0
        assert float(value.get("Y", "0")) > float(name.get("Y", "0"))
        for tag in ("PatternMarking", "ManufacturerMarking", "DatasheetMarking"):
            extra = component.find(f"./{tag}/Silk")
            assert extra is not None and extra.get("Show") == "Hide"


def test_sync_normalizes_legacy_model3d_filename_for_current_diptrace() -> None:
    schematic = _load("schematic.xml")
    pcb = DipTraceDocument.from_bytes(Path("board.dip"), build_pcb_document())
    plan = build_sync_plan(
        schematic,
        pcb,
        mappings=_mapping(),
        pattern_documents=[_load("pattern_library.xml")],
    )
    result = apply_semantic_operations(pcb, [plan.operation])
    root = ET.fromstring(result.raw_bytes)
    pattern = root.find(
        "./Library[@Type='DipTrace-ComponentLibrary']/"
        "Library[@Type='DipTrace-PatternLibrary']/Patterns/"
        "Pattern[@PatternStyle='PatType1']"
    )
    assert pattern is not None
    model = pattern.find("./Model3D")
    assert model is not None
    assert model.get("Type") == "File"
    assert model.get("Units") == result.document.units
    assert model.findtext("./Filename/Path") == "hdr_1x02.step"
    assert model.find("./Filename/Var") is not None



def test_sync_bootstraps_missing_embedded_libraries() -> None:
    schematic = _load("schematic.xml")
    root = ET.fromstring(build_pcb_document())
    for library in list(root.findall("./Library")):
        root.remove(library)
    pcb = DipTraceDocument.from_bytes(
        Path("board.dip"), ET.tostring(root, encoding="utf-8", xml_declaration=True)
    )
    plan = build_sync_plan(
        schematic,
        pcb,
        mappings=_mapping(),
        pattern_documents=[_load("pattern_library.xml")],
    )

    result = apply_semantic_operations(pcb, [plan.operation])
    result_root = ET.fromstring(result.raw_bytes)
    component_library = result_root.find("./Library[@Type='DipTrace-ComponentLibrary']")
    assert component_library is not None
    pattern_library = component_library.find("./Library[@Type='DipTrace-PatternLibrary']")
    assert pattern_library is not None
    assert pattern_library.find("./PadStyles") is not None
    assert [
        item.get("PatternStyle") for item in pattern_library.findall("./Patterns/Pattern")
    ] == ["PatType0", "PatType1"]


def test_sync_restores_missing_embedded_library_units() -> None:
    schematic = _load("schematic.xml")
    pcb = DipTraceDocument.from_bytes(Path("board.dip"), build_pcb_document())
    initial_plan = build_sync_plan(
        schematic,
        pcb,
        mappings=_mapping(),
        pattern_documents=[_load("pattern_library.xml")],
    )
    initial = apply_semantic_operations(pcb, [initial_plan.operation])
    root = ET.fromstring(initial.raw_bytes)
    component_library = root.find("./Library[@Type='DipTrace-ComponentLibrary']")
    assert component_library is not None
    pattern_library = component_library.find("./Library[@Type='DipTrace-PatternLibrary']")
    assert pattern_library is not None
    component_library.attrib.pop("Units", None)
    pattern_library.attrib.pop("Units", None)
    missing_units = DipTraceDocument.from_bytes(
        Path("board.dip"), ET.tostring(root, encoding="utf-8", xml_declaration=True)
    )
    repair_plan = build_sync_plan(
        schematic,
        missing_units,
        mappings=_mapping(),
        pattern_documents=[_load("pattern_library.xml")],
    )

    repaired = apply_semantic_operations(missing_units, [repair_plan.operation])
    repaired_root = ET.fromstring(repaired.raw_bytes)
    repaired_component_library = repaired_root.find(
        "./Library[@Type='DipTrace-ComponentLibrary']"
    )
    assert repaired_component_library is not None
    repaired_pattern_library = repaired_component_library.find(
        "./Library[@Type='DipTrace-PatternLibrary']"
    )
    assert repaired_pattern_library is not None
    assert repaired_component_library.get("Units") == missing_units.units
    assert repaired_pattern_library.get("Units") == missing_units.units


def test_sync_operation_is_idempotent() -> None:
    schematic = _load("schematic.xml")
    pcb = DipTraceDocument.from_bytes(Path("board.dip"), build_pcb_document())
    plan = build_sync_plan(
        schematic,
        pcb,
        mappings=_mapping(),
        pattern_documents=[_load("pattern_library.xml")],
    )
    first = apply_semantic_operations(pcb, [plan.operation])
    second_plan = build_sync_plan(
        schematic,
        first.document,
        mappings=_mapping(),
        pattern_documents=[_load("pattern_library.xml")],
    )
    second = apply_semantic_operations(first.document, [second_plan.operation])
    assert second.patch_count == 0
    assert second.raw_bytes == first.raw_bytes


def test_sync_without_ratlines_hides_derived_guides() -> None:
    schematic = _load("schematic.xml")
    pcb = DipTraceDocument.from_bytes(Path("board.dip"), build_pcb_document())
    plan = build_sync_plan(
        schematic,
        pcb,
        mappings=_mapping(),
        pattern_documents=[_load("pattern_library.xml")],
        create_ratlines=False,
    )

    result = apply_semantic_operations(pcb, [plan.operation])
    root = ET.fromstring(result.raw_bytes)
    assert root.find("./Board/Ratlines") is None
    assert {
        net.get("HideRatlines") for net in root.findall("./Board/Nets/Net")
    } == {"Y"}


def _synced_pcb_with_extras(*, locked_extra: bool = False) -> DipTraceDocument:
    schematic = _load("schematic.xml")
    empty = DipTraceDocument.from_bytes(Path("board.dip"), build_pcb_document())
    additive_plan = build_sync_plan(
        schematic,
        empty,
        mappings=_mapping(),
        pattern_documents=[_load("pattern_library.xml")],
    )
    synced = apply_semantic_operations(empty, [additive_plan.operation]).document
    root = ET.fromstring(synced.raw_bytes)
    components = root.find("./Board/Components")
    assert components is not None
    extra = ET.SubElement(
        components,
        "Component",
        {
            "Id": "2",
            "UpdateId": "102",
            "PatternStyle": "PatType0",
            "X": "30",
            "Y": "30",
            "Side": "Top",
            "Locked": "Y" if locked_extra else "N",
            "Selected": "N",
        },
    )
    ET.SubElement(extra, "RefDes").text = "X1"
    ET.SubElement(extra, "Name").text = "EXTRA"
    ET.SubElement(extra, "Value").text = "EXTRA"
    pads = ET.SubElement(extra, "Pads")
    ET.SubElement(pads, "Pad", {"Id": "0", "Number": "1"})

    vcc = root.find("./Board/Nets/Net[Name='VCC']")
    assert vcc is not None
    vcc_pads = vcc.find("./Pads")
    vcc_traces = vcc.find("./Traces")
    assert vcc_pads is not None and vcc_traces is not None
    ET.SubElement(vcc_pads, "Item", {"Comp": "2", "Pad": "0"})
    trace = ET.SubElement(vcc_traces, "Trace", {"Id": "0", "Locked": "N"})
    points = ET.SubElement(trace, "Points")
    ET.SubElement(points, "Point", {"X": "10", "Y": "10", "Layer": "0"})
    ET.SubElement(points, "Point", {"X": "30", "Y": "30", "Layer": "0"})

    nets = root.find("./Board/Nets")
    assert nets is not None
    extra_net = ET.SubElement(
        nets,
        "Net",
        {"Id": "2", "HiddenId": "2", "NetClass": "0", "Locked": "N"},
    )
    ET.SubElement(extra_net, "Name").text = "EXTRA"
    ET.SubElement(extra_net, "Pads")
    ET.SubElement(extra_net, "Traces")

    board = root.find("./Board")
    assert board is not None
    ratlines = root.find("./Board/Ratlines")
    if ratlines is None:
        ratlines = ET.SubElement(board, "Ratlines")
    ET.SubElement(
        ratlines,
        "Ratline",
        {
            "Id": "99",
            "Hidden": "N",
            "X1": "10",
            "Y1": "10",
            "X2": "30",
            "Y2": "30",
            "Comp1": "0",
            "Pad1": "0",
            "Comp2": "2",
            "Pad2": "0",
        },
    )
    return DipTraceDocument.from_bytes(
        Path("board.dip"), ET.tostring(root, encoding="utf-8", xml_declaration=True)
    )


def test_exact_sync_removes_unmatched_objects_and_changed_net_traces() -> None:
    schematic = _load("schematic.xml")
    pcb = _synced_pcb_with_extras()
    plan = build_sync_plan(
        schematic,
        pcb,
        mappings=_mapping(),
        pattern_documents=[_load("pattern_library.xml")],
        reconciliation_mode="exact",
    )

    first = apply_semantic_operations(pcb, [plan.operation])
    root = ET.fromstring(first.raw_bytes)
    assert {
        item.findtext("./RefDes")
        for item in root.findall("./Board/Components/Component")
    } == {"R1", "U1"}
    assert {
        item.findtext("./Name") for item in root.findall("./Board/Nets/Net")
    } == {"VCC", "SIGNAL"}
    assert root.findall("./Board/Nets/Net/Traces/Trace") == []
    assert len(root.findall("./Board/Ratlines/Ratline")) == 2

    second_plan = build_sync_plan(
        schematic,
        first.document,
        mappings=_mapping(),
        pattern_documents=[_load("pattern_library.xml")],
        reconciliation_mode="exact",
    )
    second = apply_semantic_operations(first.document, [second_plan.operation])
    assert second.patch_count == 0
    assert second.raw_bytes == first.raw_bytes


def test_exact_sync_rejects_locked_unmatched_component_by_default() -> None:
    schematic = _load("schematic.xml")
    pcb = _synced_pcb_with_extras(locked_extra=True)
    plan = build_sync_plan(
        schematic,
        pcb,
        mappings=_mapping(),
        pattern_documents=[_load("pattern_library.xml")],
        reconciliation_mode="exact",
    )

    with pytest.raises(LockedObjectError, match="allow_locked_reconciliation"):
        apply_semantic_operations(pcb, [plan.operation])


def test_sync_requires_explicit_mapping_for_connected_multi_part_pin() -> None:
    schematic = _load("schematic.xml")
    pcb = DipTraceDocument.from_bytes(Path("board.dip"), build_pcb_document())
    with pytest.raises(EditError, match="Pin-to-pad mapping"):
        build_sync_plan(
            schematic,
            pcb,
            mappings=[
                ComponentSyncMapping(refdes="R1", pattern_style="PatType0"),
                ComponentSyncMapping(refdes="U1", pattern_style="PatType1"),
            ],
            pattern_documents=[_load("pattern_library.xml")],
        )


def test_sync_service_produces_guarded_transaction_preview(tmp_path: Path) -> None:
    schematic_path = tmp_path / "schematic.dch"
    pcb_path = tmp_path / "board.dip"
    pattern_path = tmp_path / "patterns.lib"
    shutil.copy2(FIXTURES / "schematic.xml", schematic_path)
    shutil.copy2(FIXTURES / "pattern_library.xml", pattern_path)
    pcb_path.write_bytes(build_pcb_document())
    service = DipTraceService(
        Settings(
            workspace=tmp_path,
            allowed_roots=(tmp_path,),
            state_dir=tmp_path / ".state",
            max_document_bytes=MAX_BYTES,
        )
    )
    response = service.sync_schematic_to_pcb(
        str(schematic_path),
        str(pcb_path),
        component_mappings=[item.model_dump() for item in _mapping()],
        pattern_library_paths=[str(pattern_path)],
        dry_run=True,
    )
    assert response["ok"] is True
    assert response["written"] is False
    assert response["transaction"]["status"] == "validated"
    assert response["result"]["schematic_source"]["sha256"]
    assert response["preview"]["inline"] is False
    diff_uri = response["preview"]["artifacts"]["diff"]["resource_uri"]
    assert diff_uri.endswith("/diff")
    txid = response["transaction"]["txid"]
    assert "<Component" in service.transactions.diff_path(txid).read_text(encoding="utf-8")
    assert pcb_path.read_bytes() == build_pcb_document()



def test_sync_pattern_cache_normalization_edge_cases() -> None:
    missing_number = ET.fromstring(
        '<Pattern><Pads><Pad Id="0" /></Pads></Pattern>'
    )
    with pytest.raises(EditError, match="pattern pad has no Number"):
        _normalize_sync_pattern_for_pcb_cache(missing_number, units="mm")

    duplicate_number = ET.fromstring(
        '<Pattern><Pads>'
        '<Pad Id="0"><Number>1</Number></Pad>'
        '<Pad Id="1"><Number>1</Number></Pad>'
        '</Pads></Pattern>'
    )
    with pytest.raises(EditError, match="duplicate pad number"):
        _normalize_sync_pattern_for_pcb_cache(duplicate_number, units="mm")

    legacy = ET.fromstring(
        '<Pattern Height="not-a-number">'
        '<Pads><Pad Id="0"><Number>1</Number></Pad></Pads>'
        '<Shapes><Shape PadId="0" /></Shapes>'
        '<Model3D><Filename><Path>fixture.step</Path><Var /></Filename></Model3D>'
        '</Pattern>'
    )
    _normalize_sync_pattern_for_pcb_cache(legacy, units="mm")
    shape = legacy.find("./Shapes/Shape")
    assert shape is not None and shape.get("PadId") == "1"
    for tag in ("Rotate", "Offset", "Zoom"):
        transform = legacy.find(f"./Model3D/{tag}")
        assert transform is not None
        assert set(transform.attrib) == {"X", "Y", "Z"}

    component = ET.Element("Component")
    _append_sync_component_markings(component, legacy, units="mm")
    refdes = component.find("./RefDesMarking/Silk")
    assert refdes is not None
    assert float(refdes.get("Y", "0")) < 0

    incomplete = ET.fromstring(
        '<Pattern><Pads>'
        '<Pad Id="1" />'
        '<Pad Id="2"><Number>2</Number></Pad>'
        '</Pads></Pattern>'
    )
    assert _sync_pattern_pad_ids(incomplete) == {"2": "2"}

    duplicate_map = ET.fromstring(
        '<Pattern><Pads>'
        '<Pad Id="1"><Number>1</Number></Pad>'
        '<Pad Id="2"><Number>1</Number></Pad>'
        '</Pads></Pattern>'
    )
    with pytest.raises(EditError, match="duplicate pad number"):
        _sync_pattern_pad_ids(duplicate_map)



def test_sync_never_guesses_connected_single_part_pin_order() -> None:
    mappings = _mapping()
    mappings[0] = ComponentSyncMapping(refdes="R1", pattern_style="PatType0")
    pcb = DipTraceDocument.from_bytes(Path("board.dip"), build_pcb_document())
    with pytest.raises(EditError, match="Pin-to-pad mapping is required for R1"):
        build_sync_plan(
            _load("schematic.xml"), pcb, mappings=mappings,
            pattern_documents=[_load("pattern_library.xml")],
        )
    assert pcb.raw_bytes == build_pcb_document()



@pytest.mark.parametrize("attribute,value", [("NetId", "999"), ("NotConnected", "Y")])
def test_sync_rejects_contradictory_source_pin_state(attribute: str, value: str) -> None:
    source = _load("schematic.xml")
    root = ET.fromstring(source.raw_bytes)
    pin = root.find("./Schematic/Components/Part/Pins/Pin")
    assert pin is not None
    pin.set(attribute, value)
    schematic = DipTraceDocument.from_bytes(source.path, ET.tostring(root))
    pcb = DipTraceDocument.from_bytes(Path("board.dip"), build_pcb_document())
    with pytest.raises(EditError, match="contradicts net membership"):
        build_sync_plan(
            schematic, pcb, mappings=_mapping(),
            pattern_documents=[_load("pattern_library.xml")],
        )


def test_sync_rejects_duplicate_net_names() -> None:
    source = _load("schematic.xml")
    raw = source.raw_bytes.replace(b"<Name>SIGNAL</Name>", b"<Name>VCC</Name>")
    schematic = DipTraceDocument.from_bytes(source.path, raw)
    pcb = DipTraceDocument.from_bytes(Path("board.dip"), build_pcb_document())
    with pytest.raises(EditError, match="unique names"):
        build_sync_plan(
            schematic, pcb, mappings=_mapping(),
            pattern_documents=[_load("pattern_library.xml")],
        )


def _schematic_with_net_port() -> DipTraceDocument:
    source = _load("schematic.xml")
    root = ET.fromstring(source.raw_bytes)
    library = root.find("./Library")
    parts = root.find("./Schematic/Components")
    vcc_pins = root.find("./Schematic/Nets/Net[Name='VCC']/Pins")
    assert library is not None and parts is not None and vcc_pins is not None
    component = ET.SubElement(
        ET.SubElement(library, "Components"), "Component", {"ComponentStyle": "CompTypePort"}
    )
    ET.SubElement(component, "Part", {"Id": "0", "RefDes": "NetPort", "PartType": "Net Port"})
    port = ET.SubElement(
        parts,
        "Part",
        {"Id": "3", "ComponentStyle": "CompTypePort", "ComponentPart": "0", "PartNumber": "0"},
    )
    ET.SubElement(port, "RefDes").text = "NetPort1"
    ET.SubElement(ET.SubElement(port, "Pins"), "Pin", {"NetId": "0", "NotConnected": "N"})
    ET.SubElement(vcc_pins, "Item", {"Part": "3", "Pin": "0"})
    return DipTraceDocument.from_bytes(source.path, ET.tostring(root))


def test_sync_skips_native_net_ports() -> None:
    schematic = _schematic_with_net_port()
    pcb = DipTraceDocument.from_bytes(Path("board.dip"), build_pcb_document())
    plan = build_sync_plan(
        schematic, pcb, mappings=_mapping(),
        pattern_documents=[_load("pattern_library.xml")],
    )
    assert [item.refdes for item in plan.operation.components] == ["R1", "U1"]
    vcc = next(net for net in plan.operation.nets if net.name == "VCC")
    assert [(item.refdes, item.pad_number) for item in vcc.endpoints] == [("R1", "1"), ("U1", "1")]
    assert any("1 Net Port part(s)" in warning for warning in plan.warnings)

    with pytest.raises(EditError, match="Net Port parts are not physical"):
        build_sync_plan(
            schematic, pcb,
            mappings=[
                *_mapping(),
                ComponentSyncMapping(refdes="NetPort1", pattern_style="PatType0"),
            ],
            pattern_documents=[_load("pattern_library.xml")],
        )


def test_sync_keeps_existing_components_out_of_auto_placement() -> None:
    schematic = _load("schematic.xml")
    empty = DipTraceDocument.from_bytes(Path("board.dip"), build_pcb_document())
    patterns = [_load("pattern_library.xml")]
    first = build_sync_plan(schematic, empty, mappings=_mapping(), pattern_documents=patterns)
    populated = apply_semantic_operations(empty, [first.operation]).document
    xs = [float(point.get("X", "0")) for point in ET.fromstring(populated.raw_bytes).findall(
        "./Board/BoardOutline/Points/Point"
    )]
    # No free slot is left for auto-placement; placed components must not need one.
    crowded = SyncPlacement(origin_x=max(xs))
    plan = build_sync_plan(
        schematic, populated, mappings=_mapping(), pattern_documents=patterns, placement=crowded
    )
    placed = {
        item.findtext("./RefDes"): (item.get("X"), item.get("Y"))
        for item in ET.fromstring(populated.raw_bytes).findall("./Board/Components/Component")
    }
    assert {
        item.refdes: (f"{item.x:g}", f"{item.y:g}") for item in plan.operation.components
    } == {refdes: (f"{float(x):g}", f"{float(y):g}") for refdes, (x, y) in placed.items()}


def test_sync_joins_nets_through_hierarchy_blocks() -> None:
    """A block's pin and its connector in the block's sheet are one net; neither is a footprint."""
    source = _load("schematic.xml")
    root = ET.fromstring(source.raw_bytes)
    library = root.find("./Library")
    parts = root.find("./Schematic/Components")
    vcc = root.find("./Schematic/Nets/Net[Name='VCC']")
    signal = root.find("./Schematic/Nets/Net[Name='SIGNAL']")
    assert library is not None and parts is not None and vcc is not None and signal is not None
    components = ET.SubElement(library, "Components")
    block_lib = ET.SubElement(
        ET.SubElement(components, "Component", {"ComponentStyle": "CompTypeBlock"}),
        "Part", {"Id": "0", "RefDes": "Block", "PartType": "Hierarchy Block", "Int1": "1"},
    )
    ET.SubElement(ET.SubElement(block_lib, "Pins"), "Pin", {"Id": "0", "PadId": "11"})
    ET.SubElement(
        ET.SubElement(components, "Component", {"ComponentStyle": "CompTypeConn"}),
        "Part", {"Id": "0", "RefDes": "HConnector", "PartType": "Hierarchy Connector"},
    )
    for part_id, style, refdes, net in (
        ("10", "CompTypeBlock", "Block1", vcc),
        ("11", "CompTypeConn", "HConnector1", signal),
    ):
        part = ET.SubElement(
            parts, "Part",
            {"Id": part_id, "ComponentStyle": style, "ComponentPart": "0", "PartNumber": "0",
             "Sheet": "1" if refdes == "HConnector1" else "0"},
        )
        ET.SubElement(part, "RefDes").text = refdes
        ET.SubElement(ET.SubElement(part, "Pins"), "Pin", {"NetId": net.get("Id", "")})
        pins = net.find("./Pins")
        assert pins is not None
        ET.SubElement(pins, "Item", {"Part": part_id, "Pin": "0"})
    schematic = DipTraceDocument.from_bytes(source.path, ET.tostring(root))
    pcb = DipTraceDocument.from_bytes(Path("board.dip"), build_pcb_document())
    flat = build_sync_plan(
        _load("schematic.xml"), pcb, mappings=_mapping(),
        pattern_documents=[_load("pattern_library.xml")],
    )
    plan = build_sync_plan(
        schematic, pcb, mappings=_mapping(),
        pattern_documents=[_load("pattern_library.xml")],
    )
    assert [item.refdes for item in plan.operation.components] == ["R1", "U1"]

    def pads(nets: list, name: str) -> set[tuple[str, str]]:
        return {(e.refdes, e.pad_number) for net in nets if net.name == name for e in net.endpoints}

    assert "SIGNAL" not in {net.name for net in plan.operation.nets}
    assert pads(plan.operation.nets, "VCC") == (
        pads(flat.operation.nets, "VCC") | pads(flat.operation.nets, "SIGNAL")
    )
    assert any("2 hierarchy block/connector part(s)" in warning for warning in plan.warnings)


def test_exact_sync_keeping_routing_keeps_static_vias_board_net_names_and_live_traces() -> None:
    """A routed board against a newer schematic: only the copper of what left the net goes."""
    schematic = _load("schematic.xml")
    root = ET.fromstring(_synced_pcb_with_extras().raw_bytes)
    components = root.find("./Board/Components")
    vcc = root.find("./Board/Nets/Net[Name='VCC']")
    assert components is not None and vcc is not None
    vcc.find("./Name").text = "OLD_VCC"  # type: ignore[union-attr]  # an older revision's name
    via = ET.SubElement(
        components,
        "Component",
        {"Id": "3", "UpdateId": "103", "Type": "Via", "PatternStyle": "PatType0",
         "X": "12", "Y": "12", "Side": "Top", "Locked": "N", "Selected": "N"},
    )
    ET.SubElement(via, "RefDes").text = "StaticVia1"
    ET.SubElement(ET.SubElement(via, "Pads"), "Pad", {"Id": "0", "Number": "1"})
    ET.SubElement(vcc.find("./Pads"), "Item", {"Comp": "3", "Pad": "0"})  # type: ignore[arg-type]
    traces = vcc.find("./Traces")
    assert traces is not None
    for trace_id, comp in (("1", "3"), ("2", "2")):  # to the via; to the part that is gone
        trace = ET.SubElement(
            traces,
            "Trace",
            {"Id": trace_id, "Locked": "N", "Connected1": "None", "Connected2": "Pad",
             "Object2": comp, "SubObject2": "0"},
        )
        points = ET.SubElement(trace, "Points")
        ET.SubElement(points, "Point", {"X": "10", "Y": "10", "Layer": "0"})
        x = "12" if comp == "3" else "30"
        ET.SubElement(points, "Point", {"X": x, "Y": "12", "Layer": "0"})
    pcb = DipTraceDocument.from_bytes(
        Path("board.dip"), ET.tostring(root, encoding="utf-8", xml_declaration=True)
    )
    plan = build_sync_plan(
        schematic,
        pcb,
        mappings=_mapping(),
        pattern_documents=[_load("pattern_library.xml")],
        reconciliation_mode="exact",
        keep_routing=True,
    )
    after = ET.fromstring(apply_semantic_operations(pcb, [plan.operation]).raw_bytes)
    assert {
        item.findtext("./RefDes") for item in after.findall("./Board/Components/Component")
    } == {"R1", "U1", "StaticVia1"}
    assert {item.findtext("./Name") for item in after.findall("./Board/Nets/Net")} == {
        "OLD_VCC",
        "SIGNAL",
    }
    kept = after.find("./Board/Nets/Net[Name='OLD_VCC']")
    assert kept is not None
    assert kept.find("./Pads/Item[@Comp='3']") is not None
    ends = [trace.get("Object2") for trace in kept.findall("./Traces/Trace")]
    # the trace to the part that is gone stays, its end free: a line through a removed
    # protection array is still the line, and a stub is the cleanup's to prune
    assert "3" in ends and "2" not in ends
    assert [
        trace.get("Connected2") for trace in kept.findall("./Traces/Trace[@Id='2']")
    ] == ["Free"]


def test_keep_routing_leaves_a_flow_through_pad_on_its_net() -> None:
    """The symbol of a protection array draws one pin per line; the far pad is the same line."""
    from diptrace_mcp.synchronization import _name_nets_by_board_pads

    root = ET.fromstring(_synced_pcb_with_extras().raw_bytes)
    vcc = root.find("./Board/Nets/Net[Name='VCC']")
    assert vcc is not None
    first = vcc.find("./Pads/Item")
    assert first is not None
    comp_id = first.get("Comp", "")
    component = root.find(f"./Board/Components/Component[@Id='{comp_id}']")
    assert component is not None
    refdes = component.findtext("./RefDes") or ""
    drawn_pad = next(
        pad for pad in component.findall("./Pads/Pad") if pad.get("Id") == first.get("Pad")
    )
    ET.SubElement(component.find("./Pads"), "Pad", {"Id": "77", "Number": "77"})  # type: ignore[arg-type]
    ET.SubElement(vcc.find("./Pads"), "Item", {"Comp": comp_id, "Pad": "77"})  # type: ignore[arg-type]
    # a pad joined inside the part is on the net by its NetId alone
    ET.SubElement(
        component.find("./Pads"),  # type: ignore[arg-type]
        "Pad",
        {"Id": "78", "Number": "78", "NetId": vcc.get("Id", "")},
    )
    pcb = DipTraceDocument.from_bytes(
        Path("board.dip"), ET.tostring(root, encoding="utf-8", xml_declaration=True)
    )
    number = drawn_pad.get("Number") or drawn_pad.get("Id") or ""
    nets = [{"name": "RENAMED", "endpoints": [{"refdes": refdes, "pad_number": number}]}]
    _name_nets_by_board_pads(pcb, nets, {}, {(refdes.casefold(), number.casefold())})
    assert nets[0]["name"] == "VCC"
    assert {"refdes": refdes, "pad_number": "77"} in nets[0]["endpoints"]
    assert {"refdes": refdes, "pad_number": "78"} in nets[0]["endpoints"]

    # a pin the symbol draws and leaves open is not a flow-through pad: it leaves the net
    nets = [{"name": "RENAMED", "endpoints": [{"refdes": refdes, "pad_number": number}]}]
    _name_nets_by_board_pads(
        pcb,
        nets,
        {},
        {(refdes.casefold(), pad) for pad in (number.casefold(), "77", "78")},
    )
    assert len(nets[0]["endpoints"]) == 1


def test_sync_service_accepts_new_parts_that_are_not_placed_yet(tmp_path: Path) -> None:
    """New parts arrive on top of each other; the placement that follows sorts them out."""
    schematic_path = tmp_path / "schematic.dch"
    pcb_path = tmp_path / "board.dip"
    pattern_path = tmp_path / "patterns.lib"
    shutil.copy2(FIXTURES / "schematic.xml", schematic_path)
    shutil.copy2(FIXTURES / "pattern_library.xml", pattern_path)
    pcb_path.write_bytes(build_pcb_document())
    service = DipTraceService(
        Settings(
            workspace=tmp_path,
            allowed_roots=(tmp_path,),
            state_dir=tmp_path / ".state",
            max_document_bytes=MAX_BYTES,
        )
    )
    response = service.sync_schematic_to_pcb(
        str(schematic_path),
        str(pcb_path),
        component_mappings=[
            item.model_copy(update={"x": 5.0, "y": 5.0}).model_dump() for item in _mapping()
        ],
        pattern_library_paths=[str(pattern_path)],
        dry_run=True,
    )
    assert response["ok"] is True


def test_keep_routing_moves_a_trace_with_the_two_pads_it_joins() -> None:
    """A net the new schematic splits in two: each half keeps the trace between its own pads."""
    schematic = _load("schematic.xml")
    empty = DipTraceDocument.from_bytes(Path("board.dip"), build_pcb_document())
    plan = build_sync_plan(
        schematic, empty, mappings=_mapping(), pattern_documents=[_load("pattern_library.xml")]
    )
    root = ET.fromstring(apply_semantic_operations(empty, [plan.operation]).document.raw_bytes)
    nets = root.find("./Board/Nets")
    big = root.find("./Board/Nets/Net[Name='VCC']")
    signal = root.find("./Board/Nets/Net[Name='SIGNAL']")
    assert nets is not None and big is not None and signal is not None
    big.find("./Name").text = "BIG"  # type: ignore[union-attr]
    halves = [
        [(item.get("Comp", ""), item.get("Pad", "")) for item in net.findall("./Pads/Item")]
        for net in (big, signal)
    ]
    assert all(len(half) == 2 for half in halves)
    for item in signal.findall("./Pads/Item"):
        big.find("./Pads").append(item)  # type: ignore[union-attr]
    nets.remove(signal)
    for comp, pad in halves[1]:
        placed = root.find(f"./Board/Components/Component[@Id='{comp}']/Pads/Pad[@Id='{pad}']")
        assert placed is not None
        placed.set("NetId", big.get("Id", ""))
    traces = big.find("./Traces")
    assert traces is not None
    for trace_id, ((comp_a, pad_a), (comp_b, pad_b)) in enumerate(halves):
        trace = ET.SubElement(
            traces,
            "Trace",
            {"Id": str(trace_id), "Locked": "N", "Connected1": "Pad", "Object1": comp_a,
             "SubObject1": pad_a, "Connected2": "Pad", "Object2": comp_b, "SubObject2": pad_b},
        )
        points = ET.SubElement(trace, "Points")
        ET.SubElement(points, "Point", {"X": "1", "Y": str(trace_id), "Layer": "0"})
        ET.SubElement(points, "Point", {"X": "9", "Y": str(trace_id), "Layer": "0"})
    pcb = DipTraceDocument.from_bytes(
        Path("board.dip"), ET.tostring(root, encoding="utf-8", xml_declaration=True)
    )
    exact = build_sync_plan(
        schematic,
        pcb,
        mappings=_mapping(),
        pattern_documents=[_load("pattern_library.xml")],
        reconciliation_mode="exact",
        allow_reconnect=True,
        keep_routing=True,
    )
    after = ET.fromstring(apply_semantic_operations(pcb, [exact.operation]).raw_bytes)
    found = after.findall("./Board/Nets/Net")
    assert len(found) == 2
    for net in found:
        pads = {(item.get("Comp"), item.get("Pad")) for item in net.findall("./Pads/Item")}
        [trace] = net.findall("./Traces/Trace")
        assert {
            (trace.get("Object1"), trace.get("SubObject1")),
            (trace.get("Object2"), trace.get("SubObject2")),
        } == pads
