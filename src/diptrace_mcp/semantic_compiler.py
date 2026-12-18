from __future__ import annotations

import copy
import math
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypeAlias, TypeVar, cast

from .adapter_common import _component_markings_rotate
from .adapters import DocumentSnapshot, build_snapshot, stable_id
from .copper_pours import STITCH_VIA_NAME, apply_copper_pours, unique_named
from .domain import ObjectRecord, QuerySelector
from .errors import (
    AmbiguousSelectorError,
    CapabilityUnavailableError,
    EditError,
    GeometryError,
    LockedObjectError,
    ObjectNotFoundError,
    RoundtripValidationError,
    ScopeRequiredError,
)
from .geometry import (
    Point,
    Transform,
    from_mm,
    point_in_polygon,
    to_mm,
)
from .library_adapters import embedded_pattern_library
from .numeric_inputs import xml_number_mm
from .operations import (
    AddCopperPoursOperation,
    AddNetLabelOperation,
    AddSheetOperation,
    AddTestpointOperation,
    AddWireOperation,
    ApplyTraceEditsOperation,
    AssignNetsToClassOperation,
    ClearPanelizationOperation,
    ConnectPinsOperation,
    DeleteCopperPoursOperation,
    DeleteNetLabelsOperation,
    DeletePartsOperation,
    DeleteWireOperation,
    DisconnectPinsOperation,
    GroupComponentsOperation,
    JoinTraceEndsOperation,
    MergeNetsOperation,
    MoveBoardTextsOperation,
    MoveComponentsOperation,
    MoveTestpointsOperation,
    PlacePartOperation,
    RemoveTestpointsOperation,
    RenameNetOperation,
    RotateBoardTextsOperation,
    RotateComponentsOperation,
    SemanticOperation,
    SetBoardOutlineOperation,
    SetComponentLockOperation,
    SetComponentPatternOperation,
    SetComponentPropertiesOperation,
    SetComponentSideOperation,
    SetComponentValueOperation,
    SetCopperPourBoundaryOperation,
    SetPanelizationOperation,
    SetPinNoConnectOperation,
    SetTextStyleOperation,
    SetTextVisibilityOperation,
    SyncSchematicToPcbOperation,
    UngroupComponentsOperation,
    UpdateNetClassRulesOperation,
    WireEndpoint,
)
from .routing_compiler import (
    ROUTING_OPERATION_TYPES,
    RoutingOperation,
    apply_routing_operation,
    unpair_differential_pairs,
    via_pad_violation_pairs,
)
from .trace_edits import FREE, apply_trace_edits
from .trace_joins import join_trace_ends
from .xml_document import (
    DipTraceDocument,
    RawTreeSnapshot,
    parse_xml_definition,
    sha256_bytes,
)


@dataclass(slots=True)
class SemanticApplyResult:
    document: DipTraceDocument
    raw_bytes: bytes
    previews: list[dict[str, Any]]
    changed_ids: list[str]
    warnings: list[str]
    validation: dict[str, Any]
    patch_count: int


SemanticOperationHandler: TypeAlias = Callable[
    [int, DipTraceDocument, DocumentSnapshot, SemanticOperation, list[str]],
    tuple[dict[str, Any], int],
]
OperationT = TypeVar("OperationT", bound=SemanticOperation)


def _adapt_semantic_handler(
    handler: Callable[
        [int, DipTraceDocument, DocumentSnapshot, OperationT, list[str]],
        tuple[dict[str, Any], int],
    ],
) -> SemanticOperationHandler:
    def adapted(
        index: int,
        document: DipTraceDocument,
        snapshot: DocumentSnapshot,
        operation: SemanticOperation,
        changed_ids: list[str],
    ) -> tuple[dict[str, Any], int]:
        return handler(index, document, snapshot, cast(OperationT, operation), changed_ids)

    return adapted


def _semantic_operation_handler(operation: SemanticOperation) -> SemanticOperationHandler:
    handler = SEMANTIC_OPERATION_HANDLERS.get(type(operation))
    if handler is not None:
        return handler
    for operation_type, candidate in SEMANTIC_OPERATION_HANDLERS.items():
        if isinstance(operation, operation_type):
            return candidate
    raise EditError(f"Unsupported semantic operation kind: {operation.kind!r}")


def apply_semantic_operations(
    document: DipTraceDocument,
    operations: list[SemanticOperation],
    *,
    live_session: bool = False,
) -> SemanticApplyResult:
    if not operations:
        raise EditError("At least one semantic operation is required")
    working = DipTraceDocument.from_bytes(document.path, document.raw_bytes)
    raw_tree = RawTreeSnapshot.capture(working)
    snapshot = build_snapshot(working, live_session=live_session)
    previews: list[dict[str, Any]] = []
    changed_ids: list[str] = []
    warnings = list(snapshot.warnings)
    patch_count = 0

    for index, operation in enumerate(operations):
        check_via_pad = snapshot.board is not None and isinstance(
            operation,
            (
                MoveComponentsOperation,
                RotateComponentsOperation,
                SetComponentPatternOperation,
                SetComponentSideOperation,
                SyncSchematicToPcbOperation,
                ApplyTraceEditsOperation,
            ),
        )
        before_via_pad = via_pad_violation_pairs(snapshot, 0.0) if check_via_pad else set()
        handler = _semantic_operation_handler(operation)
        preview, patches = handler(index, working, snapshot, operation, changed_ids)
        previews.append(preview)
        patch_count += patches
        snapshot = build_snapshot(working, live_session=live_session)
        introduced_via_pad = (
            via_pad_violation_pairs(snapshot, 0.0) - before_via_pad if check_via_pad else set()
        )
        if introduced_via_pad:
            raise GeometryError(
                "Component geometry introduces via-in-pad",
                object_ids=sorted({item for pair in introduced_via_pad for item in pair}),
            )

    if any(
        isinstance(
            operation,
            (
                DeleteWireOperation,
                ConnectPinsOperation,
                DisconnectPinsOperation,
                DeletePartsOperation,
                MergeNetsOperation,
            ),
        )
        for operation in operations
    ):
        dangling = _dangling_wire_ends(working.root) - _dangling_wire_ends(document.root)
        if dangling:
            raise EditError(
                "The edit leaves schematic wires attached to a deleted wire or to a pin "
                "that left their net; delete or re-author those wires in the same batch: "
                + ", ".join(f"net {n} wire {w} end {e}" for n, w, e in sorted(dangling)),
                code="connectivity_conflict",
            )

    raw_bytes = raw_tree.compile(working.root, working.path) if patch_count else document.raw_bytes
    try:
        validated = DipTraceDocument.from_bytes(working.path, raw_bytes)
    except Exception as exc:
        raise RoundtripValidationError(
            f"Compiled semantic operations produced invalid XML: {exc}"
        ) from exc
    if validated.source_type != document.source_type:
        raise RoundtripValidationError("Semantic operation changed the DipTrace document type")
    validation = {
        "reparsed": True,
        "source_type": validated.source_type,
        "kind": validated.kind,
        "before_sha256": document.sha256,
        "after_sha256": sha256_bytes(raw_bytes),
        "patch_count": patch_count,
    }
    return SemanticApplyResult(
        document=validated,
        raw_bytes=raw_bytes,
        previews=previews,
        changed_ids=sorted(dict.fromkeys(changed_ids)),
        warnings=warnings,
        validation=validation,
        patch_count=patch_count,
    )


def _dangling_wire_ends(root: ET.Element) -> set[tuple[str, str, str]]:
    """Wire ends that name a wire or pin their own net no longer holds."""
    dangling: set[tuple[str, str, str]] = set()
    for net in root.iter("Net"):
        wires = net.findall("./Wires/Wire")
        wire_ids = {wire.get("Id") for wire in wires}
        pins = {(item.get("Part"), item.get("Pin")) for item in net.findall("./Pins/Item")}
        for wire in wires:
            for end in ("1", "2"):
                kind = wire.get(f"Connected{end}")
                target = wire.get(f"Object{end}")
                missing = (kind == "Wire" and target not in wire_ids) or (
                    kind == "Pin" and (target, wire.get(f"SubObject{end}")) not in pins
                )
                if missing:
                    dangling.add((net.get("Id", ""), wire.get("Id", ""), end))
    return dangling


def _select_records(
    snapshot: DocumentSnapshot,
    selector: QuerySelector,
    allowed_kinds: set[str],
) -> list[ObjectRecord]:
    if selector.is_empty():
        raise ScopeRequiredError("Selector is required for semantic writes")
    records = snapshot.select(selector, kinds=allowed_kinds)
    if not records:
        raise ObjectNotFoundError(
            "No matching objects were found",
            details={"selector": selector.model_dump(mode="json")},
        )
    return records


def _coordinate_mm(document: DipTraceDocument, element: ET.Element, name: str) -> float:
    raw = element.get(name)
    if raw is None:
        raise EditError(f"Element <{element.tag}> has no {name} coordinate")
    try:
        return to_mm(float(raw), document.units)
    except ValueError as exc:
        raise EditError(f"Invalid {name} coordinate on <{element.tag}>: {raw!r}") from exc


