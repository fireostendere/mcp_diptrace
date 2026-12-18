"""Apply CAD-neutral trace edits (makePCB's ``makepcb.edits.v1``) to DipTrace traces.

A replace edit lays one run of a trace again: the consecutive segments of a net on one
layer through ``old`` (either direction) become segments through ``new``; the trace's
other points, its end records, vias and widths stay. A remove edit deletes such a run,
an add edit draws a new trace, a move edit turns and shifts a part (its traces stay for
the edits that follow). A run never passes a via or a point other copper of the
net meets, and stays inside one trace. Any edit that does not fit refuses the whole
file, naming the edit.
"""

from __future__ import annotations

import math
import xml.etree.ElementTree as ET
from typing import Any

from .adapters import DocumentSnapshot, build_snapshot, stable_id
from .domain import ObjectRecord
from .errors import (
    AmbiguousSelectorError,
    DipTraceMcpError,
    GeometryError,
    LockedObjectError,
    ObjectNotFoundError,
)
from .geometry import Point, distance, from_mm, point_in_polygon
from .geometry_backend import point_to_shape_distance
from .numeric_inputs import xml_number_mm
from .operations import (
    AddTraceEdit,
    ApplyTraceEditsOperation,
    MovePartEdit,
    RemoveTraceEdit,
    ReplaceTraceEdit,
    TraceEditVia,
)
from .routing import pad_on_layer
from .routing_compiler import (
    _element,
    _ensure_net_unlocked,
    _net,
    _next_id,
    _prune_satisfied_ratlines,
    _restore_trace_ratline,
    _validate_path,
    _validate_via_pad_clearance,
    require_routing_layer,
    resolve_copper_layer,
    unpair_differential_pairs,
)
from .via_styles import resolve_via_span, validate_via_geometry
from .xml_document import DipTraceDocument

MATCH = 1e-4  # an edit point matches a file point (makePCB rounds to 0.1 um)
CENTRE = 1e-3  # a moved end lands on a pad or via centre
FREE = {"Connected": "Free", "Object": "-1", "SubObject": "-1", "Point": "-1"}


