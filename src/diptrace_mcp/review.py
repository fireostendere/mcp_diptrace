from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .adapters import DocumentSnapshot
from .advanced_review import register_advanced_checks
from .clearance import clearance_rule_status
from .domain import ObjectRecord
from .errors import DocumentError
from .findings import Finding, make_finding
from .geometry import (
    BBox,
    Point,
    point_in_polygon,
)
from .makepcb_checks import gate_findings
from .spatial import SpatialIndex
from .xml_document import DipTraceDocument

CheckFunction = Callable[[DocumentSnapshot], tuple[list[Finding], dict[str, Any]]]


@dataclass(frozen=True, slots=True)
class RegisteredCheck:
    check_id: str
    category: str
    source_kind: str
    function: CheckFunction


class CheckRegistry:
    def __init__(self) -> None:
        self._checks: dict[str, RegisteredCheck] = {}

    def register(
        self, check_id: str, category: str, source_kind: str
    ) -> Callable[[CheckFunction], CheckFunction]:
        def decorator(function: CheckFunction) -> CheckFunction:
            if check_id in self._checks:
                raise ValueError(f"Duplicate review check: {check_id}")
            self._checks[check_id] = RegisteredCheck(check_id, category, source_kind, function)
            return function

        return decorator

    def checks(self, source_kind: str, categories: set[str] | None = None) -> list[RegisteredCheck]:
        return [
            check
            for check in self._checks.values()
            if check.source_kind == source_kind
            and (categories is None or check.category in categories)
        ]

    def ids(self) -> list[str]:
        return sorted(self._checks)


registry = CheckRegistry()
register_advanced_checks(registry)


@registry.register("pcb.component_overlap", "placement", "pcb")
def check_component_overlap(snapshot: DocumentSnapshot) -> tuple[list[Finding], dict[str, Any]]:
    assert snapshot.board is not None
    components, placeholders = _components_with_real_geometry(snapshot)
    objects = [item for item in [*components, *snapshot.board.testpoints] if item.bbox]
    index = SpatialIndex(cell_size_mm=5.0)
    for item in objects:
        index.insert(item)
    findings: list[Finding] = []
    seen: set[tuple[str, str]] = set()
    for item in objects:
        assert item.bbox is not None
        for other in index.query(BBox(**item.bbox)):
            first, second = sorted((item.stable_id, other.stable_id))
            pair = (first, second)
            if item.stable_id == other.stable_id or pair in seen:
                continue
            seen.add(pair)
            if item.side != other.side or other.bbox is None:
                continue
            a = BBox(**item.bbox)
            b = BBox(**other.bbox)
            overlap_x = min(a.max_x, b.max_x) - max(a.min_x, b.min_x)
            overlap_y = min(a.max_y, b.max_y) - max(a.min_y, b.min_y)
            if overlap_x > 0 and overlap_y > 0:
                findings.append(
                    make_finding(
                        "pcb.component_overlap",
                        "placement",
                        "error",
                        "Component geometry overlaps",
                        f"{item.label} and {other.label} overlap on {item.side}.",
                        object_ids=[item.stable_id, other.stable_id],
                        layer=item.side,
                        bbox={
                            "min_x": max(a.min_x, b.min_x),
                            "min_y": max(a.min_y, b.min_y),
                            "max_x": min(a.max_x, b.max_x),
                            "max_y": min(a.max_y, b.max_y),
                        },
                        confidence=min(item.confidence, other.confidence),
                        suggested_actions=["Move one object and rerun localized clearance checks."],
                    )
                )
    return findings, _placeholder_metrics(
        {"objects_checked": len(objects), "pairs_checked": len(seen)}, placeholders
    )


def _components_with_real_geometry(
    snapshot: DocumentSnapshot,
) -> tuple[list[ObjectRecord], int]:
    """All components, and how many only have a 1 mm stand-in box instead of a pattern."""
    assert snapshot.board is not None
    stand_ins = sum(item.geometry_source == "xml-position" for item in snapshot.board.components)
    # Stand-ins stay in the check (placement planning relies on it); they are disclosed.
    return list(snapshot.board.components), stand_ins


def _placeholder_metrics(metrics: dict[str, Any], placeholders: int) -> dict[str, Any]:
    metrics["components_without_pattern_geometry"] = placeholders
    if placeholders:
        metrics["partial_skipped"] = "component_pattern_geometry_unavailable"
    return metrics


