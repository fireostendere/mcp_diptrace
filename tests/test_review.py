from __future__ import annotations

import shutil
import xml.etree.ElementTree as ET
from pathlib import Path

from diptrace_mcp.adapters import build_snapshot
from diptrace_mcp.capabilities import get_capabilities
from diptrace_mcp.config import Settings
from diptrace_mcp.makepcb_checks import MAKEPCB_CHECK_IDS
from diptrace_mcp.review import registry, run_checks
from diptrace_mcp.service import DipTraceService
from diptrace_mcp.xml_document import DipTraceDocument

FIXTURES = Path(__file__).parent / "fixtures"


# The synthetic fixture has no pattern geometry or power metadata; these checks say so.
_SKIPPED = [
    {"check_id": "pcb.trace_board_edge", "reason": "trace_to_board_rules_unavailable"},
    {
        "check_id": "pcb.thermal_metadata",
        "reason": "explicit_component_power_metadata_unavailable",
    },
    {"check_id": "pcb.component_overlap", "reason": "component_pattern_geometry_unavailable"},
    {"check_id": "pcb.component_edge", "reason": "component_pattern_geometry_unavailable"},
]


def _service(workspace: Path, state: Path) -> DipTraceService:
    return DipTraceService(
        Settings(
            workspace=workspace,
            allowed_roots=(workspace,),
            state_dir=state,
            max_document_bytes=10_000_000,
        )
    )


def test_registry_runs_real_board_connectivity_checks() -> None:
    document = DipTraceDocument.load(FIXTURES / "pcb.xml", 10_000_000)
    findings, metrics, skipped, count = run_checks(build_snapshot(document))
    assert (count, skipped) == (12, _SKIPPED)
    assert not any(item.check_id.startswith("makepcb.") for item in findings)

    # Given the document, the makePCB board gates run as well: 10 of them work offline.
    findings, metrics, skipped, count = run_checks(build_snapshot(document), document=document)
    assert (count, skipped) == (22, _SKIPPED)
    unrouted = next(item for item in findings if item.check_id == "makepcb.PCB-UNROUTED")
    assert unrouted.severity == "error" and "ratlines" in unrouted.explanation
    assert metrics["makepcb.PCB-UNROUTED"]["status"] == "FAIL"
    assert "pcb.component_overlap" in registry.ids()




def test_degenerate_trace_check_does_not_claim_connectivity_analysis() -> None:
    original = DipTraceDocument.load(FIXTURES / "pcb.xml", 10_000_000)
    root = ET.fromstring(original.raw_bytes)
    points = root.find("./Board/Nets/Net/Traces/Trace/Points")
    assert points is not None
    for point in list(points)[1:]:
        points.remove(point)
    document = DipTraceDocument.from_bytes(
        original.path,
        ET.tostring(root, encoding="utf-8", xml_declaration=True),
    )

    findings, metrics, _, _ = run_checks(build_snapshot(document), categories={"connectivity"})

    finding = next(item for item in findings if item.check_id == "pcb.degenerate_trace_path")
    assert "dangling" not in finding.title.lower()
    assert finding.object_ids
    assert metrics["pcb.degenerate_trace_path"]["traces_checked"] >= 1


def test_capabilities_are_derived_from_review_registry() -> None:
    capabilities = get_capabilities()

    assert capabilities.registered_checks == sorted([*registry.ids(), *MAKEPCB_CHECK_IDS])
    assert capabilities.read_capabilities["structured_findings"] is True


def test_component_overlap_finding_is_geometry_backed() -> None:
    original = DipTraceDocument.load(FIXTURES / "pcb.xml", 10_000_000)
    root = ET.fromstring(original.raw_bytes)
    component = root.find("./Board/Components/Component[@Id='1']")
    assert component is not None
    component.set("X", "10.2")
    document = DipTraceDocument.from_bytes(
        original.path,
        ET.tostring(root, encoding="utf-8", xml_declaration=True),
    )

    findings, _, _, _ = run_checks(build_snapshot(document), categories={"placement"})
    overlap = next(item for item in findings if item.check_id == "pcb.component_overlap")
    assert overlap.severity == "error"
    assert len(overlap.object_ids) == 2
    assert overlap.bbox is not None
    assert overlap.confidence == 0.55






































def test_erc_does_not_require_values_on_net_ports() -> None:
    original = DipTraceDocument.load(FIXTURES / "schematic.xml", 10_000_000)
    root = ET.fromstring(original.raw_bytes)
    library = root.find("./Library")
    part = root.find("./Schematic/Components/Part[@Id='0']")
    assert library is not None and part is not None
    components = ET.SubElement(library, "Components")
    component = ET.SubElement(components, "Component", {"ComponentStyle": "CompType0"})
    ET.SubElement(component, "Part", {"Id": "0", "PartType": "Net Port"})
    value = part.find("./Value")
    assert value is not None
    value.text = ""
    document = DipTraceDocument.from_bytes(
        original.path,
        ET.tostring(root, encoding="utf-8", xml_declaration=True),
    )

    findings, _, _, _ = run_checks(build_snapshot(document), categories={"metadata"})

    assert not [item for item in findings if item.check_id == "schematic.missing_value"]


def test_review_service_persists_report_and_resources(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    board = workspace / "board.xml"
    shutil.copyfile(FIXTURES / "pcb.xml", board)
    service = _service(workspace, tmp_path / "state")

    result = service.run_review(str(board), profile="board_review")
    summary = result["result"]["summary"]
    assert summary["finding_count"] == 13
    assert summary["by_severity"]["error"] == 5  # makePCB: a ratline, no GND pours, no stitching
    assert summary["completeness"] == 18 / 22  # the fixture has no pattern geometry
    assert result["result"]["skipped_checks"] == _SKIPPED
    report_id = summary["report_id"]
    finding_id = next(
        item["finding_id"]
        for item in result["result"]["findings"]
        if item["check_id"] == "makepcb.PCB-UNROUTED"
    )

    stored = service.get_findings(report_id)
    assert any(item["finding_id"] == finding_id for item in stored["findings"])
    assert service.get_finding(finding_id)["finding"]["check_id"] == "makepcb.PCB-UNROUTED"
    resource = service.review_resource(report_id)
    assert report_id in resource
    assert "makepcb.PCB-UNROUTED" in resource