def apply_trace_edits(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: ApplyTraceEditsOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    patches = 0
    summary: list[dict[str, Any]] = []
    # via marks before any edit: a via a remove edit names may already have gone with a run an
    # earlier edit removed
    at_start: dict[str, list[Point]] = {}
    for edit in operation.edits:
        if isinstance(edit, RemoveTraceEdit) and edit.vias and edit.net not in at_start:
            at_start[edit.net] = _via_marks(document, _element(snapshot, _net(snapshot, edit.net)))
    for number, edit in enumerate(operation.edits):
        if number:  # later edits are checked against the copper the earlier ones laid
            snapshot = build_snapshot(document)
        try:
            if isinstance(edit, MovePartEdit):
                changed_ids.append(_move(document, snapshot, edit))
                patches += 3
                summary.append({"edit": number, "op": edit.op, "ref": edit.ref})
                continue
            if isinstance(edit, AddTraceEdit):
                trace_xml_id, count = _add(document, snapshot, edit)
            elif isinstance(edit, RemoveTraceEdit):
                trace_xml_id, count = _remove_edit(
                    document, snapshot, edit, at_start.get(edit.net, [])
                )
            else:
                trace_xml_id, count = _replace(document, snapshot, edit, edit.old, edit.new)
        except DipTraceMcpError as exc:
            exc.args = (f"{_label(number, edit)}: {exc}",)
            exc.details = {**exc.details, "edit": number}
            raise
        net = _net(snapshot, edit.net)
        changed_ids.append(net.stable_id)
        if trace_xml_id:
            changed_ids.append(
                stable_id("trace", document.source_type, net.stable_id, f"xml:{trace_xml_id}")
            )
        patches += count
        summary.append({"edit": number, "op": edit.op, "net": edit.net, "trace": trace_xml_id})
    patches += _number_traces(document)
    removed, renumbered = _prune_satisfied_ratlines(document)
    preview = {
        "index": index,
        "kind": operation.kind,
        "target_ids": sorted(set(changed_ids)),
        "before": {"edit_count": len(operation.edits)},
        "after": {"edits": summary, "removed_ratline_count": removed},
        "source_sha256": document.sha256,
    }
    return preview, patches + removed + renumbered


def _label(
    number: int, edit: ReplaceTraceEdit | RemoveTraceEdit | AddTraceEdit | MovePartEdit
) -> str:
    if isinstance(edit, MovePartEdit):
        return f"Trace edit {number} (move {edit.ref})"
    points = edit.old if isinstance(edit, ReplaceTraceEdit) else edit.points or edit.vias or []
    where = "" if isinstance(edit, AddTraceEdit) or edit.layer is None else f" on {edit.layer}"
    x, y = points[0]
    return f"Trace edit {number} ({edit.op} {edit.net}{where} from ({x:g}, {y:g}))"


def _coordinate(document: DipTraceDocument, value_mm: float) -> str:
    return f"{from_mm(round(value_mm, 4), document.units):.9g}"


def _point(document: DipTraceDocument, element: ET.Element) -> Point:
    return Point(xml_number_mm(document, element, "X"), xml_number_mm(document, element, "Y"))


def _set_point(document: DipTraceDocument, element: ET.Element, point: Point) -> None:
    element.set("X", _coordinate(document, point.x))
    element.set("Y", _coordinate(document, point.y))


def _set_end(trace: ET.Element, end: str, record: dict[str, str]) -> None:
    for key, value in record.items():
        trace.set(f"{key}{end}", value)


def _end(trace: ET.Element, end: str) -> dict[str, str]:
    return {key: trace.get(f"{key}{end}", "-1") for key in FREE}


def _has_via(element: ET.Element) -> bool:
    return element.get("ViaStyle") not in (None, "", "-1")


def _find_run(
    document: DipTraceDocument, net: ET.Element, layer_id: str, old: list[Point]
) -> tuple[ET.Element, int, int, bool] | None:
    """The first trace holding the run (trace, first index, last index, reversed)."""
    count = len(old)
    for trace in net.findall("./Traces/Trace"):
        elements = trace.findall("./Points/Point")
        points = [_point(document, element) for element in elements]
        for low in range(len(points) - count + 1):
            window = points[low : low + count]
            if not all(
                elements[low + j].get("Lay") == layer_id and elements[low + j].get("Arc") != "Y"
                for j in range(1, count)
            ):
                continue
            for reverse in (False, True):
                want = old[::-1] if reverse else old
                if all(distance(p, q) <= MATCH for p, q in zip(window, want, strict=True)):
                    return trace, low, low + count - 1, reverse
    return None


def _references(net: ET.Element, trace: ET.Element) -> list[tuple[ET.Element, str]]:
    """Trace ends of the net that DipTrace attaches to this trace: Object is the net's Id,
    SubObject the trace's Id, Point the vertex."""
    net_id, trace_id = net.get("Id"), trace.get("Id")
    return [
        (other, end)
        for other in net.findall("./Traces/Trace")
        for end in ("1", "2")
        if other.get(f"Connected{end}") == "Trace"
        and other.get(f"Object{end}") == net_id
        and other.get(f"SubObject{end}") == trace_id
    ]


def _reference_indices(references: list[tuple[ET.Element, str]]) -> set[int]:
    values = (other.get(f"Point{end}", "") for other, end in references)
    return {int(value) for value in values if value.isdigit()}


def _check_run(
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    net: ObjectRecord,
    net_element: ET.Element,
    trace: ET.Element,
    low: int,
    high: int,
    removing: bool = False,
    pair_ok: bool = False,
) -> None:
    """A run an edit may change. A run that is only removed may pass via marks and other copper of
    its net
    between its ends: what it joined is the edits' to join again, and the gates judge the result."""
    elements = trace.findall("./Points/Point")
    # pair membership is the board's <DifferentialPairs>: DipTrace also writes PairPoint on points
    # of ordinary
    # traces (1018 of 5613 points on the KVM board, none of them in a pair), so it cannot tell a
    # pair's trace
    pair_nets = {
        item.get(key, "")
        for item in document.container.findall("./DifferentialPairs/DifferentialPair")
        for key in ("PosNet", "NegNet")
    }
    if net_element.get("Id", "") in pair_nets and not pair_ok:
        raise GeometryError("the trace belongs to a differential pair")
    inner = [_point(document, element) for element in elements[low + 1 : high]]
    if removing:
        return
    for element, point in zip(elements[low + 1 : high], inner, strict=True):
        if _has_via(element):
            raise GeometryError(f"the run passes a via at ({point.x:g}, {point.y:g})")
    meeting = [
        _point(document, other_points[k])
        for other in net_element.findall("./Traces/Trace")
        if other is not trace and (other_points := other.findall("./Points/Point"))
        for k in (0, -1)
    ]
    assert snapshot.board is not None
    meeting += [
        Point(**via.position)
        for via in snapshot.board.vias
        if via.net_id == net.xml_id and via.position is not None
    ]
    for point in inner:
        if any(distance(point, other) <= MATCH for other in meeting):
            raise GeometryError(
                f"other copper of the net meets the run at ({point.x:g}, {point.y:g})"
            )


def _centre_under(
    snapshot: DocumentSnapshot, net: ObjectRecord, layer_id: str, old: Point, new: Point
) -> bool:
    """Whether ``new`` is the centre of the pad or via of the net that ``old`` lies on."""
    assert snapshot.board is not None
    for pad in snapshot.board.pads:
        if (
            pad.net_id == net.xml_id
            and pad.position is not None
            and pad.geometry is not None
            and pad_on_layer(snapshot, pad, layer_id)
            and distance(Point(**pad.position), new) <= CENTRE
            and point_to_shape_distance(old, pad.geometry) <= MATCH
        ):
            return True
    for via in snapshot.board.vias:
        if via.net_id != net.xml_id or via.position is None:
            continue
        centre = Point(**via.position)
        radius = float(via.attributes.get("diameter_mm") or 0.0) / 2.0
        if distance(centre, new) <= CENTRE and distance(centre, old) <= radius + MATCH:
            return True
    return False


def _replace(
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    edit: ReplaceTraceEdit | RemoveTraceEdit,
    old_points: list[list[float]],
    new_points: list[list[float]] | None,
) -> tuple[str, int]:
    net = _ensure_net_unlocked(snapshot, _net(snapshot, edit.net))
    assert edit.layer is not None
    layer = resolve_copper_layer(snapshot, edit.layer)
    require_routing_layer(layer, context="apply_trace_edits")
    net_element = _element(snapshot, net)
    old = [Point(x, y) for x, y in old_points]
    found = _find_run(document, net_element, layer.layer_id, old)
    if found is None:
        raise GeometryError(
            "its old run is not on the board (net, layer and consecutive points "
            f"within {MATCH:g} mm in one trace)"
        )
    trace, low, high, reverse = found
    trace_id = trace.get("Id", "")
    _check_run(
        document,
        snapshot,
        net,
        net_element,
        trace,
        low,
        high,
        removing=new_points is None,
        pair_ok=isinstance(edit, RemoveTraceEdit) and edit.pair,
    )
    # the pair's records index the points of the trace this edit changes
    unpair_differential_pairs(document.container, {net_element.get("Id", "")})
    references = _references(net_element, trace)
    elements = trace.findall("./Points/Point")
    container = trace.find("./Points")
    assert container is not None
    if new_points is None or not isinstance(edit, ReplaceTraceEdit):
        return trace_id, _remove(document, net_element, trace, low, high, references)

    new = [Point(x, y) for x, y in new_points]
    if reverse:
        old, new = old[::-1], new[::-1]
    for at, before, after in ((low, old[0], new[0]), (high, old[-1], new[-1])):
        if distance(before, after) <= MATCH:
            continue
        if at not in (0, len(elements) - 1):
            raise GeometryError("an end moves where the trace goes on past the run")
        if not _centre_under(snapshot, net, layer.layer_id, before, after):
            raise GeometryError(
                f"an end moves to ({after.x:g}, {after.y:g}), not onto the centre of the "
                "pad or via it lies on"
            )
    count = len(new) - 1
    _validate_path(
        document,
        snapshot,
        net,
        [Point(round(p.x, 4), round(p.y, 4)) for p in new],
        [layer.layer_id] * count,
        [edit.width] * count,
        [None] * count,
        None,
    )
    width = f"{from_mm(edit.width, document.units):.9g}"
    template = dict(elements[high].attrib)
    for element in elements[low + 1 : high]:
        container.remove(element)
    at = list(container).index(elements[high])
    for offset, point in enumerate(new[1:-1]):
        attributes = {**template, "Lay": layer.layer_id, "Width": width, "Arc": "N"}
        attributes.update({"ViaStyle": "-1", "Selected": "N"})
        element = ET.Element("Point", attributes)
        _set_point(document, element, point)
        container.insert(at + offset, element)
    elements[high].set("Width", width)
    for at, before, after in ((low, old[0], new[0]), (high, old[-1], new[-1])):
        if distance(before, after) > MATCH:
            _set_point(document, elements[at], after)
    _renumber(trace)
    _reattach_by_place(document, net_element, references, [trace])
    return trace_id, len(new)


def _remove_edit(
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    edit: RemoveTraceEdit,
    at_start: list[Point] | None = None,
) -> tuple[str, int]:
    """The run through ``points`` goes, then the net's vias named in ``vias``."""
    net = _ensure_net_unlocked(snapshot, _net(snapshot, edit.net))
    net_element = _element(snapshot, net)
    marks = _via_marks(document, net_element)
    trace_xml_id, patches = "", 0
    if edit.points is not None:
        trace_xml_id, patches = _replace(document, snapshot, edit, edit.points, None)
    if edit.vias is None:
        return trace_xml_id, patches
    staying = _via_marks(document, net_element)
    components = document.container.find("./Components")
    statics = [
        component
        for component in (components.findall("./Component") if components is not None else [])
        if component.get("Type") == "Via"
        and any(pad.get("NetId") == net.xml_id for pad in component.findall("./Pads/Pad"))
    ]
    for x, y in edit.vias:
        spot = Point(x, y)
        here = [item for item in statics if distance(_point(document, item), spot) <= CENTRE]
        if here:
            assert components is not None
            for component in here:
                components.remove(component)
                statics.remove(component)
            patches += len(here)
        elif any(distance(mark, spot) <= CENTRE for mark in staying):
            raise GeometryError(
                f"the via at ({x:g}, {y:g}) is on a trace point that stays; remove the run "
                "through it"
            )
        elif not any(distance(mark, spot) <= CENTRE for mark in marks) and not any(
            distance(mark, spot) <= CENTRE for mark in at_start or []
        ):
            raise GeometryError(f"the net has no via at ({x:g}, {y:g})")
    return trace_xml_id, patches


def _via_marks(document: DipTraceDocument, net: ET.Element) -> list[Point]:
    return [
        _point(document, element)
        for element in net.findall("./Traces/Trace/Points/Point")
        if _has_via(element)
    ]


def _renumber(trace: ET.Element) -> None:
    for number, element in enumerate(trace.findall("./Points/Point")):
        element.set("Id", str(number))


def _reattach_by_place(
    document: DipTraceDocument,
    net: ET.Element,
    attached: list[tuple[ET.Element, str]],
    pieces: list[ET.Element],
) -> None:
    """Ts on a trace whose points changed: each names the vertex it now lies on.

    One that lies on no vertex any more is free; join_trace_ends records it again on the copper
    that is there when the edits are done.
    """
    traces = net.findall("./Traces/Trace")
    for other, end in attached:
        points = other.findall("./Points/Point")
        if not points or not any(other is item for item in traces):
            continue
        here = _point(document, points[0] if end == "1" else points[-1])
        found = [
            (0 < number < len(items) - 1, piece, number)
            for piece in pieces
            for items in [piece.findall("./Points/Point")]
            for number, point in enumerate(items)
            if distance(here, _point(document, point)) <= MATCH
        ]
        if not found:
            _set_end(other, end, FREE)
            continue
        _, piece, number = max(found, key=lambda item: item[0])
        record = {
            "Connected": "Trace",
            "Object": net.get("Id", ""),
            "SubObject": piece.get("Id", ""),
            "Point": str(number),
        }
        _set_end(other, end, record)


def _number_traces(document: DipTraceDocument) -> int:
    """Number each net's traces in their order; the ends that name a trace follow.

    DipTrace reads a trace end's SubObject as the trace's place in its net and numbers the traces
    again when it loads the board. A gap left by a removed trace made it attach every later T to
    the wrong trace (KVM board, 2026-12-05: a 3V3 stub drawn across four pair lines).
    """
    changed = 0
    for net in document.container.findall("./Nets/Net"):
        traces = net.findall("./Traces/Trace")
        ids = [item.get("Id", "") for item in traces]
        if ids == [str(number) for number in range(len(traces))]:
            continue
        new = {old: str(number) for number, old in enumerate(ids)}
        for trace in traces:
            for end in ("1", "2"):
                named = (trace.get(f"Connected{end}"), trace.get(f"Object{end}"))
                if named != ("Trace", net.get("Id")):
                    continue
                target = new.get(trace.get(f"SubObject{end}", ""))
                if target is None:  # it named a trace that is gone
                    _set_end(trace, end, FREE)
                else:
                    trace.set(f"SubObject{end}", target)
        for number, trace in enumerate(traces):
            trace.set("Id", str(number))
        changed += 1
    return changed


def _starts_trace(element: ET.Element) -> None:
    """The point is now a trace's first: no segment ends at it."""
    if element.get("Width") is not None:
        element.set("Width", "0")


def _remove(
    document: DipTraceDocument,
    net_element: ET.Element,
    trace: ET.Element,
    low: int,
    high: int,
    references: list[tuple[ET.Element, str]],
) -> int:
    elements = trace.findall("./Points/Point")
    container = trace.find("./Points")
    traces = net_element.find("./Traces")
    assert container is not None and traces is not None
    last = len(elements) - 1
    whole = low == 0 and high == last
    if whole:
        references = [item for item in references if item[0] is not trace]
    pieces = [trace]
    patches = _restore_trace_ratline(document, trace)
    if whole:
        traces.remove(trace)
        for other, end in references:  # they ended on copper that is gone
            _set_end(other, end, FREE)
        return patches + 1 + len(references)
    if low == 0:  # the run starts the trace: it now starts where the run ended
        for element in elements[:high]:
            container.remove(element)
        _starts_trace(elements[high])
        _set_end(trace, "1", FREE)
    elif high == last:
        for element in elements[low + 1 :]:
            container.remove(element)
        _set_end(trace, "2", FREE)
    else:  # a middle run: the rest beyond it becomes a trace of its own
        rest = ET.Element("Trace", dict(trace.attrib))
        rest.set("Id", _next_id(list(traces.findall("./Trace"))))
        _set_end(rest, "1", FREE)
        _set_end(rest, "2", _end(trace, "2"))
        _set_end(trace, "2", FREE)
        rest_points = ET.SubElement(rest, "Points")
        for element in elements[low + 1 :]:
            container.remove(element)
        for element in elements[high:]:  # copies: the raw-tree writer moves no element
            ET.SubElement(rest_points, "Point", dict(element.attrib))
        _starts_trace(rest_points[0])
        _renumber(rest)
        traces.insert(list(traces).index(trace) + 1, rest)
        pieces.append(rest)
    _renumber(trace)
    _reattach_by_place(document, net_element, references, pieces)
    return patches + high - low + 1


def _through(document: DipTraceDocument, snapshot: DocumentSnapshot, style_id: str) -> None:
    """makePCB lays through vias. A style that names no Lay1/Lay2 is one in DipTrace 5.3 (the
    4-layer KVM board's
    three styles name none, and DipTrace joins its inner pours through them), but on more than two
    copper layers
    this server cannot tell it from a blind via: the style a trace edit uses says so, first to last
    copper layer,
    as DipTrace's own multilayer export writes it (Lay1="0" Lay2="3")."""
    assert snapshot.board is not None
    layers = [str(item.get("id", "")) for item in snapshot.board.layers]
    element = next(
        (
            item
            for item in document.container.findall("./ViaStyles/ViaStyle")
            if item.get("Id") == style_id
        ),
        None,
    )
    if element is None or len(layers) <= 2 or element.get("Lay1") or element.get("Lay2"):
        return
    element.set("Lay1", layers[0])
    element.set("Lay2", layers[-1])


def _via_style(document: DipTraceDocument, snapshot: DocumentSnapshot, via: TraceEditVia) -> str:
    """The board's via style of this pad and drill, made when there is none."""
    assert snapshot.board is not None
    for style in snapshot.board.via_styles:
        if (
            abs((style.diameter_mm or 0.0) - via.pad) <= MATCH
            and abs((style.hole_mm or 0.0) - via.drill) <= MATCH
        ):
            _through(document, snapshot, style.id)
            return style.id
    styles = document.container.find("./ViaStyles")
    if styles is None:
        raise GeometryError("the board has no ViaStyles to add a via style to")
    existing = styles.findall("./ViaStyle")
    # DipTrace writes Size/HoleSize; older exports and fixtures Diameter/Hole.
    diameter = bool(existing and existing[0].get("Diameter"))
    keys = ("Diameter", "Hole") if diameter else ("Size", "HoleSize")
    style_id = _next_id(existing)
    element = ET.SubElement(
        styles,
        "ViaStyle",
        {
            "Id": style_id,
            keys[0]: f"{from_mm(via.pad, document.units):.9g}",
            keys[1]: f"{from_mm(via.drill, document.units):.9g}",
        },
    )
    ET.SubElement(element, "Name").text = f"Via {via.pad:g}/{via.drill:g}"
    assert snapshot.board is not None
    layers = [str(item.get("id", "")) for item in snapshot.board.layers]
    if len(layers) > 2:  # a through via, said so (see _through)
        element.set("Lay1", layers[0])
        element.set("Lay2", layers[-1])
    return style_id


def _pad_under(
    snapshot: DocumentSnapshot, net: ObjectRecord, layer_id: str, point: Point
) -> ObjectRecord | None:
    """The net's pad the point lies on: of several, the one with the nearest centre."""
    assert snapshot.board is not None
    pads = [
        pad
        for pad in snapshot.board.pads
        if pad.net_id == net.xml_id
        and pad.geometry is not None
        and pad.position is not None
        and pad.parent_id is not None
        and pad_on_layer(snapshot, pad, layer_id)
        and point_to_shape_distance(point, pad.geometry) <= MATCH
    ]
    return min(pads, key=lambda item: distance(Point(**(item.position or {})), point), default=None)


def _pad_end(
    snapshot: DocumentSnapshot, net: ObjectRecord, layer_id: str, point: Point
) -> dict[str, str]:
    """DipTrace's end record: the net's pad the end lies on, else a free end."""
    pad = _pad_under(snapshot, net, layer_id, point)
    if pad is None:
        return dict(FREE)
    parent = snapshot.get_object(pad.parent_id or "")
    return {
        "Connected": "Pad",
        "Object": parent.xml_id or "-1",
        "SubObject": pad.xml_id or "-1",
        "Point": "-1",
    }


def _add(
    document: DipTraceDocument, snapshot: DocumentSnapshot, edit: AddTraceEdit
) -> tuple[str, int]:
    net = _ensure_net_unlocked(snapshot, _net(snapshot, edit.net))
    layers = [resolve_copper_layer(snapshot, name) for name in edit.layers]
    for layer in layers:
        require_routing_layer(layer, context="apply_trace_edits")
    layer_ids = [layer.layer_id for layer in layers]
    points = [Point(round(x, 4), round(y, 4)) for x, y in edit.points]
    if edit.vias is None:
        vias = [
            points[k + 1] for k in range(len(layer_ids) - 1) if layer_ids[k] != layer_ids[k + 1]
        ]
    else:
        vias = [Point(x, y) for x, y in edit.vias]
    via_styles: list[str | None] = [None] * len(layer_ids)
    static_vias: list[Point] = []
    style_id = ""
    if vias:
        assert edit.via is not None
        style_id = _via_style(document, snapshot, edit.via)
        snapshot = build_snapshot(document)  # the style may be new
        for via in vias:
            at = next((k for k, p in enumerate(points) if distance(p, via) <= MATCH), None)
            if at is None:
                raise GeometryError(f"the via at ({via.x:g}, {via.y:g}) is not on the trace")
            if 0 < at < len(points) - 1 and layer_ids[at - 1] != layer_ids[at]:
                via_styles[at - 1] = style_id
            else:
                static_vias.append(points[at])
    _validate_path(
        document, snapshot, net, points, layer_ids, [edit.width] * len(layer_ids), via_styles, None
    )
    assert snapshot.board is not None
    patches = 0
    if static_vias:
        # DipTrace drills a via mark only where the trace changes layer: any other via
        # (a trace end tapping a pour) is a static via, as add_copper_pours writes them.
        style = next(item for item in snapshot.board.via_styles if item.id == style_id)
        diameter, _hole = validate_via_geometry(style)
        outline = [Point(**item) for item in (snapshot.board.outline or {}).get("points", [])]
        components = document.container.find("./Components")
        if components is None:
            raise GeometryError("the board has no Components to add a via to")
        for via in static_vias:
            if not point_in_polygon(via, outline):
                raise GeometryError(f"the via at ({via.x:g}, {via.y:g}) is off the board")
            _validate_via_pad_clearance(
                document,
                snapshot,
                via,
                diameter=diameter,
                span=resolve_via_span(snapshot.board, style),
                requested_clearance=None,
                same_net_ids={net.xml_id},
                allow_via_in_pad=False,
            )
            component_id = _next_id(components.findall("./Component"))
            component = ET.SubElement(
                components,
                "Component",
                {"Id": component_id, "Type": "Via", "ViaStyle": style_id},
            )
            _set_point(document, component, via)
            component.set("Locked", "N")
            component.set("Selected", "N")
            ET.SubElement(component, "RefDes").text = f"V{component_id}"
            ET.SubElement(component, "Name").text = "Via"
            pads = ET.SubElement(component, "Pads")
            ET.SubElement(pads, "Pad", {"Id": "1", "NetId": net.xml_id or "-1"})
            patches += 1
    net_element = _element(snapshot, net)
    traces = net_element.find("./Traces")
    if traces is None:
        traces = ET.SubElement(net_element, "Traces")
    trace_id = _next_id(list(traces.findall("./Trace")))
    trace = ET.SubElement(traces, "Trace", {"Id": trace_id})
    for end, point, layer_id in (("1", points[0], layer_ids[0]), ("2", points[-1], layer_ids[-1])):
        _set_end(trace, end, _pad_end(snapshot, net, layer_id, point))
    trace.attrib.update({"Group": "-1", "PairSeparateTrace": "-1", "Selected": "N"})
    container = ET.SubElement(trace, "Points")
    width = f"{from_mm(edit.width, document.units):.9g}"
    for number, point in enumerate(points):
        element = ET.SubElement(container, "Point", {"Id": str(number)})
        _set_point(document, element, point)
        if number:
            element.attrib.update(
                {
                    "Lay": layer_ids[number - 1],
                    "Width": width,
                    "Jumper": "0",
                    "Arc": "N",
                    "ViaStyle": via_styles[number - 1] or "-1",
                    "Selected": "N",
                }
            )
    return trace_id, patches + len(points) + 1


def _move(document: DipTraceDocument, snapshot: DocumentSnapshot, edit: MovePartEdit) -> str:
    """The part's origin turned about the point and shifted; its Angle turned with it.

    Both this server's reader and makePCB's mirror a bottom part in its own frame
    before turning it by Angle, so a turn on the board adds to Angle on either side.
    """
    parts = [
        record
        for record in snapshot.objects.values()
        if record.kind in {"component", "part"} and record.refdes == edit.ref
    ]
    if not parts:
        raise ObjectNotFoundError(f"no part {edit.ref} on the board")
    if len(parts) > 1:
        raise AmbiguousSelectorError(f"more than one part is {edit.ref}")
    part = parts[0]
    if part.locked:
        raise LockedObjectError(f"part {edit.ref} is locked", object_ids=[part.stable_id])
    element = _element(snapshot, part)
    origin = _point(document, element)
    about = Point(*edit.about)
    turn = math.radians(edit.rotate)
    x, y = origin.x - about.x, origin.y - about.y
    _set_point(
        document,
        element,
        Point(
            about.x + x * math.cos(turn) - y * math.sin(turn) + edit.dx,
            about.y + x * math.sin(turn) + y * math.cos(turn) + edit.dy,
        ),
    )
    # Angle is radians in DipTrace XML, whatever the document Units.
    angle = (float(element.get("Angle") or 0.0) + turn) % math.tau
    if math.isclose(angle, 0.0, abs_tol=1e-9) or math.isclose(angle, math.tau, abs_tol=1e-9):
        element.attrib.pop("Angle", None)
    else:
        element.set("Angle", f"{angle:.9g}")
    return part.stable_id