@registry.register("pcb.component_edge", "placement", "pcb")
def check_component_edge(snapshot: DocumentSnapshot) -> tuple[list[Finding], dict[str, Any]]:
    assert snapshot.board is not None
    outline_data = snapshot.board.outline
    if outline_data is None:
        return [], {"skipped": "board_outline_missing"}
    polygon = [Point(**item) for item in outline_data.get("points", [])]
    findings: list[Finding] = []
    checked = 0
    components, placeholders = _components_with_real_geometry(snapshot)
    for item in [*components, *snapshot.board.testpoints]:
        if item.bbox is None:
            continue
        checked += 1
        box = BBox(**item.bbox)
        corners = [
            Point(box.min_x, box.min_y),
            Point(box.min_x, box.max_y),
            Point(box.max_x, box.min_y),
            Point(box.max_x, box.max_y),
        ]
        if not all(point_in_polygon(point, polygon) for point in corners):
            findings.append(
                make_finding(
                    "pcb.component_edge",
                    "placement",
                    "error",
                    "Component crosses board outline",
                    f"{item.label} is not fully contained by the board outline.",
                    object_ids=[item.stable_id],
                    layer=item.side,
                    bbox=item.bbox,
                    confidence=item.confidence,
                    suggested_actions=["Move the object inward and preserve edge clearance."],
                )
            )
    return findings, _placeholder_metrics({"objects_checked": checked}, placeholders)




@registry.register("pcb.degenerate_trace_path", "connectivity", "pcb")
def check_degenerate_trace_paths(
    snapshot: DocumentSnapshot,
) -> tuple[list[Finding], dict[str, Any]]:
    assert snapshot.board is not None
    findings: list[Finding] = []
    for trace in snapshot.board.traces:
        length = float(trace.attributes.get("length_mm", 0.0))
        points = trace.attributes.get("points", [])
        if len(points) < 2 or length <= 0:
            findings.append(
                make_finding(
                    "pcb.degenerate_trace_path",
                    "connectivity",
                    "error",
                    "Trace path has no usable length",
                    "Trace contains fewer than two points or has zero path length.",
                    object_ids=[trace.stable_id],
                    net_ids=[trace.parent_id] if trace.parent_id else [],
                    layer=trace.layer,
                    bbox=trace.bbox,
                )
            )
    return findings, {"traces_checked": len(snapshot.board.traces)}






















@registry.register("schematic.missing_value", "metadata", "schematic")
def check_missing_values(snapshot: DocumentSnapshot) -> tuple[list[Finding], dict[str, Any]]:
    assert snapshot.schematic is not None
    findings = [
        make_finding(
            "schematic.missing_value",
            "metadata",
            "warning",
            "Schematic part has no value",
            f"{part.refdes or part.label} has an empty value.",
            object_ids=[part.stable_id],
        )
        for part in snapshot.schematic.parts
        if part.attributes.get("part_type") != "Net Port" and not (part.value or "").strip()
    ]
    return findings, {"parts_checked": len(snapshot.schematic.parts)}


def run_checks(
    snapshot: DocumentSnapshot,
    *,
    document: DipTraceDocument | None = None,
    categories: set[str] | None = None,
    sheets: list[int] | None = None,
) -> tuple[list[Finding], dict[str, Any], list[dict[str, str]], int]:
    """The registered checks and, given the snapshot's document, the makePCB gates."""
    checks = registry.checks(snapshot.document.kind, categories)
    if sheets is not None and (snapshot.schematic is None or categories != {"readability"}):
        raise DocumentError(
            "Explicit sheets are supported only for the schematic readability review"
        )
    findings: list[Finding] = []
    metrics: dict[str, Any] = {
        "clearance_rule_status": clearance_rule_status(
            snapshot, operation="offline_clearance_review"
        ),
        "netclass_rules_ignored": False,
        "clearance_review_complete": True,
    }
    skipped: list[dict[str, str]] = []
    for check in checks:
        check_findings, check_metrics = check.function(snapshot)
        reason = check_metrics.pop("skipped", None)
        partial_reason = check_metrics.pop("partial_skipped", None)
        if reason is not None:
            skipped.append({"check_id": check.check_id, "reason": str(reason)})
        else:
            findings.extend(check_findings)
            if partial_reason is not None:
                skipped.append({"check_id": check.check_id, "reason": str(partial_reason)})
        metrics[check.check_id] = check_metrics
        check_status = check_metrics.get("clearance_rule_status")
        check_incomplete = check_metrics.get("clearance_review_complete") is False
        if check_incomplete:
            metrics["clearance_review_complete"] = False
            if isinstance(check_status, dict):
                warning_codes = check_status.get("warning_codes", [])
                if not isinstance(warning_codes, list):
                    warning_codes = []
                warning_code = check_status.get("warning_code")
                if warning_code is not None and warning_code not in warning_codes:
                    warning_codes = [*warning_codes, warning_code]
                metrics["clearance_rule_status"] = {
                    **metrics["clearance_rule_status"],
                    "clearance_review_complete": False,
                    "partial_review": True,
                    "warning_code": warning_code,
                    "warning_codes": warning_codes,
                }
        if isinstance(check_status, dict) and check_status.get("netclass_rules_ignored", False):
            metrics["netclass_rules_ignored"] = True
            metrics["clearance_rule_status"] = {
                **metrics["clearance_rule_status"],
                "netclass_rules_ignored": True,
            }
    gates_run = 0
    if document is not None:
        gate_found, gate_metrics, gate_skipped, gates_run = gate_findings(
            document, categories, sheets
        )
        findings.extend(gate_found)
        metrics.update(gate_metrics)
        skipped.extend(gate_skipped)
    return findings, metrics, skipped, len(checks) + gates_run
