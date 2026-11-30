from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

import pytest

from diptrace_mcp import placement
from diptrace_mcp.adapters import build_snapshot
from diptrace_mcp.errors import GeometryError
from diptrace_mcp.operations import (
    AddDifferentialPairRouteOperation,
    AddViaOperation,
    DifferentialPairCenterPoint,
    TracePathPoint,
)
from diptrace_mcp.placement import (
    PlacementConfig,
    PlacementProposal,
    generate_placement_candidates,
    plan_component_placement,
    score_placement_proposal,
)
from diptrace_mcp.semantic_compiler import apply_semantic_operations
from diptrace_mcp.xml_document import DipTraceDocument

FIXTURES = Path(__file__).parent / "fixtures"


def _document(name: str) -> DipTraceDocument:
    return DipTraceDocument.load(FIXTURES / name, 10_000_000)


def test_add_via_inserts_and_rejects_final_point() -> None:
    document = _document("pcb.xml")
    trace = build_snapshot(document).board.traces[0]  # type: ignore[union-attr]
    result = apply_semantic_operations(
        document,
        [
            AddViaOperation(
                trace_id=trace.stable_id,
                x=12.5,
                y=10,
                via_style="Default",
                layer_before="Top",
                layer_after="Bottom",
            )
        ],
    )
    assert result.previews[0]["after"]["inserted_point"] is True

    inserted = build_snapshot(result.document).board.traces[0]  # type: ignore[union-attr]
    with pytest.raises(GeometryError, match="final trace point"):
        apply_semantic_operations(
            result.document,
            [
                AddViaOperation(
                    trace_id=inserted.stable_id,
                    x=20,
                    y=10,
                    via_style="Default",
                    layer_before="Bottom",
                    layer_after="Top",
                )
            ],
        )


def test_differential_pair_route_compiles_fresh_segment() -> None:
    source = _document("diff_pair_pcb.xml")
    root = ET.fromstring(source.raw_bytes)
    segments = root.find("./Board/DifferentialPairs/DifferentialPair/Segments")
    assert segments is not None
    segments.clear()
    document = DipTraceDocument.from_bytes(Path("diff.xml"), ET.tostring(root))
    snapshot = build_snapshot(document)
    assert snapshot.board is not None
    pair = snapshot.board.differential_pairs[0]
    pads = {pad.net_id: [] for pad in snapshot.board.pads}
    for pad in snapshot.board.pads:
        pads[pad.net_id].append(pad)
    positive, negative = snapshot.board.nets[:2]
    operation = AddDifferentialPairRouteOperation(
        pair=pair.stable_id,
        positive_net=positive.stable_id,
        negative_net=negative.stable_id,
        positive_start_object_id=pads["0"][0].stable_id,
        positive_end_object_id=pads["0"][1].stable_id,
        negative_start_object_id=pads["1"][0].stable_id,
        negative_end_object_id=pads["1"][1].stable_id,
        positive_points=[TracePathPoint(x=1, y=2), TracePathPoint(x=11, y=2)],
        negative_points=[TracePathPoint(x=1, y=2.35), TracePathPoint(x=10.8, y=2.35)],
        center_points=[
            DifferentialPairCenterPoint(
                x=1, y=2.175, layer="Top", positive_dx=0, positive_dy=-0.175,
                negative_dx=0, negative_dy=0.175,
            ),
            DifferentialPairCenterPoint(
                x=10.8, y=2.175, layer="Top", positive_dx=0, positive_dy=-0.175,
                negative_dx=0, negative_dy=0.175,
            ),
        ],
        start_pad_point_id="0",
        end_pad_point_id="1",
        layer="Top",
        width=0.2,
    )
    result = apply_semantic_operations(document, [operation])
    assert len(build_snapshot(result.document).board.differential_pairs[0].segments) == 1  # type: ignore[union-attr]






def test_placement_no_candidate_and_time_budget_guards(monkeypatch: pytest.MonkeyPatch) -> None:
    snapshot = build_snapshot(_document("pcb.xml"))
    component = snapshot.board.components[0]  # type: ignore[union-attr]
    blocked = plan_component_placement(
        snapshot,
        PlacementConfig(
            selector={"ids": [component.stable_id]},
            region={"min_x": 100, "min_y": 100, "max_x": 101, "max_y": 101},
        ),
    )
    assert blocked.unresolved[0]["reason"] == "no_legal_candidate"

    ticks = iter((0.0, 1.0, 1.0))
    monkeypatch.setattr(placement.time, "monotonic", lambda: next(ticks))
    expired = plan_component_placement(
        snapshot,
        PlacementConfig(selector={"ids": [component.stable_id]}, time_budget_ms=100),
    )
    assert expired.metrics["time_budget_exhausted"] is True


def test_placement_scope_proposal_and_candidate_guards() -> None:
    snapshot = build_snapshot(_document("pcb.xml"))
    component = snapshot.board.components[0]  # type: ignore[union-attr]
    with pytest.raises(Exception, match="explicit component selector"):
        plan_component_placement(snapshot, PlacementConfig())
    with pytest.raises(Exception, match="Placement object was not found"):
        score_placement_proposal(
            snapshot, [PlacementProposal(object_id="missing", x=0, y=0)], PlacementConfig()
        )

    component.locked = True
    with pytest.raises(Exception, match="locked component"):
        score_placement_proposal(
            snapshot,
            [PlacementProposal(object_id=component.stable_id, x=component.position["x"] + 1, y=0)],
            PlacementConfig(),
        )
    component.locked = False
    candidates = generate_placement_candidates(
        snapshot,
        PlacementConfig(
            selector={"ids": [component.stable_id]},
            allowed_sides=["Bottom"],
            allowed_rotations=[90],
            max_candidates_per_component=1,
        ),
    )
    assert candidates[0]["candidates"][0]["side"] == "Bottom"
    moved = plan_component_placement(
        snapshot,
        PlacementConfig(
            selector={"ids": [component.stable_id]},
            allowed_sides=["Bottom"],
            allowed_rotations=[90],
            board_edge_clearance=0,
        ),
    )
    assert moved.changed_ids == [component.stable_id]