def _apply_move_components(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: MoveComponentsOperation | MoveTestpointsOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    allowed_kinds = (
        {"testpoint"} if isinstance(operation, MoveTestpointsOperation) else {"component", "part"}
    )
    targets = _select_records(snapshot, operation.selector, allowed_kinds)
    before: list[dict[str, Any]] = []
    after: list[dict[str, Any]] = []
    patch_count = 0
    for record in targets:
        element = _resolved_element(snapshot, record)
        if record.locked and not operation.allow_locked:
            raise LockedObjectError(
                f"Object is locked: {record.label or record.stable_id}",
                object_ids=[record.stable_id],
            )
        x = _coordinate_mm(document, element, "X")
        y = _coordinate_mm(document, element, "Y")
        new_x = operation.absolute_x if operation.absolute_x is not None else x + operation.dx
        new_y = operation.absolute_y if operation.absolute_y is not None else y + operation.dy
        if operation.grid_snap is not None:
            new_x = round(new_x / operation.grid_snap) * operation.grid_snap
            new_y = round(new_y / operation.grid_snap) * operation.grid_snap
        before.append({"id": record.stable_id, "position": {"x": x, "y": y}})
        after.append({"id": record.stable_id, "position": {"x": new_x, "y": new_y}})
        if new_x == x and new_y == y:
            continue
        element.set("X", f"{from_mm(new_x, document.units):.9g}")
        element.set("Y", f"{from_mm(new_y, document.units):.9g}")
        changed_ids.append(record.stable_id)
        patch_count += 2
    return _operation_preview(index, operation.kind, targets, before, after, document), patch_count


def _apply_set_component_value(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: SetComponentValueOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    targets = _select_records(snapshot, operation.selector, {"component", "part"})
    before: list[dict[str, Any]] = []
    after: list[dict[str, Any]] = []
    patch_count = 0
    for record in targets:
        element = _resolved_element(snapshot, record)
        value_element = element.find("./Value")
        previous = value_element.text or "" if value_element is not None else ""
        before.append({"id": record.stable_id, "value": previous})
        after.append({"id": record.stable_id, "value": operation.value})
        if previous == operation.value:
            continue
        if value_element is None:
            value_element = ET.SubElement(element, "Value")
        value_element.text = operation.value
        changed_ids.append(record.stable_id)
        patch_count += 1
    return _operation_preview(index, operation.kind, targets, before, after, document), patch_count


def _apply_rotate_components(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: RotateComponentsOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    targets = _select_records(snapshot, operation.selector, {"component", "part"})
    before: list[dict[str, Any]] = []
    after: list[dict[str, Any]] = []
    patch_count = 0
    for record in targets:
        _ensure_unlocked(record, operation.allow_locked)
        element = _resolved_element(snapshot, record)
        previous = _normalize_angle(record.rotation_deg)
        requested = (
            operation.angle_deg if operation.mode == "absolute" else previous + operation.angle_deg
        )
        angle = _normalize_angle(requested)
        if operation.allowed_angles and not any(
            math.isclose(angle, _normalize_angle(item), abs_tol=1e-7)
            for item in operation.allowed_angles
        ):
            raise EditError(
                f"Angle {angle:g} is not in allowed_angles for {record.label}",
                code="placement_illegal",
                object_ids=[record.stable_id],
            )
        before.append({"id": record.stable_id, "rotation_deg": previous})
        after.append({"id": record.stable_id, "rotation_deg": angle})
        if math.isclose(previous, angle, abs_tol=1e-9):
            continue
        _set_angle_attribute(element, angle)
        changed_ids.append(record.stable_id)
        patch_count += 1
    return _operation_preview(index, operation.kind, targets, before, after, document), patch_count


def _apply_component_side(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: SetComponentSideOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    targets = _select_records(snapshot, operation.selector, {"component"})
    before: list[dict[str, Any]] = []
    after: list[dict[str, Any]] = []
    patch_count = 0
    for record in targets:
        _ensure_unlocked(record, operation.allow_locked)
        element = _resolved_element(snapshot, record)
        previous = element.get("Side", "Top")
        before.append({"id": record.stable_id, "side": previous})
        after.append({"id": record.stable_id, "side": operation.side})
        if previous == operation.side:
            continue
        element.set("Side", operation.side)
        changed_ids.append(record.stable_id)
        patch_count += 1
    return _operation_preview(index, operation.kind, targets, before, after, document), patch_count


def _apply_component_lock(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: SetComponentLockOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    targets = _select_records(snapshot, operation.selector, {"component", "part"})
    before: list[dict[str, Any]] = []
    after: list[dict[str, Any]] = []
    patch_count = 0
    for record in targets:
        element = _resolved_element(snapshot, record)
        before.append({"id": record.stable_id, "locked": record.locked})
        after.append({"id": record.stable_id, "locked": operation.locked})
        if record.locked == operation.locked:
            continue
        element.set("Locked", "Y" if operation.locked else "N")
        changed_ids.append(record.stable_id)
        patch_count += 1
    return _operation_preview(index, operation.kind, targets, before, after, document), patch_count


def _apply_component_properties(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: SetComponentPropertiesOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    targets = _select_records(snapshot, operation.selector, {"component", "part"})
    _validate_refdes_change(snapshot, targets, operation.refdes)
    before: list[dict[str, Any]] = []
    after: list[dict[str, Any]] = []
    patch_count = 0
    requested = {
        key: value
        for key, value in {
            "Name": operation.name,
            "Value": operation.value,
            "RefDes": operation.refdes,
        }.items()
        if value is not None
    }
    for record in targets:
        _ensure_unlocked(record, operation.allow_locked)
        element = _resolved_element(snapshot, record)
        before_item: dict[str, Any] = {"id": record.stable_id}
        after_item: dict[str, Any] = {"id": record.stable_id}
        changed = False
        for tag, value in requested.items():
            child = element.find(f"./{tag}")
            previous = child.text or "" if child is not None else ""
            before_item[tag] = previous
            after_item[tag] = value
            if previous == value:
                continue
            if child is None:
                child = ET.SubElement(element, tag)
            child.text = value
            patch_count += 1
            changed = True
        field_before, field_patches = _set_additional_fields(element, operation.fields)
        before_item["fields"] = field_before
        after_item["fields"] = operation.fields
        patch_count += field_patches
        changed = changed or field_patches > 0
        before.append(before_item)
        after.append(after_item)
        if changed:
            changed_ids.append(record.stable_id)
    return _operation_preview(index, operation.kind, targets, before, after, document), patch_count


def _apply_component_pattern(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: SetComponentPatternOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    if snapshot.board is None:
        raise CapabilityUnavailableError("Pattern changes require a PCB document")
    patterns = [
        pattern
        for pattern in snapshot.board.patterns
        if pattern.style == operation.pattern_style
        or pattern.name == operation.pattern_style
        or pattern.unique_name == operation.pattern_style
    ]
    if not patterns:
        if operation.validation_mode == "strict_embedded_pattern":
            raise ObjectNotFoundError(
                f"Unique embedded pattern was not found: {operation.pattern_style}",
                details={"matched_count": 0, "validation_mode": operation.validation_mode},
            )
        # external_pattern_reference: reject — no external resolution mechanism exists
        raise CapabilityUnavailableError(
            f"Pattern {operation.pattern_style!r} is not in the embedded library. "
            "external_pattern_reference mode requires an external pattern resolution "
            "mechanism which is not yet implemented. Use strict_embedded_pattern mode "
            "or add the pattern to the embedded library first.",
            details={
                "pattern_style": operation.pattern_style,
                "validation_mode": operation.validation_mode,
            },
        )
    if len(patterns) != 1:
        raise ObjectNotFoundError(
            f"Unique embedded pattern was not found: {operation.pattern_style}",
            details={"matched_count": len(patterns)},
        )
    pattern = patterns[0]
    targets = _select_records(snapshot, operation.selector, {"component"})
    target_numbers = {pad.number or pad.xml_id for pad in pattern.pads}
    before: list[dict[str, Any]] = []
    after: list[dict[str, Any]] = []
    patch_count = 0
    for record in targets:
        _ensure_unlocked(record, operation.allow_locked)
        element = _resolved_element(snapshot, record)
        current_pads = element.findall("./Pads/Pad")
        current_numbers = {
            pad.get("Number") or pad.get("Id") or "" for pad in current_pads
        }
        if len(current_pads) != len(pattern.pads) or current_numbers != target_numbers:
            raise EditError(
                f"Pattern {pattern.name!r} does not preserve the pad mapping for "
                f"{record.refdes or record.label}",
                code="connectivity_regression",
                details={
                    "current_pad_count": len(current_pads),
                    "target_pad_count": len(pattern.pads),
                    "current_pad_numbers": sorted(current_numbers),
                    "target_pad_numbers": sorted(target_numbers),
                },
                object_ids=[record.stable_id],
            )
        previous = element.get("PatternStyle", "")
        target_style = pattern.style or operation.pattern_style
        before.append({"id": record.stable_id, "pattern_style": previous})
        after.append(
            {
                "id": record.stable_id,
                "pattern_style": target_style,
                "pattern_bbox": pattern.bbox,
            }
        )
        if previous == target_style:
            continue
        element.set("PatternStyle", target_style)
        changed_ids.append(record.stable_id)
        patch_count += 1
    return _operation_preview(index, operation.kind, targets, before, after, document), patch_count


def _apply_group_components(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: GroupComponentsOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    if document.kind != "pcb":
        raise CapabilityUnavailableError("PCB grouping requires a PCB document")
    targets = _select_records(snapshot, operation.selector, {"component"})
    for record in targets:
        _ensure_unlocked(record, operation.allow_locked)
    groups = document.container.find("./Groups")
    patch_count = 0
    if groups is None:
        groups = ET.SubElement(document.container, "Groups")
        patch_count += 1
    existing = groups.findall("./Group")
    group_id = (
        str(operation.group_id)
        if operation.group_id is not None
        else _next_numeric_id(existing)
    )
    group = next((item for item in existing if item.get("Id") == group_id), None)
    if group is None:
        ET.SubElement(groups, "Group", {"Id": group_id, "Selected": "N"})
        patch_count += 1
    before: list[dict[str, Any]] = []
    after: list[dict[str, Any]] = []
    for record in targets:
        element = _resolved_element(snapshot, record)
        previous = element.get("Group", "-1")
        before.append({"id": record.stable_id, "group_id": previous})
        after.append({"id": record.stable_id, "group_id": group_id})
        if previous == group_id:
            continue
        element.set("Group", group_id)
        changed_ids.append(record.stable_id)
        patch_count += 1
    return _operation_preview(index, operation.kind, targets, before, after, document), patch_count


def _apply_ungroup_components(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: UngroupComponentsOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    if document.kind != "pcb":
        raise CapabilityUnavailableError("PCB ungrouping requires a PCB document")
    targets = _select_records(snapshot, operation.selector, {"component"})
    touched_groups: set[str] = set()
    before: list[dict[str, Any]] = []
    after: list[dict[str, Any]] = []
    patch_count = 0
    for record in targets:
        _ensure_unlocked(record, operation.allow_locked)
        element = _resolved_element(snapshot, record)
        previous = element.get("Group", "-1")
        before.append({"id": record.stable_id, "group_id": previous})
        after.append({"id": record.stable_id, "group_id": "-1"})
        if previous == "-1":
            continue
        touched_groups.add(previous)
        element.set("Group", "-1")
        changed_ids.append(record.stable_id)
        patch_count += 1
    groups = document.container.find("./Groups")
    if operation.remove_empty_groups and groups is not None:
        used = {
            element.get("Group", "-1")
            for element in document.container.iter()
            if element is not groups and element.get("Group", "-1") != "-1"
        }
        for group in list(groups.findall("./Group")):
            if group.get("Id", "") in touched_groups - used:
                groups.remove(group)
                patch_count += 1
    return _operation_preview(index, operation.kind, targets, before, after, document), patch_count


def _apply_move_texts(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: MoveBoardTextsOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    targets = _select_records(snapshot, operation.selector, {"component_text", "board_text"})
    before: list[dict[str, Any]] = []
    after: list[dict[str, Any]] = []
    patch_count = 0
    for record in targets:
        _ensure_unlocked(record, operation.allow_locked)
        if record.position is None:
            raise EditError(
                f"Text has no position: {record.stable_id}",
                code="geometry_invalid",
                object_ids=[record.stable_id],
            )
        previous = Point(**record.position)
        next_point = Point(
            operation.absolute_x if operation.absolute_x is not None else previous.x + operation.dx,
            operation.absolute_y if operation.absolute_y is not None else previous.y + operation.dy,
        )
        before.append({"id": record.stable_id, "position": previous.as_dict()})
        after.append({"id": record.stable_id, "position": next_point.as_dict()})
        if previous == next_point:
            continue
        element = _resolved_element(snapshot, record)
        write_point = next_point
        if record.kind == "component_text":
            write_point = _board_to_component_local(snapshot, record, next_point)
        else:
            point_element = element.find("./Points/*")
            if point_element is None:
                raise EditError(
                    f"Board text has no anchor point: {record.stable_id}",
                    code="geometry_invalid",
                    object_ids=[record.stable_id],
                )
            element = point_element
        element.set("X", f"{from_mm(write_point.x, document.units):.9g}")
        element.set("Y", f"{from_mm(write_point.y, document.units):.9g}")
        changed_ids.append(record.stable_id)
        patch_count += 2
    return _operation_preview(index, operation.kind, targets, before, after, document), patch_count


def _apply_rotate_texts(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: RotateBoardTextsOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    targets = _select_records(snapshot, operation.selector, {"component_text", "board_text"})
    before: list[dict[str, Any]] = []
    after: list[dict[str, Any]] = []
    patch_count = 0
    for record in targets:
        _ensure_unlocked(record, operation.allow_locked)
        previous = _normalize_angle(record.rotation_deg)
        angle = _normalize_angle(
            operation.angle_deg if operation.mode == "absolute" else previous + operation.angle_deg
        )
        before.append({"id": record.stable_id, "rotation_deg": previous})
        after.append({"id": record.stable_id, "rotation_deg": angle})
        if math.isclose(previous, angle, abs_tol=1e-9):
            continue
        write_angle = angle
        if record.kind == "component_text" and _component_markings_rotate(document):
            if not record.parent_id:
                raise EditError(f"Component text has no parent: {record.stable_id}")
            write_angle -= snapshot.get_object(record.parent_id).rotation_deg
        _set_angle_attribute(_resolved_element(snapshot, record), write_angle)
        changed_ids.append(record.stable_id)
        patch_count += 1
    return _operation_preview(index, operation.kind, targets, before, after, document), patch_count


def _apply_text_visibility(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: SetTextVisibilityOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    targets = _select_records(snapshot, operation.selector, {"component_text", "board_text"})
    before: list[dict[str, Any]] = []
    after: list[dict[str, Any]] = []
    patch_count = 0
    for record in targets:
        _ensure_unlocked(record, operation.allow_locked)
        if record.kind == "board_text":
            raise CapabilityUnavailableError(
                "DipTrace PCB XML has no verified visibility attribute for free board text",
                object_ids=[record.stable_id],
            )
        element = _resolved_element(snapshot, record)
        previous = element.get("Show", "Common")
        before.append({"id": record.stable_id, "visibility": previous})
        after.append({"id": record.stable_id, "visibility": operation.visibility})
        if previous == operation.visibility:
            continue
        element.set("Show", operation.visibility)
        changed_ids.append(record.stable_id)
        patch_count += 1
    return _operation_preview(index, operation.kind, targets, before, after, document), patch_count


def _apply_text_style(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: SetTextStyleOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    targets = _select_records(snapshot, operation.selector, {"board_text"})
    before: list[dict[str, Any]] = []
    after: list[dict[str, Any]] = []
    patch_count = 0
    attributes = {
        "FontSize": operation.font_size,
        "FontWidth": operation.font_width,
        "HorzAlign": operation.horizontal_align,
        "VertAlign": operation.vertical_align,
        "Inverted": None if operation.mirrored is None else ("Y" if operation.mirrored else "N"),
    }
    for record in targets:
        _ensure_unlocked(record, operation.allow_locked)
        element = _resolved_element(snapshot, record)
        before_item: dict[str, Any] = {"id": record.stable_id}
        after_item: dict[str, Any] = {"id": record.stable_id}
        changed = False
        for attribute, value in attributes.items():
            if value is None:
                continue
            rendered = f"{value:g}" if isinstance(value, float) else str(value)
            previous = element.get(attribute)
            before_item[attribute] = previous
            after_item[attribute] = rendered
            if previous == rendered:
                continue
            element.set(attribute, rendered)
            patch_count += 1
            changed = True
        before.append(before_item)
        after.append(after_item)
        if changed:
            changed_ids.append(record.stable_id)
    return _operation_preview(index, operation.kind, targets, before, after, document), patch_count


def _apply_pin_no_connect(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: SetPinNoConnectOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    if document.kind != "schematic":
        raise CapabilityUnavailableError("set_pin_no_connect requires a schematic document")
    targets = _select_records(snapshot, operation.selector, {"pin"})
    before: list[dict[str, Any]] = []
    after: list[dict[str, Any]] = []
    patch_count = 0
    rendered = "Y" if operation.no_connect else "N"
    for record in targets:
        element = _resolved_element(snapshot, record)
        previous = element.get("NotConnected", "N")
        before.append({"id": record.stable_id, "no_connect": previous == "Y"})
        after.append({"id": record.stable_id, "no_connect": operation.no_connect})
        if previous == rendered:
            continue
        element.set("NotConnected", rendered)
        changed_ids.append(record.stable_id)
        patch_count += 1
    return _operation_preview(index, operation.kind, targets, before, after, document), patch_count


def _apply_rename_net(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: RenameNetOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    targets = _select_records(snapshot, operation.selector, {"net"})
    target_ids = {record.stable_id for record in targets}
    conflicts = [
        record
        for record in snapshot.objects.values()
        if record.kind == "net"
        and record.stable_id not in target_ids
        and (record.name or "").casefold() == operation.new_name.casefold()
    ]
    if conflicts:
        raise AmbiguousSelectorError(
            f"A net named {operation.new_name!r} already exists",
            object_ids=[record.stable_id for record in conflicts],
        )
    before: list[dict[str, Any]] = []
    after: list[dict[str, Any]] = []
    patch_count = 0
    for record in targets:
        element = _resolved_element(snapshot, record)
        name_element = element.find("./Name")
        previous = name_element.text or "" if name_element is not None else ""
        before.append({"id": record.stable_id, "name": previous})
        after.append({"id": record.stable_id, "name": operation.new_name})
        if previous == operation.new_name:
            continue
        if name_element is None:
            name_element = ET.SubElement(element, "Name")
        name_element.text = operation.new_name
        changed_ids.append(record.stable_id)
        patch_count += 1
    return _operation_preview(index, operation.kind, targets, before, after, document), patch_count


def _find_net_class(document: DipTraceDocument, class_name: str) -> ET.Element:
    matches = [
        element
        for element in document.container.findall("./NetClasses/NetClass")
        if (element.findtext("./Name") or "").casefold() == class_name.casefold()
        or element.get("Id") == class_name
    ]
    if not matches:
        raise ObjectNotFoundError(f"Net class was not found: {class_name}")
    if len(matches) > 1:
        raise AmbiguousSelectorError(f"Net class selector is ambiguous: {class_name}")
    return matches[0]


def _apply_net_class_rules(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: UpdateNetClassRulesOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    if document.kind != "pcb":
        raise CapabilityUnavailableError("Net class rule edits require a PCB document")
    net_class = _find_net_class(document, operation.class_name)
    net_class_id = net_class.get("Id", operation.class_name)
    changed_id = stable_id("net-class", document.source_type, f"xml:{net_class_id}")
    before: dict[str, Any] = {
        "id": changed_id,
        "attributes": dict(net_class.attrib),
        "layers": [],
    }
    after: dict[str, Any] = {"id": changed_id, "attributes": {}, "layers": []}
    patch_count = 0
    class_attributes: dict[str, float | bool | None] = {
        "MaxUncoupledLength": operation.max_uncoupled_length,
        "Tolerance": operation.tolerance,
        "CheckLength": operation.check_length,
        "FixedLength": operation.fixed_length,
        "LengthDelta": operation.length_delta,
    }
    for attribute, value in class_attributes.items():
        if value is None:
            continue
        rendered = (
            "Y"
            if value is True
            else "N"
            if value is False
            else f"{from_mm(float(value), document.units):.9g}"
        )
        if net_class.get(attribute) != rendered:
            net_class.set(attribute, rendered)
            patch_count += 1
    layer_properties = net_class.findall("./LayProperties/LayProperty")
    layer_values: dict[str, float | None] = {
        "Width": operation.width,
        "MinWidth": operation.min_width,
        "MaxWidth": operation.max_width,
        "Clearance": operation.clearance,
        "Neck_Width": operation.neck_width,
        "DifClearance": operation.differential_gap,
    }
    if any(value is not None for value in layer_values.values()):
        if not layer_properties:
            raise CapabilityUnavailableError(
                "The selected net class has no verified LayProperties structure"
            )
        selected_layers = [
            layer
            for layer in layer_properties
            if operation.layer is None
            or (layer.findtext("./LayerName") or "").casefold()
            == operation.layer.casefold()
        ]
        if not selected_layers:
            raise ObjectNotFoundError(
                f"Layer {operation.layer!r} is absent from net class {operation.class_name!r}"
            )
        for layer in selected_layers:
            layer_name = layer.findtext("./LayerName") or ""
            before["layers"].append({"name": layer_name, "attributes": dict(layer.attrib)})
            for attribute, value in layer_values.items():
                if value is None:
                    continue
                rendered = f"{from_mm(value, document.units):.9g}"
                if layer.get(attribute) != rendered:
                    layer.set(attribute, rendered)
                    patch_count += 1
            after["layers"].append({"name": layer_name, "attributes": dict(layer.attrib)})
    after["attributes"] = dict(net_class.attrib)
    if patch_count:
        changed_ids.append(changed_id)
    target = ObjectRecord(stable_id=changed_id, kind="net_class", label=operation.class_name)
    return _operation_preview(
        index, operation.kind, [target], [before], [after], document
    ), patch_count


def _apply_assign_nets_to_class(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: AssignNetsToClassOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    net_class = _find_net_class(document, operation.class_name)
    class_id = net_class.get("Id")
    if class_id is None:
        raise EditError(f"Net class has no Id: {operation.class_name}")
    targets = _select_records(snapshot, operation.selector, {"net"})
    before: list[dict[str, Any]] = []
    after: list[dict[str, Any]] = []
    patch_count = 0
    for record in targets:
        element = _resolved_element(snapshot, record)
        previous = element.get("NetClass", "")
        before.append({"id": record.stable_id, "net_class": previous})
        after.append({"id": record.stable_id, "net_class": class_id})
        if previous == class_id:
            continue
        element.set("NetClass", class_id)
        changed_ids.append(record.stable_id)
        patch_count += 1
    return _operation_preview(index, operation.kind, targets, before, after, document), patch_count


def _next_numeric_id(elements: list[ET.Element]) -> str:
    numeric = [int(value) for element in elements if (value := element.get("Id", "")).isdigit()]
    return str(max(numeric, default=-1) + 1)


def _next_testpoint_refdes(snapshot: DocumentSnapshot) -> str:
    used = {
        record.refdes.casefold()
        for record in snapshot.objects.values()
        if record.refdes is not None
    }
    number = 1
    while f"tp{number}" in used:
        number += 1
    return f"TP{number}"


def _require_testpoint_position(snapshot: DocumentSnapshot, point: Point, diameter: float) -> None:
    if snapshot.board is None or snapshot.board.outline is None:
        raise EditError("Board outline is required to add a testpoint", code="geometry_invalid")
    polygon = [Point(**item) for item in snapshot.board.outline.get("points", [])]
    if not point_in_polygon(point, polygon):
        raise EditError(
            "Testpoint center is outside the board outline",
            code="placement_illegal",
            details={"position": point.as_dict()},
        )
    candidate = {
        "min_x": point.x - diameter / 2.0,
        "min_y": point.y - diameter / 2.0,
        "max_x": point.x + diameter / 2.0,
        "max_y": point.y + diameter / 2.0,
    }
    for record in snapshot.objects.values():
        if record.kind not in {"component", "testpoint"} or record.bbox is None:
            continue
        if not (
            candidate["max_x"] < record.bbox["min_x"]
            or candidate["min_x"] > record.bbox["max_x"]
            or candidate["max_y"] < record.bbox["min_y"]
            or candidate["min_y"] > record.bbox["max_y"]
        ):
            raise EditError(
                f"Testpoint overlaps {record.label or record.stable_id}",
                code="placement_illegal",
                object_ids=[record.stable_id],
            )


def _apply_add_testpoint(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: AddTestpointOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    if document.kind != "pcb":
        raise CapabilityUnavailableError("Testpoints require a PCB document")
    net_targets = snapshot.select(QuerySelector(names=[operation.net]), kinds={"net"})
    if not net_targets:
        net_targets = snapshot.select(QuerySelector(ids=[operation.net]), kinds={"net"})
    if not net_targets:
        raise ObjectNotFoundError(f"Net was not found: {operation.net}")
    if len(net_targets) != 1:
        raise AmbiguousSelectorError(f"Net selector is ambiguous: {operation.net}")
    net_record = net_targets[0]
    net_element = _resolved_element(snapshot, net_record)
    point = Point(operation.x, operation.y)
    _require_testpoint_position(snapshot, point, operation.pad_diameter)
    refdes = operation.refdes or _next_testpoint_refdes(snapshot)
    if any(
        (record.refdes or "").casefold() == refdes.casefold()
        for record in snapshot.objects.values()
    ):
        raise AmbiguousSelectorError(f"RefDes already exists: {refdes}")

    components = document.container.find("./Components")
    if components is None:
        components = ET.SubElement(document.container, "Components")
    component_id = _next_numeric_id(components.findall("./Component"))
    pattern_style = f"MCPTestPoint{component_id}"
    pad_style = f"MCPTestPointPad{component_id}"
    pattern_library = embedded_pattern_library(document)
    if pattern_library is None:
        # An empty typed library has no structure to find; fill it instead of adding a second.
        pattern_library = document.root.find(".//Library[@Type='DipTrace-PatternLibrary']")
    if pattern_library is None:
        pattern_library = ET.Element(
            "Library",
            {
                "Type": "DipTrace-PatternLibrary",
                "Version": document.version,
                "Units": document.units,
            },
        )
        document.root.insert(0, pattern_library)
    pad_styles = pattern_library.find("./PadStyles")
    if pad_styles is None:
        pad_styles = ET.SubElement(pattern_library, "PadStyles")
    style_attributes = {
        "Name": pad_style,
        "Type": "Through" if operation.hole_diameter > 0 else "Surface",
        "Side": operation.side,
    }
    if operation.hole_diameter > 0:
        style_attributes.update(
            {"HoleType": "Round", "Hole": f"{from_mm(operation.hole_diameter, document.units):.9g}"}
        )
    style = ET.SubElement(pad_styles, "PadStyle", style_attributes)
    ET.SubElement(
        style,
        "MainStack",
        {
            "Shape": "Ellipse",
            "Width": f"{from_mm(operation.pad_diameter, document.units):.9g}",
            "Height": f"{from_mm(operation.pad_diameter, document.units):.9g}",
            "XOff": "0",
            "YOff": "0",
        },
    )
    patterns = pattern_library.find("./Patterns")
    if patterns is None:
        patterns = ET.SubElement(pattern_library, "Patterns")
    pattern = ET.SubElement(
        patterns,
        "Pattern",
        {
            "PatternStyle": pattern_style,
            "RefDes": "TP",
            "Mounting": "Through" if operation.hole_diameter > 0 else "SMD",
            "Width": f"{from_mm(operation.pad_diameter, document.units):.9g}",
            "Height": f"{from_mm(operation.pad_diameter, document.units):.9g}",
            "Orientation": "0",
            "Type": "Free",
        },
    )
    ET.SubElement(pattern, "Name").text = "MCP_TESTPOINT"
    ET.SubElement(pattern, "Name_Unique").text = pattern_style
    ET.SubElement(pattern, "Origin", {"X": "0", "Y": "0"})
    ET.SubElement(pattern, "DefPad", {"Style": pad_style})
    pattern_pads = ET.SubElement(pattern, "Pads")
    pattern_pad = ET.SubElement(
        pattern_pads,
        "Pad",
        {"Id": "0", "Style": pad_style, "X": "0", "Y": "0", "Locked": "N", "Side": operation.side},
    )
    ET.SubElement(pattern_pad, "Number").text = "1"

    component = ET.SubElement(
        components,
        "Component",
        {
            "Id": component_id,
            "UpdateId": "-1",
            "Type": "Pad",
            "PatternStyle": pattern_style,
            "X": f"{from_mm(point.x, document.units):.9g}",
            "Y": f"{from_mm(point.y, document.units):.9g}",
            "Side": operation.side,
            "Locked": "N",
            "Selected": "N",
        },
    )
    ET.SubElement(component, "RefDes").text = refdes
    ET.SubElement(component, "Name").text = "MCP_TESTPOINT"
    ET.SubElement(component, "Value").text = net_record.name or operation.net
    _set_additional_fields(
        component,
        {
            "MCP.TestpointDiameterMm": f"{operation.pad_diameter:.9g}",
            "MCP.TestpointHoleMm": f"{operation.hole_diameter:.9g}",
        },
    )
    component_pads = ET.SubElement(component, "Pads")
    ET.SubElement(
        component_pads,
        "Pad",
        {"Id": "0", "NetId": net_record.xml_id or "-1", "InternalConnection": "-1"},
    )
    net_pads = net_element.find("./Pads")
    if net_pads is None:
        net_pads = ET.SubElement(net_element, "Pads")
    ET.SubElement(net_pads, "Item", {"Comp": component_id, "Pad": "0"})

    testpoint_id = stable_id("testpoint", document.source_type, f"xml:{component_id}")
    changed_ids.append(testpoint_id)
    target = ObjectRecord(
        stable_id=testpoint_id,
        kind="testpoint",
        label=refdes,
        refdes=refdes,
        net_id=net_record.xml_id,
        net_name=net_record.name,
        side=operation.side,
        position=point.as_dict(),
    )
    return _operation_preview(
        index,
        operation.kind,
        [target],
        [],
        [
            {
                "id": testpoint_id,
                "refdes": refdes,
                "position": point.as_dict(),
                "net": net_record.name,
            }
        ],
        document,
    ), 6


def _apply_remove_testpoints(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: RemoveTestpointsOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    if document.kind != "pcb":
        raise CapabilityUnavailableError("Testpoints require a PCB document")
    kinds = {"testpoint", "component"} if operation.library_parts else {"testpoint"}
    targets = _select_records(snapshot, operation.selector, kinds)
    components = document.container.find("./Components")
    if components is None:
        raise ObjectNotFoundError("PCB Components section is absent")
    for record in targets:  # a library part goes only when it is a test point by its pattern
        element = _resolved_element(snapshot, record)
        if record.kind == "component" and not (
            (element.findtext("Name") or "").upper().startswith("TP_")
            and len(element.findall("./Pads/Pad")) == 1
        ):
            raise GeometryError(
                f"{record.refdes} is not a one-pad TP_ part: remove_testpoints leaves it"
            )
    before: list[dict[str, Any]] = []
    patch_count = 0
    pattern_library = embedded_pattern_library(document)
    for record in targets:
        _ensure_unlocked(record, operation.allow_locked)
        component = _resolved_element(snapshot, record)
        xml_id = component.get("Id", "")
        pattern_style = component.get("PatternStyle", "")
        before.append(record.model_dump())
        for net in document.container.findall("./Nets/Net"):
            pads = net.find("./Pads")
            if pads is None:
                continue
            for item in list(pads.findall("./Item")):
                if item.get("Comp") == xml_id:
                    pads.remove(item)
                    patch_count += 1
        components.remove(component)
        patch_count += 1
        if pattern_library is not None and pattern_style.startswith("MCPTestPoint"):
            patterns = pattern_library.find("./Patterns")
            pad_styles = pattern_library.find("./PadStyles")
            if patterns is not None:
                for pattern in list(patterns.findall("./Pattern")):
                    if pattern.get("PatternStyle") == pattern_style:
                        default_pad = pattern.find("./DefPad")
                        style_name = default_pad.get("Style", "") if default_pad is not None else ""
                        patterns.remove(pattern)
                        patch_count += 1
                        if pad_styles is not None:
                            for style in list(pad_styles.findall("./PadStyle")):
                                if style.get("Name") == style_name:
                                    pad_styles.remove(style)
                                    patch_count += 1
        changed_ids.append(record.stable_id)
    return _operation_preview(index, operation.kind, targets, before, [], document), patch_count


def _ensure_unlocked(record: ObjectRecord, allow_locked: bool) -> None:
    if record.locked and not allow_locked:
        raise LockedObjectError(
            f"Object is locked: {record.label or record.stable_id}",
            object_ids=[record.stable_id],
        )


def _normalize_angle(angle_deg: float) -> float:
    normalized = angle_deg % 360.0
    return 0.0 if math.isclose(normalized, 360.0, abs_tol=1e-9) else normalized


def _set_angle_attribute(element: ET.Element, angle_deg: float) -> None:
    angle_rad = math.radians(_normalize_angle(angle_deg))
    if math.isclose(angle_rad, 0.0, abs_tol=1e-12):
        element.attrib.pop("Angle", None)
    else:
        element.set("Angle", f"{angle_rad:.9g}")


def _validate_refdes_change(
    snapshot: DocumentSnapshot,
    targets: list[ObjectRecord],
    new_refdes: str | None,
) -> None:
    if new_refdes is None:
        return
    target_ids = {record.stable_id for record in targets}
    conflicts = [
        record
        for record in snapshot.objects.values()
        if record.kind in {"component", "part"}
        and record.stable_id not in target_ids
        and (record.refdes or "").casefold() == new_refdes.casefold()
    ]
    target_refdes = {(record.refdes or "").casefold() for record in targets}
    if conflicts or (len(targets) > 1 and len(target_refdes) > 1):
        raise AmbiguousSelectorError(
            f"RefDes {new_refdes!r} would not be unique",
            object_ids=[record.stable_id for record in conflicts or targets],
        )


def _set_additional_fields(
    element: ET.Element,
    fields: dict[str, str],
) -> tuple[dict[str, str], int]:
    if not fields:
        return {}, 0
    container = element.find("./AddFields")
    existing: dict[str, ET.Element] = {}
    before: dict[str, str] = {}
    if container is not None:
        for existing_field in container.findall("./AddField"):
            name = (existing_field.findtext("./Name") or "").strip()
            if name:
                existing[name] = existing_field
                before[name] = existing_field.findtext("./Text") or ""
    patch_count = 0
    for name, value in fields.items():
        field_element = existing.get(name)
        if field_element is None:
            if container is None:
                container = ET.SubElement(element, "AddFields")
            field_element = ET.SubElement(container, "AddField", {"Type": "Text"})
            ET.SubElement(field_element, "Name").text = name
            ET.SubElement(field_element, "Text").text = value
            patch_count += 1
            continue
        text_element = field_element.find("./Text")
        previous = text_element.text or "" if text_element is not None else ""
        if previous == value:
            continue
        if text_element is None:
            text_element = ET.SubElement(field_element, "Text")
        text_element.text = value
        patch_count += 1
    return before, patch_count


def _board_to_component_local(
    snapshot: DocumentSnapshot,
    text_record: ObjectRecord,
    board_point: Point,
) -> Point:
    if not text_record.parent_id:
        raise EditError(
            f"Component text has no parent component: {text_record.stable_id}",
            code="geometry_invalid",
            object_ids=[text_record.stable_id],
        )
    parent = snapshot.get_object(text_record.parent_id)
    if parent.position is None:
        raise EditError(
            f"Parent component has no position: {parent.stable_id}",
            code="geometry_invalid",
            object_ids=[parent.stable_id],
        )
    transform = Transform(
        translate_x=parent.position["x"],
        translate_y=parent.position["y"],
        rotation_deg=(
            parent.rotation_deg if _component_markings_rotate(snapshot.document) else 0.0
        ),
    )
    return transform.inverse().apply_point(board_point)


def _resolved_element(snapshot: DocumentSnapshot, record: ObjectRecord) -> ET.Element:
    element = snapshot.elements.get(record.stable_id)
    if element is None:
        raise EditError(
            f"Cannot resolve XML element for {record.stable_id}",
            object_ids=[record.stable_id],
        )
    return element


def _operation_preview(
    index: int,
    kind: str,
    targets: list[ObjectRecord],
    before: list[dict[str, Any]],
    after: list[dict[str, Any]],
    document: DipTraceDocument,
) -> dict[str, Any]:
    return {
        "index": index,
        "kind": kind,
        "target_ids": [record.stable_id for record in targets],
        "before": before,
        "after": after,
        "source_sha256": document.sha256,
    }


# ---------------------------------------------------------------------------
# Schematic authoring and panelization handlers
# ---------------------------------------------------------------------------


def _require_schematic(document: DipTraceDocument, feature: str) -> None:
    if document.kind != "schematic":
        raise CapabilityUnavailableError(f"{feature} requires a schematic document")


def _require_pcb(document: DipTraceDocument, feature: str) -> None:
    if document.kind != "pcb":
        raise CapabilityUnavailableError(f"{feature} requires a PCB document")


def _sheet_ids(document: DipTraceDocument) -> list[str]:
    return [
        sheet_id
        for sheet in document.container.findall("./SheetSettings/Sheets/Sheet")
        if (sheet_id := sheet.findtext("./Id")) is not None
    ]


def _require_sheet(document: DipTraceDocument, sheet: int) -> None:
    if str(sheet) not in _sheet_ids(document):
        raise ObjectNotFoundError(f"Sheet was not found: {sheet}")


def _xml_locked(element: ET.Element) -> bool:
    return element.get("Locked", "N").strip().casefold() in {"y", "yes", "true", "1"}


def _require_reconciliation_unlocked(
    element: ET.Element,
    label: str,
    *,
    allow_locked: bool,
) -> None:
    if _xml_locked(element) and not allow_locked:
        raise LockedObjectError(
            f"Exact schematic-to-PCB reconciliation would modify locked {label}; "
            "set allow_locked_reconciliation=true to authorize it"
        )


def _sync_endpoints(
    component_by_refdes: dict[str, ET.Element],
    refdes: str,
    pad_number: str,
    pad_groups_by_style: dict[str, dict[str, list[str]]] | None = None,
) -> list[tuple[tuple[str, str], ET.Element]]:
    """The placed pads of one terminal: one pad, or every pad numbered "N@"."""
    component = component_by_refdes.get(refdes.casefold())
    if component is None:
        raise ObjectNotFoundError(f"Synchronized PCB component was not found: {refdes}")
    # A board saved by DipTrace keeps a pad's number in the embedded pattern only (the
    # placed pad has its Id): "TP", "A1" and the like are found through the pattern.
    wanted_ids = (pad_groups_by_style or {}).get(
        (component.get("PatternStyle") or "").casefold(), {}
    ).get(pad_number.rstrip("@").casefold())
    pads = component.findall("./Pads/Pad")
    if wanted_ids and not any(pad.get("Number") for pad in pads):
        matching_pads = [pad for pad in pads if pad.get("Id") in wanted_ids]
    else:
        matching_pads = [
            pad
            for pad in pads
            if (pad.get("Number") or pad.get("Id") or "").casefold() == pad_number.casefold()
        ]
        if len(matching_pads) > 1:
            matching_pads = []
    if not matching_pads:
        raise EditError(f"Cannot resolve unique pad {refdes}:{pad_number}")
    return [((component.get("Id", ""), pad.get("Id", "")), pad) for pad in matching_pads]


def _sync_pattern_pad_groups(pattern: ET.Element) -> dict[str, list[str]]:
    """Pad ids by pad number; pads numbered "N@" share the number N (one terminal)."""
    result: dict[str, list[str]] = {}
    for pad in pattern.findall("./Pads/Pad"):
        number = (pad.findtext("./Number") or "").strip()
        pad_id = (pad.get("Id") or "").strip()
        if number and pad_id:
            result.setdefault(number.rstrip("@").casefold(), []).append(pad_id)
    return result


def _normalize_sync_pattern_for_pcb_cache(
    pattern: ET.Element,
    *,
    units: str,
) -> None:
    """Normalize a copied footprint to the current PCB design-cache shape."""
    pad_id_map: dict[str, str] = {}
    seen_numbers: set[str] = set()
    for pad_index, pad in enumerate(pattern.findall("./Pads/Pad"), start=1):
        old_id = pad.get("Id", "")
        new_id = str(pad_index)
        if old_id:
            pad_id_map[old_id] = new_id
        pad.set("Id", new_id)
        number = (pad.findtext("./Number") or "").strip()
        if not number:
            raise EditError("Schematic sync pattern pad has no Number")
        key = number.casefold()
        if key in seen_numbers:
            raise EditError(
                f"Schematic sync pattern has duplicate pad number: {number}"
            )
        seen_numbers.add(key)
    for shape in pattern.findall("./Shapes/Shape"):
        old_pad_id = shape.get("PadId")
        if old_pad_id is not None and old_pad_id in pad_id_map:
            shape.set("PadId", pad_id_map[old_pad_id])

    model = pattern.find("./Model3D")
    if model is None:
        return
    for attribute, default in (
        ("Mirror", "N"),
        ("NoSearch", "N"),
        ("Units", units),
        ("IPC_XOff", "0"),
        ("IPC_YOff", "0"),
        ("AutoHeight", "0"),
        ("AutoColor", "0"),
        ("Type", "File"),
        ("KeepPins", "N"),
    ):
        model.attrib.setdefault(attribute, default)
    filename = model.find("./Filename")
    if filename is not None:
        legacy_filename = (filename.text or "").strip()
        filename_path = filename.find("./Path")
        filename_var = filename.find("./Var")
        if filename_path is None and legacy_filename:
            filename.text = None
            filename_path = ET.SubElement(filename, "Path")
            filename_path.text = legacy_filename
        if filename_var is None:
            ET.SubElement(filename, "Var")
    for tag, default in (("Rotate", "0"), ("Offset", "0"), ("Zoom", "1")):
        transform = model.find(f"./{tag}")
        if transform is None:
            transform = ET.SubElement(model, tag)
        for axis in ("X", "Y", "Z"):
            transform.attrib.setdefault(axis, default)


def _sync_pattern_pad_ids(pattern: ET.Element) -> dict[str, str]:
    result: dict[str, str] = {}
    for pad in pattern.findall("./Pads/Pad"):
        number = (pad.findtext("./Number") or "").strip()
        pad_id = (pad.get("Id") or "").strip()
        if not number or not pad_id:
            continue
        key = number.rstrip("@").casefold()
        if key in result:
            if number.endswith("@"):  # one terminal on several pads: the first stands for it
                continue
            raise EditError(f"Embedded pattern has duplicate pad number: {number}")
        result[key] = pad_id
    return result


def _append_sync_component_markings(
    component: ET.Element,
    pattern: ET.Element,
    *,
    units: str,
) -> None:
    try:
        pattern_height = abs(float(pattern.get("Height", "0")))
    except ValueError:
        pattern_height = 0.0
    gap = from_mm(0.7, units)
    line_step = from_mm(1.5, units)
    base_offset = max(pattern_height / 2.0 + gap, line_step)
    positions = {
        "RefDesMarking": -base_offset,
        "NameMarking": base_offset,
        "ValueMarking": base_offset + line_step,
    }
    for tag, y in positions.items():
        marking = ET.SubElement(component, tag)
        for surface in ("Silk", "Assy"):
            ET.SubElement(
                marking,
                surface,
                {
                    "Show": "Show",
                    "Align": "Position",
                    "Horz": "Center",
                    "Vert": "Center",
                    "X": "0",
                    "Y": f"{y:.9g}",
                    "Angle": "0",
                },
            )
    for tag in ("PatternMarking", "ManufacturerMarking", "DatasheetMarking"):
        marking = ET.SubElement(component, tag)
        for surface in ("Silk", "Assy"):
            ET.SubElement(
                marking,
                surface,
                {
                    "Show": "Hide",
                    "Align": "Position",
                    "Horz": "Center",
                    "Vert": "Center",
                    "X": "0",
                    "Y": "0",
                    "Angle": "0",
                },
            )



def _sync_ratline_cache(
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    *,
    create_ratlines: bool,
) -> int:
    """Serialize the native ratline cache needed by DipTrace whole-file XML open."""
    container = document.container
    existing = container.find("./Ratlines")
    existing_rows = (
        [dict(item.attrib) for item in existing.findall("./Ratline")]
        if existing is not None
        else []
    )
    desired: list[dict[str, str]] = []

    if create_ratlines:
        component_xml_by_stable = {
            record.stable_id: record.xml_id
            for record in snapshot.objects.values()
            if record.kind in {"component", "testpoint"} and record.xml_id
        }
        endpoint_positions: dict[tuple[str, str], tuple[float, float]] = {}
        for record in snapshot.objects.values():
            if (
                record.kind != "pad"
                or record.position is None
                or record.parent_id is None
                or record.xml_id is None
            ):
                continue
            parent_component_id: str | None = component_xml_by_stable.get(record.parent_id)
            if parent_component_id is None:
                continue
            endpoint_positions[(parent_component_id, record.xml_id)] = (
                from_mm(float(record.position["x"]), document.units),
                from_mm(float(record.position["y"]), document.units),
            )

        nets = list(container.findall("./Nets/Net"))
        endpoint_net: dict[tuple[str, str], str] = {}
        traced_net_ids: set[str] = set()
        for net in nets:
            net_id = net.get("Id", "")
            if net.findall("./Traces/Trace"):
                traced_net_ids.add(net_id)
            for item in net.findall("./Pads/Item"):
                endpoint_net[(item.get("Comp", ""), item.get("Pad", ""))] = net_id

        def append_ratline(
            endpoint1: tuple[str, str],
            endpoint2: tuple[str, str],
            *,
            hidden: str = "N",
        ) -> None:
            point1 = endpoint_positions.get(endpoint1)
            point2 = endpoint_positions.get(endpoint2)
            if point1 is None or point2 is None:
                return
            desired.append(
                {
                    "Id": str(len(desired)),
                    "Hidden": hidden,
                    "X1": f"{point1[0]:.9g}",
                    "Y1": f"{point1[1]:.9g}",
                    "X2": f"{point2[0]:.9g}",
                    "Y2": f"{point2[1]:.9g}",
                    "Comp1": endpoint1[0],
                    "Pad1": endpoint1[1],
                    "Comp2": endpoint2[0],
                    "Pad2": endpoint2[1],
                }
            )

        # Preserve valid cache edges for nets that already contain traces. For an
        # unrouted net, rebuild a deterministic minimum spanning tree from current
        # pad positions so stale connectivity cannot survive a sync edit.
        for row in existing_rows:
            endpoint1 = (row.get("Comp1", ""), row.get("Pad1", ""))
            endpoint2 = (row.get("Comp2", ""), row.get("Pad2", ""))
            cached_net_id: str | None = endpoint_net.get(endpoint1)
            if (
                cached_net_id
                and cached_net_id == endpoint_net.get(endpoint2)
                and cached_net_id in traced_net_ids
            ):
                append_ratline(endpoint1, endpoint2, hidden=row.get("Hidden", "N"))

        for net in nets:
            if net.get("HideRatlines") == "Y" or net.findall("./Traces/Trace"):
                continue
            endpoints = [
                (item.get("Comp", ""), item.get("Pad", ""))
                for item in net.findall("./Pads/Item")
            ]
            endpoints = [item for item in endpoints if item in endpoint_positions]
            if len(endpoints) < 2:
                continue

            connected = {0}
            remaining = set(range(1, len(endpoints)))
            while remaining:
                candidates: list[
                    tuple[
                        float,
                        tuple[str, str],
                        tuple[str, str],
                        int,
                        int,
                    ]
                ] = []
                for left in connected:
                    x1, y1 = endpoint_positions[endpoints[left]]
                    for right in remaining:
                        x2, y2 = endpoint_positions[endpoints[right]]
                        distance_sq = (x2 - x1) ** 2 + (y2 - y1) ** 2
                        candidates.append(
                            (
                                distance_sq,
                                endpoints[left],
                                endpoints[right],
                                left,
                                right,
                            )
                        )
                _distance, _left_key, _right_key, left, right = min(candidates)
                append_ratline(endpoints[left], endpoints[right])
                connected.add(right)
                remaining.remove(right)

    nets_container = container.find("./Nets")
    order_is_native = True
    if existing is not None and nets_container is not None:
        children = list(container)
        order_is_native = children.index(existing) < children.index(nets_container)
    if desired and existing is not None and existing_rows == desired and order_is_native:
        return 0

    patches = 0
    if existing is not None:
        container.remove(existing)
        patches += 1
    if desired:
        ratlines = ET.Element("Ratlines")
        for attributes in desired:
            ET.SubElement(ratlines, "Ratline", attributes)
        if nets_container is None:
            container.append(ratlines)
        else:
            container.insert(list(container).index(nets_container), ratlines)
        patches += 1
    return patches


def _apply_sync_schematic_to_pcb(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: SyncSchematicToPcbOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    _require_pcb(document, "sync_schematic_to_pcb")
    patch_count = 0
    before: list[dict[str, Any]] = []
    after: list[dict[str, Any]] = []
    connectivity_mutated = False

    # PCB Layout stores its footprint cache inside the embedded component library.
    # Older project-authored fixtures used a sibling PatternLibrary; normalize that
    # legacy shape before copying any synchronized patterns.
    component_library = document.root.find(
        "./Library[@Type='DipTrace-ComponentLibrary']"
    )
    if component_library is None:
        component_library = ET.Element(
            "Library",
            {"Type": "DipTrace-ComponentLibrary", "Units": document.units},
        )
        document.root.insert(0, component_library)
        patch_count += 1
    if component_library.get("Version") is not None:
        component_library.attrib.pop("Version", None)
        patch_count += 1
    if component_library.get("Units") is None:
        component_library.set("Units", document.units)
        patch_count += 1

    pattern_library = component_library.find(
        "./Library[@Type='DipTrace-PatternLibrary']"
    )
    if pattern_library is None:
        legacy_pattern_library = document.root.find(
            "./Library[@Type='DipTrace-PatternLibrary']"
        )
        if legacy_pattern_library is not None:
            pattern_library = ET.fromstring(
                ET.tostring(legacy_pattern_library, encoding="unicode")
            )
            document.root.remove(legacy_pattern_library)
            component_library.insert(0, pattern_library)
            patch_count += 1
        else:
            pattern_library = ET.SubElement(
                component_library,
                "Library",
                {"Type": "DipTrace-PatternLibrary", "Units": document.units},
            )
            patch_count += 1
    if pattern_library.get("Version") is not None:
        pattern_library.attrib.pop("Version", None)
        patch_count += 1
    if pattern_library.get("Units") is None:
        pattern_library.set("Units", document.units)
        patch_count += 1
    patterns = pattern_library.find("./Patterns")
    if patterns is None:
        patterns = ET.SubElement(pattern_library, "Patterns")
        patch_count += 1
    pad_styles = pattern_library.find("./PadStyles")
    if pad_styles is None:
        pad_styles = ET.Element("PadStyles")
        pattern_library.insert(0, pad_styles)
        patch_count += 1
    existing_pattern_styles = {
        (item.get("PatternStyle") or item.get("Style") or "").casefold()
        for item in patterns.findall("./Pattern")
    }
    existing_pad_styles = {
        (item.get("Name") or "").casefold() for item in pad_styles.findall("./PadStyle")
    }
    for pattern_index, pattern in enumerate(patterns.findall("./Pattern")):
        expected_id = str(pattern_index)
        if pattern.get("Id") != expected_id:
            pattern.set("Id", expected_id)
            patch_count += 1
        for attribute, default in (
            ("LockTypeChange", "N"),
            ("Float1", "0"),
            ("Float2", "0"),
            ("Float3", "0"),
            ("Int1", "0"),
            ("Int2", "0"),
        ):
            if pattern.get(attribute) is None:
                pattern.set(attribute, default)
                patch_count += 1
    next_pattern_id = len(patterns.findall("./Pattern"))
    for raw in operation.pad_style_xml:
        element = parse_xml_definition(raw)
        if element.tag != "PadStyle" or not element.get("Name"):
            raise EditError("Schematic sync contains an invalid PadStyle definition")
        key = str(element.get("Name")).casefold()
        if key not in existing_pad_styles:
            pad_styles.append(element)
            existing_pad_styles.add(key)
            patch_count += 1
    for raw in operation.pattern_xml:
        element = parse_xml_definition(raw)
        style = element.get("PatternStyle") or element.get("Style")
        if element.tag != "Pattern" or not style:
            raise EditError("Schematic sync contains an invalid Pattern definition")
        key = style.casefold()
        if key not in existing_pattern_styles:
            element.set("Id", str(next_pattern_id))
            next_pattern_id += 1
            for attribute, default in (
                ("LockTypeChange", "N"),
                ("Float1", "0"),
                ("Float2", "0"),
                ("Float3", "0"),
                ("Int1", "0"),
                ("Int2", "0"),
            ):
                element.attrib.setdefault(attribute, default)
            _normalize_sync_pattern_for_pcb_cache(element, units=document.units)
            patterns.append(element)
            existing_pattern_styles.add(key)
            patch_count += 1

    pattern_by_style = {
        (item.get("PatternStyle") or item.get("Style") or "").casefold(): item
        for item in patterns.findall("./Pattern")
        if item.get("PatternStyle") or item.get("Style")
    }
    pattern_pad_ids_by_style = {
        key: _sync_pattern_pad_ids(item) for key, item in pattern_by_style.items()
    }
    pattern_pad_groups_by_style = {
        key: _sync_pattern_pad_groups(item) for key, item in pattern_by_style.items()
    }

    components = document.container.find("./Components")
    if components is None:
        components = ET.SubElement(document.container, "Components")
        patch_count += 1
    existing_components: dict[str, ET.Element] = {}
    for existing_component in components.findall("./Component"):
        refdes = (existing_component.findtext("./RefDes") or "").strip()
        if not refdes:
            continue
        key = refdes.casefold()
        if key in existing_components:
            raise AmbiguousSelectorError(f"PCB contains duplicate RefDes: {refdes}")
        existing_components[key] = existing_component
    next_component_id = int(_next_numeric_id(components.findall("./Component")))
    update_ids = [
        int(value)
        for item in components.findall("./Component")
        if (value := item.get("UpdateId", "")).lstrip("-").isdigit()
    ]
    next_update_id = max(update_ids, default=99) + 1
    component_by_refdes: dict[str, ET.Element] = {}

    # Keep simple multi-net two-pin relationships human-readable without
    # sacrificing basic layout quality. The old heuristic blindly rotated the later
    # part by 90 degrees, which can drive a ratline through an unrelated pad. For
    # the same bounded two-pin/two-net case, enumerate orthogonal orientations for
    # writer-created parts and choose deterministically from transformed pad geometry.
    component_spec_by_refdes = {
        item.refdes.casefold(): item for item in operation.components
    }
    two_pin_refdes = {
        key
        for key, item in component_spec_by_refdes.items()
        if len(item.pad_numbers) == 2
    }
    pair_shared_nets: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for net in operation.nets:
        endpoints_by_refdes = {
            endpoint.refdes.casefold(): endpoint.pad_number
            for endpoint in net.endpoints
            if endpoint.refdes.casefold() in two_pin_refdes
        }
        refs = sorted(endpoints_by_refdes)
        if len(refs) != 2:
            continue
        pair = (refs[0], refs[1])
        pair_shared_nets.setdefault(pair, []).append(
            (endpoints_by_refdes[pair[0]], endpoints_by_refdes[pair[1]])
        )

    pad_style_by_name = {
        (item.get("Name") or "").casefold(): item
        for item in pad_styles.findall("./PadStyle")
        if item.get("Name")
    }

    def pad_geometry(refdes: str) -> dict[str, tuple[float, float, float]]:
        spec = component_spec_by_refdes[refdes]
        pattern = pattern_by_style.get(spec.pattern_style.casefold())
        if pattern is None:
            return {}
        default_pad = pattern.find("./DefPad")
        default_style = default_pad.get("Style", "") if default_pad is not None else ""
        result: dict[str, tuple[float, float, float]] = {}
        for pad in pattern.findall("./Pads/Pad"):
            number = (pad.findtext("./Number") or "").strip().casefold()
            if not number:
                continue
            try:
                local_x = float(pad.get("X", "0") or "0")
                local_y = float(pad.get("Y", "0") or "0")
            except ValueError:
                continue
            style = pad_style_by_name.get((pad.get("Style") or default_style).casefold())
            radius = 0.0
            if style is not None:
                stack = style.find("./MainStack")
                if stack is not None:
                    try:
                        radius = max(
                            abs(float(stack.get("Width", "0") or "0")),
                            abs(float(stack.get("Height", "0") or "0")),
                        ) / 2.0
                    except ValueError:
                        radius = 0.0
            result[number] = (local_x, local_y, radius)
        return result

    def point_segment_distance(
        point: tuple[float, float],
        segment_start: tuple[float, float],
        segment_end: tuple[float, float],
    ) -> float:
        dx = segment_end[0] - segment_start[0]
        dy = segment_end[1] - segment_start[1]
        length_sq = dx * dx + dy * dy
        if length_sq <= 1e-24:
            return math.hypot(point[0] - segment_start[0], point[1] - segment_start[1])
        projection = (
            (point[0] - segment_start[0]) * dx
            + (point[1] - segment_start[1]) * dy
        ) / length_sq
        projection = min(1.0, max(0.0, projection))
        nearest = (
            segment_start[0] + projection * dx,
            segment_start[1] + projection * dy,
        )
        return math.hypot(point[0] - nearest[0], point[1] - nearest[1])

    def segments_cross(
        first: tuple[tuple[float, float], tuple[float, float]],
        second: tuple[tuple[float, float], tuple[float, float]],
    ) -> bool:
        a, b = first
        c, d = second

        def orientation(
            p: tuple[float, float],
            q: tuple[float, float],
            r: tuple[float, float],
        ) -> float:
            return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])

        o1 = orientation(a, b, c)
        o2 = orientation(a, b, d)
        o3 = orientation(c, d, a)
        o4 = orientation(c, d, b)
        eps = 1e-12
        return ((o1 > eps and o2 < -eps) or (o1 < -eps and o2 > eps)) and (
            (o3 > eps and o4 < -eps) or (o3 < -eps and o4 > eps)
        )

    readability_angle_by_refdes: dict[str, float] = {}
    quarter_turns = (0.0, math.pi / 2.0, math.pi, 3.0 * math.pi / 2.0)
    for pair, shared_nets in sorted(pair_shared_nets.items()):
        if len(shared_nets) < 2:
            continue
        first_spec = component_spec_by_refdes[pair[0]]
        second_spec = component_spec_by_refdes[pair[1]]
        same_row = math.isclose(first_spec.y, second_spec.y, abs_tol=1e-9)
        same_column = math.isclose(first_spec.x, second_spec.x, abs_tol=1e-9)
        if not (same_row or same_column):
            continue

        centers: dict[str, tuple[float, float]] = {}
        candidates: dict[str, tuple[float, ...]] = {}
        geometry = {refdes: pad_geometry(refdes) for refdes in pair}
        if any(not geometry[refdes] for refdes in pair):
            continue
        for refdes in pair:
            spec = component_spec_by_refdes[refdes]
            existing = existing_components.get(refdes)
            if existing is not None:
                try:
                    centers[refdes] = (
                        float(existing.get("X", "0") or "0"),
                        float(existing.get("Y", "0") or "0"),
                    )
                    existing_angle = float(existing.get("Angle", "0") or "0")
                except ValueError:
                    centers[refdes] = (
                        from_mm(spec.x, document.units),
                        from_mm(spec.y, document.units),
                    )
                    existing_angle = 0.0
                candidates[refdes] = (existing_angle,)
            else:
                centers[refdes] = (
                    from_mm(spec.x, document.units),
                    from_mm(spec.y, document.units),
                )
                preset = readability_angle_by_refdes.get(refdes)
                candidates[refdes] = (preset,) if preset is not None else quarter_turns

        best: tuple[tuple[float, ...], tuple[float, float]] | None = None
        for first_angle in candidates[pair[0]]:
            for second_angle in candidates[pair[1]]:
                angles = {pair[0]: first_angle, pair[1]: second_angle}
                transformed: dict[tuple[str, str], tuple[float, float, float]] = {}
                for refdes in pair:
                    cos_angle = math.cos(angles[refdes])
                    sin_angle = math.sin(angles[refdes])
                    center_x, center_y = centers[refdes]
                    for number, (local_x, local_y, radius) in geometry[refdes].items():
                        transformed[(refdes, number)] = (
                            center_x + local_x * cos_angle - local_y * sin_angle,
                            center_y + local_x * sin_angle + local_y * cos_angle,
                            radius,
                        )

                segments: list[
                    tuple[
                        tuple[float, float],
                        tuple[float, float],
                        tuple[str, str],
                        tuple[str, str],
                    ]
                ] = []
                collision_count = 0
                min_clearance = float("inf")
                total_length = 0.0
                valid = True
                for first_pad, second_pad in shared_nets:
                    first_key = (pair[0], first_pad.casefold())
                    second_key = (pair[1], second_pad.casefold())
                    first_point = transformed.get(first_key)
                    second_point = transformed.get(second_key)
                    if first_point is None or second_point is None:
                        valid = False
                        break
                    segment_start = (first_point[0], first_point[1])
                    segment_end = (second_point[0], second_point[1])
                    segments.append((segment_start, segment_end, first_key, second_key))
                    total_length += math.hypot(
                        segment_end[0] - segment_start[0],
                        segment_end[1] - segment_start[1],
                    )
                    for pad_key, pad_data in transformed.items():
                        if pad_key in {first_key, second_key}:
                            continue
                        clearance = point_segment_distance(
                            (pad_data[0], pad_data[1]), segment_start, segment_end
                        ) - pad_data[2]
                        min_clearance = min(min_clearance, clearance)
                        if clearance < -1e-9:
                            collision_count += 1
                if not valid:
                    continue

                crossing_count = 0
                for segment_index, segment in enumerate(segments):
                    for other in segments[segment_index + 1 :]:
                        if segments_cross((segment[0], segment[1]), (other[0], other[1])):
                            crossing_count += 1
                if math.isinf(min_clearance):
                    min_clearance = 1e9

                rotation_cost = sum(
                    min(angle % (2.0 * math.pi), (-angle) % (2.0 * math.pi))
                    for refdes, angle in angles.items()
                    if refdes not in existing_components
                )
                score = (
                    float(collision_count),
                    float(crossing_count),
                    -min_clearance,
                    total_length,
                    rotation_cost,
                    first_angle,
                    second_angle,
                )
                if best is None or score < best[0]:
                    best = (score, (first_angle, second_angle))

        if best is not None:
            for refdes, angle in zip(pair, best[1], strict=True):
                if refdes not in existing_components:
                    readability_angle_by_refdes.setdefault(refdes, angle)

    for spec in operation.components:
        key = spec.refdes.casefold()
        target_component = existing_components.get(key)
        if target_component is None:
            component_id = str(next_component_id)
            next_component_id += 1
            readability_angle_rad = readability_angle_by_refdes.get(key)

            target_component = ET.SubElement(
                components,
                "Component",
                {
                    "Id": component_id,
                    "UpdateId": str(next_update_id),
                    "PatternStyle": spec.pattern_style,
                    "X": f"{from_mm(spec.x, document.units):.9g}",
                    "Y": f"{from_mm(spec.y, document.units):.9g}",
                    "Side": spec.side,
                    "MarkingFontSize": "10",
                    "MarkingFontSizeFloat": "10",
                    "GridAlign": "Pad",
                    "Locked": "N",
                    "Selected": "N",
                },
            )
            if readability_angle_rad is not None and not math.isclose(
                readability_angle_rad, 0.0, abs_tol=1e-12
            ):
                target_component.set("Angle", f"{readability_angle_rad:.12g}")
            next_update_id += 1
            ET.SubElement(target_component, "RefDes").text = spec.refdes
            ET.SubElement(target_component, "Name").text = spec.name
            ET.SubElement(target_component, "Value").text = spec.value
            component_pattern = pattern_by_style.get(spec.pattern_style.casefold())
            if component_pattern is None:
                raise EditError(
                    "Embedded pattern was not found for synchronized component: "
                    f"{spec.pattern_style}"
                )
            _append_sync_component_markings(
                target_component,
                component_pattern,
                units=document.units,
            )
            _, field_patches = _set_additional_fields(target_component, spec.fields)
            component_pads = ET.SubElement(target_component, "Pads")
            pattern_pad_ids = pattern_pad_ids_by_style.get(spec.pattern_style.casefold(), {})
            for number in spec.pad_numbers:
                pad_id = pattern_pad_ids.get(number.casefold())
                if pad_id is None:
                    raise EditError(
                        f"Embedded pattern {spec.pattern_style!r} lacks mapped pad {number!r}"
                    )
                ET.SubElement(
                    component_pads,
                    "Pad",
                    {
                        "Id": pad_id,
                        "NetId": "-1",
                        "InternalConnection": "-1",
                    },
                )
            stable = stable_id(
                "component", document.source_type, f"xml:{component_id}"
            )
            changed_ids.append(stable)
            after.append(
                {
                    "id": stable,
                    "refdes": spec.refdes,
                    "action": "created",
                    "pattern_style": spec.pattern_style,
                    "pad_count": len(spec.pad_numbers),
                }
            )
            patch_count += 1 + field_patches
            connectivity_mutated = True
        else:
            stable = _element_stable_id(
                snapshot,
                target_component,
                stable_id(
                    "component",
                    document.source_type,
                    f"xml:{target_component.get('Id', '')}",
                ),
            )
            before.append(
                {
                    "id": stable,
                    "refdes": spec.refdes,
                    "name": target_component.findtext("./Name") or "",
                    "value": target_component.findtext("./Value") or "",
                }
            )
            current_pattern = target_component.get("PatternStyle", "")
            if current_pattern.casefold() != spec.pattern_style.casefold():
                raise EditError(
                    f"Existing PCB component {spec.refdes} uses pattern {current_pattern!r}, "
                    f"not {spec.pattern_style!r}"
                )
            pads = target_component.findall("./Pads/Pad")
            available_numbers = {
                (pad.get("Number") or pad.get("Id") or "").casefold() for pad in pads
            }
            available_numbers |= set(
                pattern_pad_ids_by_style.get(current_pattern.casefold(), {})
            )
            missing_numbers = [
                number
                for number in spec.pad_numbers
                if number.casefold() not in available_numbers
            ]
            if missing_numbers:
                raise EditError(
                    f"Existing PCB component {spec.refdes} lacks mapped pads",
                    details={"missing_pad_numbers": missing_numbers},
                )
            component_patches = 0
            if operation.update_existing_properties:
                for tag, value in (("Name", spec.name), ("Value", spec.value)):
                    child = target_component.find(f"./{tag}")
                    if child is None:
                        child = ET.SubElement(target_component, tag)
                    if (child.text or "") != value:
                        child.text = value
                        component_patches += 1
                _, field_patches = _set_additional_fields(target_component, spec.fields)
                component_patches += field_patches
            if component_patches:
                changed_ids.append(stable)
                patch_count += component_patches
                after.append(
                    {"id": stable, "refdes": spec.refdes, "action": "updated"}
                )
        component_by_refdes[key] = target_component

    if operation.reconciliation_mode == "exact":
        desired_component_keys = {item.refdes.casefold() for item in operation.components}
        removed_component_ids: set[str] = set()
        for key, extra_component in list(existing_components.items()):
            if key in desired_component_keys:
                continue
            if extra_component.get("Type") == "Via":
                continue  # a static via is the board's copper, never a schematic part
            removed_component_ids.add(extra_component.get("Id", ""))
            refdes = (extra_component.findtext("./RefDes") or "").strip() or key
            _require_reconciliation_unlocked(
                extra_component,
                f"component {refdes}",
                allow_locked=operation.allow_locked_reconciliation,
            )
            component_id = extra_component.get("Id", "")
            stable = stable_id(
                "component", document.source_type, f"xml:{component_id}"
            )
            before.append(
                {
                    "id": stable,
                    "refdes": refdes,
                    "action": "removed_by_exact_reconciliation",
                }
            )
            changed_ids.append(stable)
            components.remove(extra_component)
            del existing_components[key]
            patch_count += 1
            connectivity_mutated = True

    nets_container = document.container.find("./Nets")
    if nets_container is None:
        nets_container = ET.SubElement(document.container, "Nets")
        patch_count += 1
    existing_nets: dict[str, ET.Element] = {}
    for existing_net in nets_container.findall("./Net"):
        name = (existing_net.findtext("./Name") or "").strip()
        if not name:
            continue
        key = name.casefold()
        if key in existing_nets:
            raise AmbiguousSelectorError(f"PCB contains duplicate net name: {name}")
        existing_nets[key] = existing_net

    desired_endpoints_by_net = {
        net_spec.name.casefold(): [
            key
            for endpoint in net_spec.endpoints
            for key, _pad in _sync_endpoints(
                component_by_refdes,
                endpoint.refdes,
                endpoint.pad_number,
                pattern_pad_groups_by_style,
            )
        ]
        for net_spec in operation.nets
    }
    static_via_ids = {
        item.get("Id", "")
        for item in components.findall("./Component")
        if item.get("Type") == "Via"
    }
    endpoint_owner = {
        endpoint: key for key, items in desired_endpoints_by_net.items() for endpoint in items
    }
    moving: dict[str, list[ET.Element]] = {}
    if operation.reconciliation_mode == "exact":
        desired_net_keys = set(desired_endpoints_by_net)
        for key, extra_net in list(existing_nets.items()):
            if key in desired_net_keys:
                continue
            net_name = (extra_net.findtext("./Name") or "").strip() or key
            _require_reconciliation_unlocked(
                extra_net,
                f"net {net_name}",
                allow_locked=operation.allow_locked_reconciliation,
            )
            for trace in extra_net.findall("./Traces/Trace"):
                _require_reconciliation_unlocked(
                    trace,
                    f"trace on net {net_name}",
                    allow_locked=operation.allow_locked_reconciliation,
                )
            net_id = extra_net.get("Id", "")
            stable = stable_id("net", document.source_type, f"xml:{net_id}")
            before.append(
                {
                    "id": stable,
                    "net": net_name,
                    "action": "removed_by_exact_reconciliation",
                }
            )
            changed_ids.append(stable)
            nets_container.remove(extra_net)
            del existing_nets[key]
            patch_count += 1
            connectivity_mutated = True

        for key, target_net in existing_nets.items():
            desired_endpoints = desired_endpoints_by_net.get(key)
            if desired_endpoints is None:
                continue
            net_pads = target_net.find("./Pads")
            current_items = net_pads.findall("./Item") if net_pads is not None else []
            current_endpoints = [
                (item.get("Comp", ""), item.get("Pad", "")) for item in current_items
            ]
            # Static vias stay on the net they stitch.
            desired_endpoints = [
                *desired_endpoints,
                *(item for item in current_endpoints if item[0] in static_via_ids),
            ]
            if set(current_endpoints) == set(desired_endpoints):
                continue
            net_name = (target_net.findtext("./Name") or "").strip() or key
            _require_reconciliation_unlocked(
                target_net,
                f"net {net_name}",
                allow_locked=operation.allow_locked_reconciliation,
            )
            traces = target_net.find("./Traces")
            trace_elements = traces.findall("./Trace") if traces is not None else []
            for trace in trace_elements:
                _require_reconciliation_unlocked(
                    trace,
                    f"trace on changed net {net_name}",
                    allow_locked=operation.allow_locked_reconciliation,
                )
            if net_pads is None:
                net_pads = ET.SubElement(target_net, "Pads")
                patch_count += 1
            for item in current_items:
                net_pads.remove(item)
                patch_count += 1
            for component_id, pad_id in desired_endpoints:
                ET.SubElement(net_pads, "Item", {"Comp": component_id, "Pad": pad_id})
                patch_count += 1
            removed_traces = 0
            if traces is not None:
                kept_pads = set(desired_endpoints)
                for trace in trace_elements:
                    ends_off = [
                        end
                        for end in ("1", "2")
                        if trace.get(f"Connected{end}") == "Pad"
                        and (trace.get(f"Object{end}", ""), trace.get(f"SubObject{end}", ""))
                        not in kept_pads
                    ]
                    if operation.keep_routing and not ends_off:
                        continue  # the copper still joins pads of this net
                    if operation.keep_routing and all(
                        trace.get(f"Object{end}", "") in removed_component_ids for end in ends_off
                    ):
                        # The part is gone, the net is not: a line that ran through its pads
                        # (a protection array) is still the line. What ends in the air now is
                        # a stub for the cleanup that follows.
                        for end in ends_off:
                            trace.set(f"Connected{end}", "Free")
                            trace.set(f"Object{end}", "-1")
                            trace.set(f"SubObject{end}", "-1")
                        patch_count += 1
                        continue
                    traces.remove(trace)
                    patch_count += 1
                    ends = {
                        endpoint_owner.get(
                            (trace.get(f"Object{end}", ""), trace.get(f"SubObject{end}", ""))
                        )
                        if trace.get(f"Connected{end}") == "Pad"
                        else None
                        for end in ("1", "2")
                    }
                    if operation.keep_routing and len(ends) == 1 and None not in ends:
                        # both pads left for one net together: their trace goes with them
                        # a copy: the document refuses the same element under a new parent
                        end_pad = ends.pop()
                        assert end_pad is not None
                        moving.setdefault(end_pad, []).append(copy.deepcopy(trace))
                        continue
                    removed_traces += 1
            net_id = target_net.get("Id", "")
            stable = stable_id("net", document.source_type, f"xml:{net_id}")
            changed_ids.append(stable)
            after.append(
                {
                    "id": stable,
                    "net": net_name,
                    "action": "exact_connectivity_reconciled",
                    "removed_trace_count": removed_traces,
                }
            )

        if operation.keep_routing:
            from .trace_edits import _number_traces  # imports this module's neighbours

            patch_count += _number_traces(document)
        connectivity_mutated = True

    next_net_id = int(_next_numeric_id(nets_container.findall("./Net")))
    hidden_ids = [
        int(value)
        for item in nets_container.findall("./Net")
        if (value := item.get("HiddenId", "")).isdigit()
    ]
    next_hidden_net_id = max(hidden_ids, default=-1) + 1
    endpoint_nets: dict[tuple[str, str], ET.Element] = {}
    for existing_net in nets_container.findall("./Net"):
        for item in existing_net.findall("./Pads/Item"):
            endpoint_nets[(item.get("Comp", ""), item.get("Pad", ""))] = existing_net

    for net_spec in operation.nets:
        sync_net = existing_nets.get(net_spec.name.casefold())
        net_was_created = sync_net is None
        if sync_net is None:
            net_id = str(next_net_id)
            next_net_id += 1
            sync_net = ET.SubElement(
                nets_container,
                "Net",
                {
                    "Id": net_id,
                    "HiddenId": str(next_hidden_net_id),
                    "NetClass": "0",
                    "Locked": "N",
                },
            )
            next_hidden_net_id += 1
            if operation.create_ratlines:
                sync_net.set("RouteMode", "Ratlines")
            else:
                sync_net.set("HideRatlines", "Y")
            ET.SubElement(sync_net, "Name").text = net_spec.name
            ET.SubElement(sync_net, "Pads")
            ET.SubElement(sync_net, "Traces")
            existing_nets[net_spec.name.casefold()] = sync_net
            stable = stable_id("net", document.source_type, f"xml:{net_id}")
            changed_ids.append(stable)
            after.append(
                {"id": stable, "net": net_spec.name, "action": "created"}
            )
            patch_count += 1
        net_stable = stable_id(
            "net", document.source_type, f"xml:{sync_net.get('Id', '')}"
        )
        net_changed = net_was_created
        if arriving := moving.pop(net_spec.name.casefold(), []):
            from .trace_edits import _number_traces

            arriving_to = sync_net.find("./Traces")
            if arriving_to is None:
                arriving_to = ET.SubElement(sync_net, "Traces")
            arriving_to.extend(arriving)
            patch_count += len(arriving) + _number_traces(document)
            net_changed = True
        if sync_net.get("HiddenId") is None:
            sync_net.set("HiddenId", str(next_hidden_net_id))
            next_hidden_net_id += 1
            patch_count += 1
            net_changed = True
        if operation.create_ratlines:
            if sync_net.get("RouteMode") != "Ratlines":
                sync_net.set("RouteMode", "Ratlines")
                patch_count += 1
                net_changed = True
            if sync_net.get("HideRatlines") is not None:
                sync_net.attrib.pop("HideRatlines", None)
                patch_count += 1
                net_changed = True
        elif sync_net.get("HideRatlines") != "Y":
            sync_net.set("HideRatlines", "Y")
            patch_count += 1
            net_changed = True
        pads_container = sync_net.find("./Pads")
        if pads_container is None:
            pads_container = ET.SubElement(sync_net, "Pads")
            patch_count += 1
            net_changed = True
        for endpoint, (endpoint_key, component_pad) in (
            (spec, item)
            for spec in net_spec.endpoints
            for item in _sync_endpoints(
                component_by_refdes,
                spec.refdes,
                spec.pad_number,
                pattern_pad_groups_by_style,
            )
        ):
            current_net = endpoint_nets.get(endpoint_key)
            if current_net is not None and current_net is not sync_net:
                current_name = (current_net.findtext("./Name") or "").strip()
                if not operation.allow_reconnect:
                    raise EditError(
                        f"PCB endpoint {endpoint.refdes}:{endpoint.pad_number} is already "
                        f"connected to {current_name}; set allow_reconnect=true to move it"
                    )
                if current_net.findall("./Traces/Trace") and not operation.keep_routing:
                    raise EditError(
                        f"Cannot reconnect routed endpoint {endpoint.refdes}:{endpoint.pad_number}"
                    )
                old_pads = current_net.find("./Pads")
                if old_pads is not None:
                    for item in list(old_pads.findall("./Item")):
                        if (item.get("Comp"), item.get("Pad")) == endpoint_key:
                            old_pads.remove(item)
                            patch_count += 1
                            net_changed = True
                            connectivity_mutated = True
                endpoint_nets.pop(endpoint_key, None)
            if endpoint_key not in endpoint_nets:
                ET.SubElement(
                    pads_container,
                    "Item",
                    {"Comp": endpoint_key[0], "Pad": endpoint_key[1]},
                )
                endpoint_nets[endpoint_key] = sync_net
                patch_count += 1
                net_changed = True
                connectivity_mutated = True
            net_id = sync_net.get("Id", "")
            if component_pad.get("NetId") != net_id:
                component_pad.set("NetId", net_id)
                patch_count += 1
                net_changed = True
                connectivity_mutated = True
            if component_pad.get("InternalConnection") is None:
                component_pad.set("InternalConnection", "-1")
                patch_count += 1
                net_changed = True
        if net_changed and net_stable not in changed_ids:
            changed_ids.append(net_stable)
            if not net_was_created:
                after.append(
                    {
                        "id": net_stable,
                        "net": net_spec.name,
                        "action": "connectivity_updated",
                    }
                )

    # DipTrace stores net membership in both Net/Pads/Item and Component/Pads/Pad.
    # Keep those representations reciprocal, including pads left unconnected by an
    # exact reconciliation.  Omitting these attributes can make otherwise well-formed
    # XML fail native import or force DipTrace to rebuild its ratline structure.
    for component in component_by_refdes.values():
        component_id = component.get("Id", "")
        for pad in component.findall("./Pads/Pad"):
            endpoint_key = (component_id, pad.get("Id", ""))
            endpoint_net = endpoint_nets.get(endpoint_key)
            expected_net_id = (
                endpoint_net.get("Id", "") if endpoint_net is not None else "-1"
            )
            if pad.get("NetId") != expected_net_id:
                pad.set("NetId", expected_net_id)
                patch_count += 1
                connectivity_mutated = True
            if pad.get("InternalConnection") is None:
                pad.set("InternalConnection", "-1")
                patch_count += 1

    # Real DipTrace 5.3 native File -> Open does not regenerate a missing
    # whole-file Ratlines cache from otherwise-correct Pad@NetId membership. Build
    # the cache from the final semantic state while keeping Pad@NetId authoritative.
    final_snapshot = build_snapshot(document)
    if (
        connectivity_mutated
        or operation.create_ratlines
        or document.container.find("./Ratlines") is not None
    ):
        patch_count += _sync_ratline_cache(
            document,
            final_snapshot,
            create_ratlines=operation.create_ratlines,
        )
    targets = [
        final_snapshot.objects[stable]
        for stable in dict.fromkeys(changed_ids)
        if stable in final_snapshot.objects
    ]
    return (
        _operation_preview(index, operation.kind, targets, before, after, document),
        patch_count,
    )


def _schematic_net_element(document: DipTraceDocument, name: str) -> ET.Element | None:
    """Resolve names only, or an explicit ``xml-id:<Id>`` reference.

    ``name:`` escapes literal names beginning with either reserved prefix.
    Missing explicit ids must never cause connect_pins to create a net.
    """
    nets = document.container.findall("./Nets/Net")
    explicit_id = name.startswith("xml-id:")
    reference = name.removeprefix("xml-id:") if explicit_id else name.removeprefix("name:")
    if not reference or (
        explicit_id and not (reference.isascii() and reference.isdecimal())
    ):
        raise EditError(f"Invalid net reference: {name}")
    matches = [
        net
        for net in nets
        if (
            net.get("Id") == reference
            if explicit_id
            else (net.findtext("./Name") or "").casefold() == reference.casefold()
        )
    ]
    if len(matches) > 1:
        raise AmbiguousSelectorError(f"Ambiguous net reference: {name}")
    if explicit_id and not matches:
        raise ObjectNotFoundError(f"Net XML id was not found: {reference}")
    if matches and sum(net.get("Id") == matches[0].get("Id") for net in nets) != 1:
        raise AmbiguousSelectorError(f"Duplicate net XML id for reference: {name}")
    return matches[0] if matches else None


def _resolve_part(
    snapshot: DocumentSnapshot,
    *,
    refdes: str | None,
    part_id: str | None,
) -> tuple[ObjectRecord, ET.Element]:
    if part_id is not None:
        record = snapshot.get_object(part_id)
        if record.kind != "part":
            raise EditError(
                f"Object is not a schematic part: {part_id}",
                object_ids=[part_id],
            )
        return record, _resolved_element(snapshot, record)
    assert refdes is not None
    matches = [
        item
        for item in snapshot.objects.values()
        if item.kind == "part" and (item.refdes or "").casefold() == refdes.casefold()
    ]
    if not matches:
        raise ObjectNotFoundError(f"Schematic part was not found: {refdes}")
    if len(matches) > 1:
        raise AmbiguousSelectorError(
            f"RefDes {refdes!r} is shared by multiple parts; pass part_id instead",
            object_ids=[item.stable_id for item in matches],
        )
    return matches[0], _resolved_element(snapshot, matches[0])


def _locate_pin(document: DipTraceDocument, pin_element: ET.Element) -> tuple[str, int]:
    for part in document.container.findall("./Components/Part"):
        for index, candidate in enumerate(part.findall("./Pins/Pin")):
            if candidate is pin_element:
                return part.get("Id", ""), index
    raise EditError("Cannot resolve the owning part of a pin element")


def _element_stable_id(
    snapshot: DocumentSnapshot, element: ET.Element, fallback: str
) -> str:
    for stable, candidate in snapshot.elements.items():
        if candidate is element:
            return stable
    return fallback


def _apply_add_sheet(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: AddSheetOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    _require_schematic(document, "add_sheet")
    settings = document.container.find("./SheetSettings")
    if settings is None:
        settings = ET.Element("SheetSettings")
        document.container.insert(0, settings)
    sheets = settings.find("./Sheets")
    if sheets is None:
        sheets = ET.SubElement(settings, "Sheets")
    if any(
        (sheet.findtext("./Name") or "").casefold() == operation.name.casefold()
        for sheet in sheets.findall("./Sheet")
    ):
        raise AmbiguousSelectorError(f"A sheet named {operation.name!r} already exists")
    numeric_ids = [
        int(value)
        for sheet in sheets.findall("./Sheet")
        if (value := sheet.findtext("./Id") or "").isdigit()
    ]
    new_id = str(max(numeric_ids, default=-1) + 1)
    sheet = ET.SubElement(sheets, "Sheet")
    ET.SubElement(sheet, "Id").text = new_id
    ET.SubElement(sheet, "Name").text = operation.name
    ET.SubElement(sheet, "Type").text = operation.sheet_type
    stable = stable_id("sheet", document.source_type, f"xml:{new_id}")
    changed_ids.append(stable)
    target = ObjectRecord(
        stable_id=stable,
        kind="sheet",
        label=operation.name,
        name=operation.name,
    )
    return _operation_preview(
        index,
        operation.kind,
        [target],
        [],
        [{"id": stable, "sheet_id": new_id, "name": operation.name}],
        document,
    ), 1


def _import_place_part_library(
    document: DipTraceDocument,
    operation: PlacePartOperation,
) -> int:
    if operation.library_component_xml is None:
        return 0
    library = document.root.find("./Library[@Type='DipTrace-ComponentLibrary']")
    if library is None:
        raise EditError("Schematic has no embedded component library")
    components = library.find("./Components")
    if components is None:
        components = ET.SubElement(library, "Components")
    component = parse_xml_definition(operation.library_component_xml)
    if component.tag != "Component":
        raise EditError("Built-in component definition must be <Component>")
    style = component.get("ComponentStyle")
    if style != operation.component_style:
        raise EditError("Built-in component style does not match place_part")
    if any(
        item.get("ComponentStyle", "").casefold() == style.casefold()
        for item in components.findall("./Component")
    ):
        raise EditError(f"Embedded component style already exists: {style}")

    pattern_library = library.find("./Library[@Type='DipTrace-PatternLibrary']")
    if pattern_library is None:
        pattern_library = ET.Element(
            "Library", {"Type": "DipTrace-PatternLibrary", "Units": document.units}
        )
        library.insert(0, pattern_library)
    pad_styles = pattern_library.find("./PadStyles")
    if pad_styles is None:
        pad_styles = ET.SubElement(pattern_library, "PadStyles")
    patterns = pattern_library.find("./Patterns")
    if patterns is None:
        patterns = ET.SubElement(pattern_library, "Patterns")
    existing_pad_styles = {
        item.get("Name", "").casefold() for item in pad_styles.findall("./PadStyle")
    }
    existing_patterns = {
        item.get("PatternStyle", "").casefold()
        for item in patterns.findall("./Pattern")
    }
    parsed_pad_styles: list[ET.Element] = []
    for raw in operation.library_pad_style_xml:
        item = parse_xml_definition(raw)
        name = item.get("Name", "")
        if item.tag != "PadStyle" or not name or name.casefold() in existing_pad_styles:
            raise EditError("Built-in component contains an invalid or duplicate PadStyle")
        existing_pad_styles.add(name.casefold())
        parsed_pad_styles.append(item)
    parsed_patterns: list[ET.Element] = []
    for raw in operation.library_pattern_xml:
        item = parse_xml_definition(raw)
        pattern_style = item.get("PatternStyle", "")
        if (
            item.tag != "Pattern"
            or not pattern_style
            or pattern_style.casefold() in existing_patterns
        ):
            raise EditError("Built-in component contains an invalid or duplicate Pattern")
        existing_patterns.add(pattern_style.casefold())
        parsed_patterns.append(item)
    pad_styles.extend(parsed_pad_styles)
    patterns.extend(parsed_patterns)
    components.append(component)
    return 1 + len(parsed_pad_styles) + len(parsed_patterns)


def _apply_place_part(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: PlacePartOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    _require_schematic(document, "place_part")
    _require_sheet(document, operation.sheet)
    existing = [
        item
        for item in snapshot.objects.values()
        if item.kind == "part" and (item.refdes or "").casefold() == operation.refdes.casefold()
    ]
    if existing and not operation.allow_shared_refdes:
        raise AmbiguousSelectorError(
            f"RefDes already exists: {operation.refdes}",
            object_ids=[item.stable_id for item in existing],
        )
    library_patch_count = _import_place_part_library(document, operation)
    library_part = next(
        (
            part
            for component in document.root.findall("./Library/Components/Component")
            if component.get("ComponentStyle") == operation.component_style
            for part in component.findall("./Part")
            if part.get("Id") == str(operation.component_part)
        ),
        None,
    )
    # A native export always embeds its library; only a library-less synthetic document
    # may name a style freely.
    has_library = document.root.find("./Library/Components/Component") is not None
    if library_part is None and has_library:
        raise ObjectNotFoundError(
            f"Component style {operation.component_style!r} part {operation.component_part} "
            "is not in the document library; supply library_component_xml or use "
            "place_builtin_component",
            details={"resource": "library_component"},
        )
    library_pin_count = (
        len(library_part.findall("./Pins/Pin")) if library_part is not None else 0
    )
    if library_pin_count and operation.pin_count != library_pin_count:
        raise EditError(
            f"pin_count {operation.pin_count} does not match the library part, which has "
            f"{library_pin_count} pins",
            code="invalid_argument",
        )
    is_net_port = library_part is not None and library_part.get("PartType") == "Net Port"
    components = document.container.find("./Components")
    if components is None:
        components = ET.SubElement(document.container, "Components")
    part_id = _next_numeric_id(components.findall("./Part"))
    update_ids = [
        int(value)
        for part in components.findall("./Part")
        if (value := part.get("UpdateId", "")).lstrip("-").isdigit()
    ]
    update_id = str(max(update_ids, default=99) + 1)
    attributes = {
        "Id": part_id,
        "UpdateId": update_id,
        "ComponentStyle": operation.component_style,
        "ComponentPart": str(operation.component_part),
        "PartNumber": str(operation.part_number),
        "Sheet": str(operation.sheet),
        "X": f"{from_mm(operation.x, document.units):.9g}",
        "Y": f"{from_mm(operation.y, document.units):.9g}",
        "MarkingFontSize": "6",
        "MarkingFontSizeFloat": "6",
        "Locked": "N",
        "Selected": "N",
    }
    if operation.angle_deg:
        attributes["Angle"] = f"{math.radians(operation.angle_deg):.9g}"
    if is_net_port:
        attributes.update({"AllowParts": "N", "ShowNumbers": "Hide"})
    part = ET.SubElement(components, "Part", attributes)
    ET.SubElement(part, "RefDes").text = operation.refdes
    ET.SubElement(part, "PartRefDes").text = operation.part_refdes or str(
        operation.component_part + 1
    )
    ET.SubElement(part, "PartName").text = operation.part_name or "Part 1"
    ET.SubElement(part, "Value").text = operation.value
    ET.SubElement(part, "Name").text = operation.name or operation.component_style
    if library_part is not None:
        manufacturer = (library_part.findtext("./Manufacturer") or "").strip()
        datasheet = (library_part.findtext("./Datasheet") or "").strip()
        if manufacturer:
            ET.SubElement(part, "Manufacturer").text = manufacturer
        if datasheet:
            ET.SubElement(part, "Datasheet").text = datasheet
        fields = {
            (field.findtext("./Name") or "").strip(): field.findtext("./Text") or ""
            for field in library_part.findall("./AddFields/AddField")
            if (field.findtext("./Name") or "").strip()
        }
        if manufacturer and not any(name.casefold() in {"manufacturer", "mfr"} for name in fields):
            fields["Manufacturer"] = manufacturer
        _set_additional_fields(part, fields)
    common_marking = {
        "Show": "Common",
        "Align": "Common",
        "Horz": "Center",
        "Vert": "Center",
        "X": "0",
        "Y": "0",
        "Angle": "0",
    }
    if is_net_port:
        ET.SubElement(
            part,
            "RefDesMarking",
            {**common_marking, "Show": "Hide", "ShowPart": "Common"},
        )
        ET.SubElement(
            part,
            "NameMarking",
            {**common_marking, "Show": "Show", "ShowPart": "Hide"},
        )
        for tag in ("ValueMarking", "ManufacturerMarking", "DatasheetMarking"):
            ET.SubElement(part, tag, {**common_marking, "Show": "Hide"})
    else:
        ET.SubElement(part, "RefDesMarking", {**common_marking, "ShowPart": "Common"})
        ET.SubElement(part, "ValueMarking", common_marking)
    pins = ET.SubElement(part, "Pins")
    for _ in range(operation.pin_count):
        ET.SubElement(pins, "Pin", {"NetId": "-1", "NotConnected": "N"})
    stable = stable_id("part", document.source_type, f"xml:{part_id}")
    changed_ids.append(stable)
    target = ObjectRecord(
        stable_id=stable,
        kind="part",
        label=operation.refdes,
        refdes=operation.refdes,
        name=operation.name or operation.component_style,
        value=operation.value or None,
        position=Point(operation.x, operation.y).as_dict(),
    )
    return _operation_preview(
        index,
        operation.kind,
        [target],
        [],
        [
            {
                "id": stable,
                "refdes": operation.refdes,
                "component_style": operation.component_style,
                "pin_count": operation.pin_count,
                "position": Point(operation.x, operation.y).as_dict(),
            }
        ],
        document,
    ), 1 + library_patch_count


def _apply_connect_pins(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: ConnectPinsOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    _require_schematic(document, "connect_pins")
    nets = document.container.find("./Nets")
    if nets is None:
        nets = ET.SubElement(document.container, "Nets")
    net_element = _schematic_net_element(document, operation.net)
    created_net = False
    patch_count = 0
    if net_element is None:
        net_id = _next_numeric_id(nets.findall("./Net"))
        net_element = ET.SubElement(
            nets,
            "Net",
            {"Id": net_id, "NetClass": "0", "Locked": "N", "Enabled": "Y"},
        )
        ET.SubElement(net_element, "Name").text = operation.net.removeprefix("name:")
        ET.SubElement(net_element, "Pins")
        ET.SubElement(net_element, "Wires")
        created_net = True
        patch_count += 1
    else:
        net_id = net_element.get("Id", "")
        if net_element.get("Enabled", "Y") == "N":
            raise EditError(f"Net is disabled: {operation.net}", code="connectivity_conflict")
    net_pins = net_element.find("./Pins")
    if net_pins is None:
        net_pins = ET.SubElement(net_element, "Pins")
    before: list[dict[str, Any]] = []
    after: list[dict[str, Any]] = []
    targets: list[ObjectRecord] = []
    for endpoint in operation.pins:
        record, part_element = _resolve_part(
            snapshot, refdes=endpoint.refdes, part_id=endpoint.part_id
        )
        targets.append(record)
        part_xml_id = part_element.get("Id", "")
        part_pins = part_element.findall("./Pins/Pin")
        if endpoint.pin >= len(part_pins):
            raise EditError(
                f"Pin index {endpoint.pin} is out of range for {record.label or record.stable_id} "
                f"({len(part_pins)} pins)",
                object_ids=[record.stable_id],
            )
        pin_element = part_pins[endpoint.pin]
        pin_stable = _element_stable_id(
            snapshot, pin_element, f"{record.stable_id}:pin:{endpoint.pin}"
        )
        current_net = pin_element.get("NetId", "-1")
        before.append(
            {
                "id": pin_stable,
                "refdes": record.refdes,
                "pin": endpoint.pin,
                "net": current_net,
            }
        )
        after.append(
            {
                "id": pin_stable,
                "refdes": record.refdes,
                "pin": endpoint.pin,
                "net": net_id,
            }
        )
        if current_net == net_id:
            continue
        if current_net not in {"", "-1"}:
            if not operation.allow_reconnect:
                raise EditError(
                    f"Pin {record.refdes or record.stable_id}:{endpoint.pin} is already "
                    f"connected to net {current_net}; pass allow_reconnect=true to move it",
                    code="connectivity_conflict",
                    object_ids=[record.stable_id],
                )
            old_net = document.container.find(f"./Nets/Net[@Id='{current_net}']")
            old_pins = old_net.find("./Pins") if old_net is not None else None
            if old_pins is not None:
                for item in list(old_pins.findall("./Item")):
                    if item.get("Part") == part_xml_id and item.get("Pin") == str(
                        endpoint.pin
                    ):
                        old_pins.remove(item)
                        patch_count += 1
        pin_element.set("NetId", net_id)
        pin_element.set("NotConnected", "N")
        patch_count += 1
        if not any(
            item.get("Part") == part_xml_id and item.get("Pin") == str(endpoint.pin)
            for item in net_pins.findall("./Item")
        ):
            ET.SubElement(net_pins, "Item", {"Part": part_xml_id, "Pin": str(endpoint.pin)})
            patch_count += 1
        changed_ids.append(pin_stable)
    if created_net:
        changed_ids.append(stable_id("net", document.source_type, f"xml:{net_id}"))
    return _operation_preview(
        index, operation.kind, targets, before, after, document
    ), patch_count


def _apply_disconnect_pins(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: DisconnectPinsOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    _require_schematic(document, "disconnect_pins")
    targets = _select_records(snapshot, operation.selector, {"pin"})
    before: list[dict[str, Any]] = []
    after: list[dict[str, Any]] = []
    patch_count = 0
    for record in targets:
        pin_element = _resolved_element(snapshot, record)
        current_net = pin_element.get("NetId", "-1")
        before.append({"id": record.stable_id, "net": current_net})
        after.append({"id": record.stable_id, "net": "-1"})
        if current_net in {"", "-1"}:
            continue
        part_xml_id, pin_index = _locate_pin(document, pin_element)
        pin_element.set("NetId", "-1")
        patch_count += 1
        old_net = document.container.find(f"./Nets/Net[@Id='{current_net}']")
        old_pins = old_net.find("./Pins") if old_net is not None else None
        if old_pins is not None:
            for item in list(old_pins.findall("./Item")):
                if item.get("Part") == part_xml_id and item.get("Pin") == str(pin_index):
                    old_pins.remove(item)
                    patch_count += 1
        changed_ids.append(record.stable_id)
    return _operation_preview(
        index, operation.kind, targets, before, after, document
    ), patch_count


def _net_of_wire(document: DipTraceDocument, wire: ET.Element) -> ET.Element | None:
    for net in document.container.findall("./Nets/Net"):
        if any(candidate is wire for candidate in net.findall("./Wires/Wire")):
            return net
    return None


def _wire_endpoint_attributes(
    index_suffix: int,
    endpoint: WireEndpoint,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    net_element: ET.Element,
    sheet: int,
) -> dict[str, str]:
    attributes = {
        f"Connected{index_suffix}": endpoint.type,
        f"Bus{index_suffix}": "-1",
    }
    if endpoint.type == "Free":
        attributes[f"Object{index_suffix}"] = "-1"
        attributes[f"SubObject{index_suffix}"] = "-1"
        return attributes
    if endpoint.type == "Pin":
        record, part_element = _resolve_part(
            snapshot, refdes=endpoint.refdes, part_id=endpoint.part_id
        )
        if part_element.get("Sheet", "0") != str(sheet):
            raise EditError("Wire endpoints must belong to the requested sheet")
        part_pins = part_element.findall("./Pins/Pin")
        assert endpoint.pin is not None
        if endpoint.pin >= len(part_pins):
            raise EditError(
                f"Pin index {endpoint.pin} is out of range for "
                f"{record.label or record.stable_id} ({len(part_pins)} pins)",
                object_ids=[record.stable_id],
            )
        net_id = net_element.get("Id", "")
        if part_pins[endpoint.pin].get("NetId", "-1") != net_id:
            raise EditError(
                f"Pin {record.refdes or record.stable_id}:{endpoint.pin} does not belong "
                "to the wire net; connect it first",
                code="connectivity_conflict",
                object_ids=[record.stable_id],
            )
        attributes[f"Object{index_suffix}"] = part_element.get("Id", "")
        attributes[f"SubObject{index_suffix}"] = str(endpoint.pin)
        return attributes
    assert endpoint.wire_id is not None
    target = snapshot.get_object(endpoint.wire_id)
    if target.kind != "wire":
        raise EditError(
            f"Object is not a schematic wire: {endpoint.wire_id}",
            object_ids=[endpoint.wire_id],
        )
    wire_element = _resolved_element(snapshot, target)
    if wire_element.get("Sheet", "0") != str(sheet):
        raise EditError("Wire endpoints must belong to the requested sheet")
    if _net_of_wire(document, wire_element) is not net_element:
        raise EditError(
            "A wire endpoint can only reference a wire of the same net",
            code="connectivity_conflict",
            object_ids=[endpoint.wire_id],
        )
    point_count = len(wire_element.findall("./Points/Point"))
    point_index = endpoint.point_index if endpoint.point_index is not None else point_count - 1
    if point_count == 0 or point_index >= point_count:
        raise EditError(
            f"Wire point index {point_index} is out of range ({point_count} points)",
            object_ids=[endpoint.wire_id],
        )
    attributes[f"Object{index_suffix}"] = wire_element.get("Id", "")
    attributes[f"SubObject{index_suffix}"] = str(point_index)
    attributes[f"Bus{index_suffix}"] = net_element.get("Id", "")
    return attributes


def _apply_add_wire(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: AddWireOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    _require_schematic(document, "add_wire")
    _require_sheet(document, operation.sheet)
    net_element = _schematic_net_element(document, operation.net)
    if net_element is None:
        raise ObjectNotFoundError(f"Net was not found: {operation.net}")
    wires = net_element.find("./Wires")
    if wires is None:
        wires = ET.SubElement(net_element, "Wires")
    wire_id = _next_numeric_id(wires.findall("./Wire"))
    attributes = {
        "Id": wire_id,
        "Sheet": str(operation.sheet),
        **_wire_endpoint_attributes(
            1, operation.start, document, snapshot, net_element, operation.sheet
        ),
        **_wire_endpoint_attributes(
            2, operation.end, document, snapshot, net_element, operation.sheet
        ),
        "HiddenPower": "Y" if operation.hidden_power else "N",
        "CanUnhide": "N",
        "Arrows": "None",
        "Group": "-1",
        "Selected": "N",
    }
    wire = ET.SubElement(wires, "Wire", attributes)
    points = ET.SubElement(wire, "Points")
    previous: tuple[float, float] | None = None
    for point in operation.points:
        if previous is None:
            direction = "-1"
        else:
            dx = point.x - previous[0]
            dy = point.y - previous[1]
            dx_zero = math.isclose(dx, 0.0, abs_tol=1e-6)
            dy_zero = math.isclose(dy, 0.0, abs_tol=1e-6)
            if not dx_zero and dy_zero:
                direction = "0"
            elif not dy_zero and dx_zero:
                direction = "1"
            else:
                direction = "-1"
        previous = (point.x, point.y)
        ET.SubElement(
            points,
            "Point",
            {
                "X": f"{from_mm(point.x, document.units):.9g}",
                "Y": f"{from_mm(point.y, document.units):.9g}",
                "Dir": direction,
            },
        )
    stable = stable_id("wire", document.source_type, f"xml:{wire_id}")
    changed_ids.append(stable)
    target = ObjectRecord(
        stable_id=stable,
        kind="wire",
        label=f"{net_element.findtext('./Name') or ''} wire {wire_id}",
        xml_id=wire_id,
        net_id=net_element.get("Id") or None,
        net_name=net_element.findtext("./Name") or "",
    )
    return _operation_preview(
        index,
        operation.kind,
        [target],
        [],
        [
            {
                "id": stable,
                "net": operation.net,
                "point_count": len(operation.points),
                "start": operation.start.model_dump(mode="json"),
                "end": operation.end.model_dump(mode="json"),
            }
        ],
        document,
    ), 1


def _apply_delete_wire(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: DeleteWireOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    _require_schematic(document, "delete_wire")
    targets = _select_records(snapshot, operation.selector, {"wire"})
    before: list[dict[str, Any]] = []
    after: list[dict[str, Any]] = []
    patch_count = 0
    for record in targets:
        wire_element = _resolved_element(snapshot, record)
        before.append({"id": record.stable_id, "attributes": dict(wire_element.attrib)})
        after.append({"id": record.stable_id, "deleted": True})
        net_element: ET.Element | None = None
        net_ids = record.relationships.get("net", [])
        if net_ids:
            net_element = snapshot.elements.get(net_ids[0])
        if net_element is None:
            net_element = _net_of_wire(document, wire_element)
        wires = net_element.find("./Wires") if net_element is not None else None
        if wires is None or wire_element not in list(wires):
            raise EditError(
                "Cannot resolve the parent net of the wire",
                object_ids=[record.stable_id],
            )
        wires.remove(wire_element)
        changed_ids.append(record.stable_id)
        patch_count += 1
    return _operation_preview(
        index, operation.kind, targets, before, after, document
    ), patch_count


def _apply_add_net_label(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: AddNetLabelOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    _require_schematic(document, "add_net_label")
    _require_sheet(document, operation.sheet)
    net_element = _schematic_net_element(document, operation.net)
    if net_element is None:
        raise ObjectNotFoundError(f"Net was not found: {operation.net}")
    shapes = document.container.find("./Shapes")
    if shapes is None:
        shapes = ET.SubElement(document.container, "Shapes")
    shape_id = _next_numeric_id(shapes.findall("./Shape"))
    shape = ET.SubElement(
        shapes,
        "Shape",
        {
            "Enabled": "Y",
            "Id": shape_id,
            "Type": "Text",
            "Sheet": str(operation.sheet),
            "Angle": "0",
            "HorzAlign": operation.horizontal_align,
            "VertAlign": "Bottom",
            "TextAlign": operation.horizontal_align,
            "FontVector": "Y",
            "FontSize": str(operation.font_size),
            "FontWidth": "-2",
            "FontScale": "1",
            "LineSpacing": "1.2",
            "NetId": net_element.get("Id", ""),
            "BusId": "-1",
            "Group": "-1",
            "Selected": "N",
            "Locked": "N",
        },
    )
    points = ET.SubElement(shape, "Points")
    ET.SubElement(
        points,
        "Point",
        {
            "X": f"{from_mm(operation.x, document.units):.9g}",
            "Y": f"{from_mm(operation.y, document.units):.9g}",
        },
    )
    lines = ET.SubElement(shape, "TextLines")
    label_text = operation.text or net_element.findtext("./Name") or ""
    ET.SubElement(lines, "TextLine").text = label_text
    stable = stable_id("net-label", document.source_type, f"xml:{shape_id}")
    changed_ids.append(stable)
    target = ObjectRecord(
        stable_id=stable,
        kind="net_label",
        label=label_text,
        name=label_text,
        net_id=net_element.get("Id") or None,
        net_name=net_element.findtext("./Name") or "",
        position=Point(operation.x, operation.y).as_dict(),
    )
    return _operation_preview(
        index,
        operation.kind,
        [target],
        [],
        [
            {
                "id": stable,
                "net": operation.net,
                "text": label_text,
                "position": Point(operation.x, operation.y).as_dict(),
            }
        ],
        document,
    ), 1


def _apply_set_panelization(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: SetPanelizationOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    _require_pcb(document, "set_panelization")

    def dim(value_mm: float) -> str:
        return f"{from_mm(value_mm, document.units):.9g}"

    panel = document.container.find("./Panel")
    patch_count = 0
    created = False
    if panel is None:
        panel = ET.Element("Panel")
        outline = document.container.find("./BoardOutline")
        if outline is not None:
            document.container.insert(list(document.container).index(outline) + 1, panel)
        else:
            document.container.insert(0, panel)
        created = True
        patch_count += 1
    rails = (operation.rail_left, operation.rail_right, operation.rail_top, operation.rail_bottom)
    attributes = {
        "Type": operation.panel_type,
        "Columns": str(operation.columns),
        "Rows": str(operation.rows),
        "ColumnSpacing": dim(operation.column_spacing),
        "RowSpacing": dim(operation.row_spacing),
        "PanelizeSingle": "N",
        "RailShow": "Y" if any(value > 0 for value in rails) else "N",
        "RailLeft": dim(operation.rail_left),
        "RailRight": dim(operation.rail_right),
        "RailTop": dim(operation.rail_top),
        "RailBottom": dim(operation.rail_bottom),
        "TabWidth": dim(operation.tab_width),
        "TabRadius": dim(operation.tab_radius),
        "TabStep": dim(operation.tab_step),
        "HoleDiam": dim(operation.hole_diameter),
        "HoleStep": dim(operation.hole_step),
        "HoleInset": dim(operation.hole_inset),
        "HoleKeepout": dim(operation.hole_keepout),
        "TabsDone": "N",
        "CombinedRadius": dim(operation.combined_radius),
        "KeepMaterial": "Y" if operation.keep_material else "N",
        "BorderTabs": str(operation.border_tabs),
    }
    before_attributes = dict(panel.attrib)
    for name, rendered in attributes.items():
        if panel.get(name) != rendered:
            panel.set(name, rendered)
            if not created:
                patch_count += 1
    # Manual tab coordinates belong to the previous layout; let DipTrace
    # recompute them from the new parameters (TabsDone="N").
    for child_tag in ("HorzTabsX", "VertTabsY"):
        child = panel.find(f"./{child_tag}")
        if child is not None:
            panel.remove(child)
            patch_count += 1
    stable = stable_id("panel", document.source_type, "xml:panel")
    changed_ids.append(stable)
    target = ObjectRecord(stable_id=stable, kind="panel", label="Panelization")
    before = [] if created else [{"id": stable, "attributes": before_attributes}]
    return _operation_preview(
        index,
        operation.kind,
        [target],
        before,
        [{"id": stable, "attributes": attributes}],
        document,
    ), patch_count


def _apply_clear_panelization(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: ClearPanelizationOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    _require_pcb(document, "clear_panelization")
    panel = document.container.find("./Panel")
    if panel is None:
        raise ObjectNotFoundError("The document has no panelization settings")
    before_attributes = dict(panel.attrib)
    document.container.remove(panel)
    stable = stable_id("panel", document.source_type, "xml:panel")
    changed_ids.append(stable)
    target = ObjectRecord(stable_id=stable, kind="panel", label="Panelization")
    return _operation_preview(
        index,
        operation.kind,
        [target],
        [{"id": stable, "attributes": before_attributes}],
        [{"id": stable, "deleted": True}],
        document,
    ), 1


def _apply_add_copper_pours(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: AddCopperPoursOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    _require_pcb(document, "add_copper_pours")
    pour_count, via_count = apply_copper_pours(
        document,
        net=operation.net,
        layers=operation.layers,
        clearance_mm=operation.clearance_mm,
        board_clearance_mm=operation.board_clearance_mm,
        spoke_width_mm=operation.spoke_width_mm,
        stitch_pitch_mm=operation.stitch_pitch_mm,
        stitch_edge_mm=operation.stitch_edge_mm,
        extra_vias=[Point(item["x"], item["y"]) for item in operation.extra_vias],
    )
    stable = stable_id("copper-pours", document.source_type, operation.net)
    changed_ids.append(stable)
    target = ObjectRecord(stable_id=stable, kind="copper_pour", label=operation.net)
    return _operation_preview(
        index,
        operation.kind,
        [target],
        [],
        [{"id": stable, "pour_count": pour_count, "stitch_via_count": via_count}],
        document,
    ), pour_count + via_count


def _apply_delete_copper_pours(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: DeleteCopperPoursOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    _require_pcb(document, "delete_copper_pours")
    board = document.container
    net = next(
        (
            item
            for item in board.findall("./Nets/Net")
            if (item.findtext("./Name") or "").casefold() == operation.net.casefold()
        ),
        None,
    )
    if net is None:
        raise ObjectNotFoundError(f"Net was not found: {operation.net}")
    net_id = net.get("Id", "")
    layer_ids: set[str] | None = None
    if operation.layers is not None:
        layers = board.findall("./CopperLayers/Lay")
        layer_ids = {
            unique_named(layers, value, "layer").get("Id", "") for value in operation.layers
        }
    pours = board.find("./CopperPours")
    removed = [
        item
        for item in (pours.findall("./CopperPour") if pours is not None else [])
        if item.get("NetId") == net_id and (layer_ids is None or item.get("Lay") in layer_ids)
    ]
    if not removed:
        raise ObjectNotFoundError(f"No copper pour of net {operation.net} matches the request")
    for item in removed:
        assert pours is not None
        pours.remove(item)
    via_count = 0
    components = board.find("./Components")
    if operation.remove_stitching_vias and components is not None:
        for component in list(components):
            if component.findtext("./Name") == STITCH_VIA_NAME and any(
                pad.get("NetId") == net_id for pad in component.findall("./Pads/Pad")
            ):
                components.remove(component)
                via_count += 1
    stable = stable_id("copper-pours", document.source_type, operation.net)
    changed_ids.append(stable)
    target = ObjectRecord(stable_id=stable, kind="copper_pour", label=operation.net)
    return _operation_preview(
        index,
        operation.kind,
        [target],
        [{"id": stable, "pour_count": len(removed), "stitch_via_count": via_count}],
        [{"id": stable, "deleted": True}],
        document,
    ), len(removed) + via_count


def _apply_set_copper_pour_boundary(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: SetCopperPourBoundaryOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    _require_pcb(document, "set_copper_pour_boundary")
    board = document.container
    net = next(
        (
            item
            for item in board.findall("./Nets/Net")
            if (item.findtext("./Name") or "").casefold() == operation.net.casefold()
        ),
        None,
    )
    if net is None:
        raise ObjectNotFoundError(f"Net was not found: {operation.net}")
    layer_id = unique_named(board.findall("./CopperLayers/Lay"), operation.layer, "layer").get(
        "Id", ""
    )
    if any(set(item) != {"x", "y"} for item in operation.points):
        raise EditError("Each boundary point is {x, y} in mm")

    def box(pour: ET.Element) -> list[float]:
        xs = [xml_number_mm(document, item, "X") for item in pour.findall("./Points/Point")]
        ys = [xml_number_mm(document, item, "Y") for item in pour.findall("./Points/Point")]
        return [min(xs), min(ys), max(xs), max(ys)] if xs else []

    found = [
        pour
        for pour in board.findall("./CopperPours/CopperPour")
        if pour.get("NetId") == net.get("Id", "")
        and pour.get("Lay") == layer_id
        and len(box(pour)) == 4
        and all(
            abs(have - want) <= 0.01
            for have, want in zip(box(pour), operation.box, strict=True)
        )
    ]
    if len(found) != 1:
        raise ObjectNotFoundError(
            f"{len(found)} copper pours of net {operation.net} on {operation.layer} "
            "have this bounding box; one is needed"
        )
    points = found[0].find("./Points")
    assert points is not None
    before = [dict(item.attrib) for item in points]
    for item in list(points):
        points.remove(item)
    for point in operation.points:
        ET.SubElement(
            points,
            "Point",
            {
                "X": f"{from_mm(point['x'], document.units):.9g}",
                "Y": f"{from_mm(point['y'], document.units):.9g}",
            },
        )
    stable = stable_id("copper-pours", document.source_type, operation.net)
    changed_ids.append(stable)
    target = ObjectRecord(stable_id=stable, kind="copper_pour", label=operation.net)
    return _operation_preview(
        index,
        operation.kind,
        [target],
        [{"id": stable, "points": before}],
        [{"id": stable, "points": [dict(item.attrib) for item in points]}],
        document,
    ), 1


def _apply_set_board_outline(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: SetBoardOutlineOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    _require_pcb(document, "set_board_outline")
    assert snapshot.board is not None
    outline = document.container.find("./BoardOutline")
    points = outline.find("./Points") if outline is not None else None
    if outline is None or points is None:
        raise ObjectNotFoundError("The document has no board outline to replace")
    if outline.get("Locked", "N") == "Y":
        raise EditError("The board outline is locked", code="locked_object")
    polygon = [Point(item["x"], item["y"]) for item in operation.points]
    previous = [
        Point(xml_number_mm(document, item, "X"), xml_number_mm(document, item, "Y"))
        for item in points.findall("./Point")
    ]
    board = snapshot.board

    def contained(record: ObjectRecord, shape: list[Point]) -> bool:
        assert record.bbox is not None
        return all(
            point_in_polygon(Point(x, y), shape)
            for x in (record.bbox["min_x"], record.bbox["max_x"])
            for y in (record.bbox["min_y"], record.bbox["max_y"])
        )

    # An edge connector may overhang on purpose; only what the old outline held must stay.
    outside = [
        record.stable_id
        for record in (
            board.components + board.pads + board.vias + board.holes
            + board.testpoints + board.traces + board.copper_pours
        )
        if record.bbox is not None
        and contained(record, previous)
        and not contained(record, polygon)
    ]  # fmt: skip
    if outside:
        raise GeometryError(
            "The new outline cuts off objects the current outline contains; move them "
            "or delete the pours first",
            object_ids=outside[:50],
        )
    before = [dict(item.attrib) for item in points.findall("./Point")]
    for item in list(points):
        points.remove(item)
    for point in polygon:
        ET.SubElement(
            points,
            "Point",
            {
                "X": f"{from_mm(point.x, document.units):.9g}",
                "Y": f"{from_mm(point.y, document.units):.9g}",
            },
        )
    stable = stable_id("board-outline", document.source_type, "xml:outline")
    changed_ids.append(stable)
    target = ObjectRecord(stable_id=stable, kind="board_outline", label="Board outline")
    return _operation_preview(
        index,
        operation.kind,
        [target],
        [{"id": stable, "points": before}],
        [{"id": stable, "points": [point.as_dict() for point in polygon]}],
        document,
    ), len(polygon)


def _apply_delete_parts(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: DeletePartsOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    if document.kind == "pcb":
        return _delete_board_parts(index, document, snapshot, operation, changed_ids)
    _require_schematic(document, "delete_parts")
    targets = _select_records(snapshot, operation.selector, {"part"})
    components = document.container.find("./Components")
    before: list[dict[str, Any]] = []
    after: list[dict[str, Any]] = []
    patch_count = 0
    for record in targets:
        part = _resolved_element(snapshot, record)
        part_id = part.get("Id", "")
        before.append({"id": record.stable_id, "refdes": record.refdes})
        after.append({"id": record.stable_id, "deleted": True})
        # Wires still attached to these pins are caught by the dangling-end check.
        for pins in document.container.findall("./Nets/Net/Pins"):
            for item in list(pins.findall("./Item")):
                if item.get("Part") == part_id:
                    pins.remove(item)
                    patch_count += 1
        assert components is not None
        components.remove(part)
        changed_ids.append(record.stable_id)
        patch_count += 1
    return _operation_preview(
        index, operation.kind, targets, before, after, document
    ), patch_count


def _trace_end(trace: ET.Element, end: str) -> tuple[float, float, str] | None:
    """Where a trace end is: its point and the layer of the segment that reaches it.

    Equal points only: DipTrace joins two traces where their ends are the same point.
    """
    points = trace.findall("./Points/Point")
    if len(points) < 2:
        return None
    point, segment = (points[0], points[1]) if end == "1" else (points[-1], points[-1])
    try:
        return float(point.get("X", "")), float(point.get("Y", "")), segment.get("Lay", "")
    except ValueError:
        return None


def _delete_board_parts(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: DeletePartsOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    """Remove components from a board. Their copper goes first: a trace is never left on air.

    A trace end on a pad of the part, where another trace of the net goes on, becomes a free end.
    """
    targets = _select_records(snapshot, operation.selector, {"component"})
    container = document.container
    components = container.find("./Components")
    nets = container.findall("./Nets/Net")
    before: list[dict[str, Any]] = []
    after: list[dict[str, Any]] = []
    patch_count = 0
    for record in targets:
        _ensure_unlocked(record, False)
        component = _resolved_element(snapshot, record)
        xml_id = component.get("Id", "")
        held: set[str] = set()
        kept: list[tuple[ET.Element, str]] = []  # ends another trace of the net goes on from
        for net in nets:
            traces = net.findall("./Traces/Trace")
            for trace in traces:
                for end in ("1", "2"):
                    if (trace.get(f"Connected{end}"), trace.get(f"Object{end}")) != ("Pad", xml_id):
                        continue
                    here = _trace_end(trace, end)
                    if here is not None and any(
                        _trace_end(other, side) == here
                        for other in traces
                        if other is not trace
                        for side in ("1", "2")
                    ):
                        kept.append((trace, end))
                    else:
                        held.add(net.findtext("./Name") or "")
        if held:
            names = ", ".join(sorted(held))
            raise GeometryError(
                f"traces of {names} end on {record.refdes}: remove that copper first",
                object_ids=[record.stable_id],
            )
        for trace, end in kept:
            for key, value in FREE.items():
                trace.set(f"{key}{end}", value)
            patch_count += 1
        for net in nets:
            pads = net.find("./Pads")
            for item in list(pads.findall("./Item")) if pads is not None else []:
                if item.get("Comp") == xml_id:
                    assert pads is not None
                    pads.remove(item)
                    patch_count += 1
        unpaired: list[str] = []
        for pair in container.findall("./DifferentialPairs/DifferentialPair"):
            points = pair.find("./PadPoints")
            gone = [
                point
                for point in (points.findall("./PadPoint") if points is not None else [])
                if xml_id in (point.get("PosComp"), point.get("NegComp"))
            ]
            if not gone:
                continue
            assert points is not None
            for point in gone:
                points.remove(point)
            for number, point in enumerate(points.findall("./PadPoint")):
                point.set("Id", str(number))
            # its Segments name pad points by number
            unpair_differential_pairs(container, {pair.get("PosNet", ""), pair.get("NegNet", "")})
            unpaired.append(pair.findtext("./Name") or "")
            patch_count += len(gone)
        before.append({"id": record.stable_id, "refdes": record.refdes})
        after.append({"id": record.stable_id, "deleted": True, "pad_points_removed_from": unpaired})
        assert components is not None
        components.remove(component)
        changed_ids.append(record.stable_id)
        patch_count += 1
    return _operation_preview(
        index, operation.kind, targets, before, after, document
    ), patch_count


def _apply_merge_nets(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: MergeNetsOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    """Source nets become part of the target: members, lines and every reference by net Id."""
    container = document.container
    nets = container.find("./Nets")

    def named(name: str) -> ET.Element:
        found = [
            net
            for net in (nets.findall("./Net") if nets is not None else [])
            if (net.findtext("./Name") or "") == name
        ]
        if len(found) != 1:
            error = AmbiguousSelectorError if found else ObjectNotFoundError
            raise error(f"Net was not found exactly once: {name}")
        if found[0].get("Locked") == "Y":
            raise LockedObjectError(f"Net is locked: {name}")
        return found[0]

    def child(net: ET.Element, tag: str) -> ET.Element:
        found = net.find(f"./{tag}")
        return ET.SubElement(net, tag) if found is None else found

    target = named(operation.target)
    sources = [named(name) for name in operation.sources]
    assert nets is not None
    board = document.kind == "pcb"
    members, lines, line = ("Pads", "Traces", "Trace") if board else ("Pins", "Wires", "Wire")
    target_id = target.get("Id", "")
    held = {tuple(sorted(item.attrib.items())) for item in child(target, members)}
    before: list[dict[str, Any]] = []
    patch_count = 0
    for net in sources:
        net_id = net.get("Id", "")
        # copies: the writer keeps the file's text around an element and cannot re-parent one
        items = list(child(net, members))
        for item in items:
            key = tuple(sorted(item.attrib.items()))
            if key not in held:
                held.add(key)
                child(target, members).append(copy.deepcopy(item))
        moved = [copy.deepcopy(element) for element in child(net, lines)]
        new_ids: dict[str, str] = {}
        for element in moved:
            new_id = _next_numeric_id(child(target, lines).findall(f"./{line}"))
            new_ids[element.get("Id", "")] = new_id
            element.set("Id", new_id)
            child(target, lines).append(element)
        for element in moved:
            for end in ("1", "2"):
                if element.get(f"Connected{end}") != line:
                    continue
                joined = new_ids.get(element.get(f"Object{end}", ""))
                if joined is None:
                    raise EditError(
                        f"A {line.lower()} of {net.findtext('./Name')} is attached to one the "
                        "net does not hold",
                        code="connectivity_conflict",
                    )
                element.set(f"Object{end}", joined)
                if not board:
                    element.set(f"Bus{end}", target_id)  # a wire end names its net there
        for element in container.iter():
            for attribute in ("NetId", "GndNetId"):
                if element.get(attribute) == net_id and element.tag != "Net":
                    element.set(attribute, target_id)
                    patch_count += 1
        nets.remove(net)
        name = net.findtext("./Name") or ""
        before.append({"net": name, members.lower(): len(items), lines.lower(): len(moved)})
        changed_ids.append(stable_id("net", document.source_type, f"xml:{net_id}"))
        patch_count += 1 + len(items) + len(moved)
    # a pair is two nets: one that names a net that is gone is no pair
    source_ids = {net.get("Id", "") for net in sources}
    pairs = container.find("./DifferentialPairs")
    removed_pairs: list[str] = []
    for pair in list(pairs) if pairs is not None else []:
        if {pair.get("PosNet"), pair.get("NegNet")} & source_ids:
            assert pairs is not None
            pairs.remove(pair)
            removed_pairs.append(pair.findtext("./Name") or "")
            patch_count += 1
    for number, pair in enumerate(list(pairs) if pairs is not None else []):
        pair.set("Id", str(number))
    if board:  # the traces that came are in none of the target pair's Segments
        unpair_differential_pairs(container, {target_id})
    stable = stable_id("net", document.source_type, f"xml:{target_id}")
    changed_ids.append(stable)
    record = ObjectRecord(stable_id=stable, kind="net", label=operation.target, xml_id=target_id)
    after = [
        {
            "id": stable,
            "net": operation.target,
            "merged": list(operation.sources),
            "removed_differential_pairs": removed_pairs,
        }
    ]
    return _operation_preview(index, operation.kind, [record], before, after, document), patch_count


def _apply_delete_net_labels(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: DeleteNetLabelsOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    _require_schematic(document, "delete_net_labels")
    net_element = _schematic_net_element(document, operation.net)
    if net_element is None:
        raise ObjectNotFoundError(f"Net was not found: {operation.net}")
    shapes = document.container.find("./Shapes")
    removed = [
        shape
        for shape in (shapes.findall("./Shape") if shapes is not None else [])
        if shape.get("Type") == "Text"
        and shape.get("NetId") == net_element.get("Id", "")
        and (operation.sheet is None or shape.get("Sheet") == str(operation.sheet))
    ]
    if not removed:
        raise ObjectNotFoundError(f"Net {operation.net} has no label matching the request")
    for shape in removed:
        assert shapes is not None
        shapes.remove(shape)
    stable = stable_id("net-labels", document.source_type, operation.net)
    changed_ids.append(stable)
    target = ObjectRecord(stable_id=stable, kind="net_label", label=operation.net)
    return _operation_preview(
        index,
        operation.kind,
        [target],
        [{"id": stable, "label_count": len(removed)}],
        [{"id": stable, "deleted": True}],
        document,
    ), len(removed)


def _apply_routing_dispatch(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: SemanticOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    preview, patches, routing_changed_ids = apply_routing_operation(
        index,
        document,
        snapshot,
        cast(RoutingOperation, operation),
    )
    changed_ids.extend(routing_changed_ids)
    return preview, patches


SEMANTIC_OPERATION_HANDLERS: dict[type[SemanticOperation], SemanticOperationHandler] = {
    MoveComponentsOperation: _adapt_semantic_handler(_apply_move_components),
    SetComponentValueOperation: _adapt_semantic_handler(_apply_set_component_value),
    RotateComponentsOperation: _adapt_semantic_handler(_apply_rotate_components),
    SetComponentSideOperation: _adapt_semantic_handler(_apply_component_side),
    SetComponentLockOperation: _adapt_semantic_handler(_apply_component_lock),
    SetComponentPropertiesOperation: _adapt_semantic_handler(_apply_component_properties),
    SetComponentPatternOperation: _adapt_semantic_handler(_apply_component_pattern),
    GroupComponentsOperation: _adapt_semantic_handler(_apply_group_components),
    UngroupComponentsOperation: _adapt_semantic_handler(_apply_ungroup_components),
    MoveBoardTextsOperation: _adapt_semantic_handler(_apply_move_texts),
    RotateBoardTextsOperation: _adapt_semantic_handler(_apply_rotate_texts),
    SetTextVisibilityOperation: _adapt_semantic_handler(_apply_text_visibility),
    SetTextStyleOperation: _adapt_semantic_handler(_apply_text_style),
    SetPinNoConnectOperation: _adapt_semantic_handler(_apply_pin_no_connect),
    RenameNetOperation: _adapt_semantic_handler(_apply_rename_net),
    UpdateNetClassRulesOperation: _adapt_semantic_handler(_apply_net_class_rules),
    AssignNetsToClassOperation: _adapt_semantic_handler(_apply_assign_nets_to_class),
    AddTestpointOperation: _adapt_semantic_handler(_apply_add_testpoint),
    MoveTestpointsOperation: _adapt_semantic_handler(_apply_move_components),
    RemoveTestpointsOperation: _adapt_semantic_handler(_apply_remove_testpoints),
    AddSheetOperation: _adapt_semantic_handler(_apply_add_sheet),
    PlacePartOperation: _adapt_semantic_handler(_apply_place_part),
    SyncSchematicToPcbOperation: _adapt_semantic_handler(_apply_sync_schematic_to_pcb),
    ConnectPinsOperation: _adapt_semantic_handler(_apply_connect_pins),
    DisconnectPinsOperation: _adapt_semantic_handler(_apply_disconnect_pins),
    AddWireOperation: _adapt_semantic_handler(_apply_add_wire),
    DeleteWireOperation: _adapt_semantic_handler(_apply_delete_wire),
    AddNetLabelOperation: _adapt_semantic_handler(_apply_add_net_label),
    SetPanelizationOperation: _adapt_semantic_handler(_apply_set_panelization),
    ClearPanelizationOperation: _adapt_semantic_handler(_apply_clear_panelization),
    AddCopperPoursOperation: _adapt_semantic_handler(_apply_add_copper_pours),
    DeleteCopperPoursOperation: _adapt_semantic_handler(_apply_delete_copper_pours),
    SetCopperPourBoundaryOperation: _adapt_semantic_handler(_apply_set_copper_pour_boundary),
    DeletePartsOperation: _adapt_semantic_handler(_apply_delete_parts),
    MergeNetsOperation: _adapt_semantic_handler(_apply_merge_nets),
    SetBoardOutlineOperation: _adapt_semantic_handler(_apply_set_board_outline),
    DeleteNetLabelsOperation: _adapt_semantic_handler(_apply_delete_net_labels),
    ApplyTraceEditsOperation: _adapt_semantic_handler(apply_trace_edits),
    JoinTraceEndsOperation: _adapt_semantic_handler(join_trace_ends),
}
for _routing_operation_type in ROUTING_OPERATION_TYPES:
    SEMANTIC_OPERATION_HANDLERS[_routing_operation_type] = _apply_routing_dispatch
