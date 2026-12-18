"""Connections of free trace ends.

DipTrace joins copper only where the file says so: an end on a pad (Connected="Pad"), an end on a
vertex of another trace of its net (Connected="Trace": Object the net's Id, SubObject that trace's
Id, Point the vertex), or one trace that runs on. Two free ends at one point are two pieces to it,
and it draws a ratline across them however the copper lies.
"""

from __future__ import annotations

import copy
import xml.etree.ElementTree as ET
from collections.abc import Callable
from typing import Any

from .adapters import DocumentSnapshot
from .domain import ObjectRecord
from .geometry import Point, distance, point_to_segment_distance
from .geometry_backend import point_to_shape_distance
from .numeric_inputs import xml_number_mm
from .operations import JoinTraceEndsOperation
from .routing import pad_on_layer
from .routing_compiler import (
    _element,
    _ensure_net_unlocked,
    _net,
    _next_id,
    _prune_satisfied_ratlines,
    unpair_differential_pairs,
)
from .trace_edits import (
    CENTRE,
    FREE,
    MATCH,
    _end,
    _has_via,
    _pad_end,
    _pad_under,
    _point,
    _references,
    _renumber,
    _set_end,
    _set_point,
    _starts_trace,
)
from .xml_document import DipTraceDocument

# a point's attributes that describe the segment arriving at it
SEGMENT = ("Lay", "Width", "Arc", "Jumper", "Necked", "Meander", "MeanderAngle", "ShieldGroup")
End = tuple[ET.Element, str]


def join_trace_ends(
    index: int,
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    operation: JoinTraceEndsOperation,
    changed_ids: list[str],
) -> tuple[dict[str, Any], int]:
    assert snapshot.board is not None
    nets = (
        [_net(snapshot, name) for name in operation.nets]
        if operation.nets
        else [item for item in snapshot.objects.values() if item.kind == "net"]
    )
    joined: dict[str, dict[str, int]] = {}
    for net in nets:
        if net.locked and not operation.nets:  # asked for by name, a locked net is refused
            continue
        counts = _join(
            document,
            snapshot,
            _ensure_net_unlocked(snapshot, net),
            _element(snapshot, net),
            operation.snap,
        )
        if counts:
            joined[net.name or net.stable_id] = counts
            changed_ids.append(net.stable_id)
    removed, renumbered = _prune_satisfied_ratlines(document)
    preview = {
        "index": index,
        "kind": operation.kind,
        "target_ids": sorted(set(changed_ids)),
        "before": {"net_count": len(nets)},
        "after": {"nets": joined, "removed_ratline_count": removed},
        "source_sha256": document.sha256,
    }
    return preview, sum(sum(item.values()) for item in joined.values()) + removed + renumbered


def _free_ends(net: ET.Element) -> list[End]:
    return [
        (trace, end)
        for trace in net.findall("./Traces/Trace")
        if len(trace.findall("./Points/Point")) > 1
        for end in ("1", "2")
        if trace.get(f"Connected{end}") == "Free"
    ]


def _at(document: DipTraceDocument, trace: ET.Element, end: str) -> tuple[Point, str, ET.Element]:
    """An end's point, the layer of the segment that reaches it, and its element."""
    points = trace.findall("./Points/Point")
    element = points[0] if end == "1" else points[-1]
    return _point(document, element), (points[1] if end == "1" else element).get("Lay", ""), element


def _join(
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    net: ObjectRecord,
    element: ET.Element,
    snap: float,
) -> dict[str, int]:
    counts: dict[str, int] = {}
    net_id = element.get("Id", "")
    sizes = {
        style.get("Id"): xml_number_mm(document, style, "Size")
        for style in document.container.findall("./ViaStyles/ViaStyle")
        if style.get("Size")
    }
    # shortcut: every via counts as a through via (the KVM board's styles name no Lay1/Lay2);
    # tell blind vias apart when a board has them
    vias = [
        (
            Point(xml_number_mm(document, part, "X"), xml_number_mm(document, part, "Y")),
            sizes.get(part.get("ViaStyle"), 0.0) / 2.0,
            {
                "Connected": "Pad",
                "Object": part.get("Id", ""),
                "SubObject": pad.get("Id", "1"),
                "Point": "-1",
            },
        )
        for part in document.container.findall("./Components/Component")
        if part.get("Type") == "Via"
        for pad in part.findall(".//Pad")[:1]
        if pad.get("NetId") == net_id
    ]

    def pads(exact: bool) -> None:
        for trace, end in _free_ends(element):
            record = _on_pad(document, snapshot, net, vias, trace, end, exact)
            if record is not None:
                _set_end(trace, end, record)
                counts["on_pad"] = counts.get("on_pad", 0) + 1

    def traces() -> None:
        while (pieces := _pieces(document, element)) is not None:
            _splice(document, element, *pieces)
            counts["spliced"] = counts.get("spliced", 0) + 1
        for trace, end in _free_ends(element):
            for key in _on_trace(document, element, trace, end):
                counts[key] = counts.get(key, 0) + 1

    # a pad's centre, then a vertex of another trace, then a pad's copper off its centre: a stub
    # from a test point to the trace beside it ends inside the point's own pad
    pads(exact=True)
    traces()
    pads(exact=False)
    through: int = 0
    for centre, radius, record in vias:

        def inside(at: Point, _: Any, c: Point = centre, r: float = radius) -> bool:
            return distance(at, c) <= r

        through += _through(document, element, centre, record, inside)
    if through:
        counts["through_via"] = through
    assert snapshot.board is not None
    def on_pad(pad: Any) -> Callable[[Point, str], bool]:
        def covers(at: Point, layer: str) -> bool:
            return bool(
                pad_on_layer(snapshot, pad, layer)
                and point_to_shape_distance(at, pad.geometry) <= MATCH
            )

        return covers

    through = sum(
        _through(
            document,
            element,
            Point(**pad.position),
            {
                "Connected": "Pad",
                "Object": snapshot.get_object(pad.parent_id).xml_id or "-1",
                "SubObject": pad.xml_id or "-1",
                "Point": "-1",
            },
            on_pad(pad),
        )
        for pad in snapshot.board.pads
        if pad.net_id == net.xml_id
        and pad.geometry is not None
        and pad.position is not None
        and pad.parent_id is not None
    )
    if through:
        counts["through_pad"] = through
    moved = (
        sum(_snap(document, element, *item, snap) for item in _free_ends(element)) if snap else 0
    )
    if moved:
        counts["moved"] = moved
        traces()
    if any(
        counts.get(key) for key in ("through_via", "through_pad", "spliced", "new_vertex", "moved")
    ):
        unpair_differential_pairs(document.container, {net_id})  # they index the traces' points
        _number_traces(element)
    return counts


def _on_pad(
    document: DipTraceDocument,
    snapshot: DocumentSnapshot,
    net: ObjectRecord,
    vias: list[tuple[Point, float, dict[str, str]]],
    trace: ET.Element,
    end: str,
    exact: bool,
) -> dict[str, str] | None:
    """The pad or via the end lies on: at its centre (exact), or anywhere on its copper."""
    here, layer, _ = _at(document, trace, end)
    far = _end(trace, "2" if end == "1" else "1")  # a trace from a pad back to it joins nothing
    pad = _pad_under(snapshot, net, layer, here)
    if pad is not None and (not exact or distance(Point(**(pad.position or {})), here) <= CENTRE):
        record = _pad_end(snapshot, net, layer, here)
        if not _same_pad(record, far):
            return record
    for centre, radius, via in vias:
        if distance(here, centre) <= (CENTRE if exact else max(radius, CENTRE)) and not _same_pad(
            via, far
        ):
            return dict(via)
    return None


def _same_pad(first: dict[str, str], second: dict[str, str]) -> bool:
    """Two end records of one pad: its Point is 0 or -1 in DipTrace's own files."""
    return all(first.get(key) == second.get(key) for key in ("Connected", "Object", "SubObject"))


def _through(
    document: DipTraceDocument,
    net: ET.Element,
    centre: Point,
    via: dict[str, str],
    covers: Callable[[Point, str], bool],
) -> int:
    """A via or pad of the net on a trace that passes it, with no end record that joins the two (a
    stub from it to the trace does): DipTrace joins them only where a trace ends on it, so the
    trace ends on it and goes on from it as a trace of its own. covers: the copper holds a point
    of a segment on that layer."""
    traces = net.find("./Traces")
    assert traces is not None
    count = 0
    for trace in traces.findall("./Trace"):
        group = _groups(net)
        if group(id(trace)) == group((via["Object"], via["SubObject"])):
            continue
        points = trace.findall("./Points/Point")
        container = trace.find("./Points")
        assert container is not None
        near: tuple[float, int] | None = None
        for at in range(1, len(points)):
            start, stop = _point(document, points[at - 1]), _point(document, points[at])
            gap = point_to_segment_distance(centre, start, stop)
            span = distance(start, stop) ** 2
            part = (
                max(
                    0.0,
                    min(
                        1.0,
                        (
                            (centre.x - start.x) * (stop.x - start.x)
                            + (centre.y - start.y) * (stop.y - start.y)
                        )
                        / span,
                    ),
                )
                if span > MATCH**2
                else 0.0
            )
            closest = Point(
                start.x + part * (stop.x - start.x), start.y + part * (stop.y - start.y)
            )
            if (
                points[at].get("Arc") != "Y"
                and (near is None or gap < near[0])
                and covers(closest, points[at].get("Lay", ""))
            ):
                near = (gap, at)
        if near is None:
            continue
        at = near[1]
        start, stop = _point(document, points[at - 1]), _point(document, points[at])
        length = distance(start, stop)
        along = (
            max(
                0.0,
                min(
                    1.0,
                    (
                        (centre.x - start.x) * (stop.x - start.x)
                        + (centre.y - start.y) * (stop.y - start.y)
                    )
                    / length**2,
                ),
            )
            if length > MATCH
            else 0.0
        )
        if along * length <= MATCH:
            at -= 1
        elif (1.0 - along) * length > MATCH:
            vertex = ET.Element("Point", {**points[at].attrib, "ViaStyle": "-1"})
            _set_point(
                document,
                vertex,
                Point(start.x + along * (stop.x - start.x), start.y + along * (stop.y - start.y)),
            )
            container.insert(list(container).index(points[at]), vertex)
            points.insert(at, vertex)
        if at in (0, len(points) - 1):  # the trace ends there: the end is _on_pad's
            continue
        attached = _references(net, trace)
        rest = ET.Element("Trace", dict(trace.attrib))
        rest.set("Id", _next_id(list(traces.findall("./Trace"))))
        _set_end(rest, "1", via)
        _set_end(rest, "2", _end(trace, "2"))
        _set_end(trace, "2", via)
        rest_points = ET.SubElement(rest, "Points")
        for point in points[at:]:  # copies: the raw-tree writer moves no element
            ET.SubElement(rest_points, "Point", dict(point.attrib))
        for point in points[at + 1 :]:
            container.remove(point)
        _starts_trace(rest_points[0])
        _renumber(trace)
        _renumber(rest)
        traces.append(rest)  # last: no other trace of the net changes its number
        _reattach(document, net, attached, [trace, rest])
        count += 1
    return count


def _groups(net: ET.Element) -> Callable[[object], object]:
    """What the end records join: the group of a trace (by id()) or a pad (Object, SubObject)."""
    parent: dict[object, object] = {}

    def find(item: object) -> object:
        parent.setdefault(item, item)
        while parent[item] != item:
            parent[item] = parent[parent[item]]
            item = parent[item]
        return item

    traces = {trace.get("Id"): trace for trace in net.findall("./Traces/Trace")}
    for trace in traces.values():
        for end in ("1", "2"):
            kind, target = trace.get(f"Connected{end}"), trace.get(f"SubObject{end}")
            if kind == "Pad":
                parent[find(id(trace))] = find((trace.get(f"Object{end}"), target))
            elif kind == "Trace" and target in traces:
                parent[find(id(trace))] = find(id(traces[target]))
    return find


def _reattach(
    document: DipTraceDocument, net: ET.Element, attached: list[End], pieces: list[ET.Element]
) -> None:
    """Ts on a trace whose points were laid again: each names the vertex it lies on."""
    for other, end in attached:
        if not any(other is item for item in net.findall("./Traces/Trace")):
            continue
        here = _at(document, other, end)[0]
        found = [
            (0 < number < len(points) - 1, piece, number)
            for piece in pieces
            for points in [piece.findall("./Points/Point")]
            for number, point in enumerate(points)
            if distance(here, _point(document, point)) <= MATCH
        ]
        if not found:
            _set_end(other, end, FREE)
            continue
        _, piece, number = max(found, key=lambda item: item[0])
        _set_end(other, end, _trace_record(net, piece, number))


def _pieces(document: DipTraceDocument, net: ET.Element) -> tuple[End, End] | None:
    """Two free ends at one point that no other trace of the net passes: one trace in two pieces."""
    traces = net.findall("./Traces/Trace")
    ends = [(item, *_at(document, *item)) for item in _free_ends(net)]
    for number, (first, here, layer, element) in enumerate(ends):
        for second, there, other_layer, other_element in ends[number + 1 :]:
            if second[0] is first[0] or distance(here, there) > MATCH:
                continue
            if layer != other_layer and not (_has_via(element) or _has_via(other_element)):
                continue
            # shortcut: no arcs (a reversed arc is not just its points in reverse)
            if any(
                point.get("Arc") == "Y"
                for item in (first[0], second[0])
                for point in item.findall("./Points/Point")
            ):
                continue
            passing = any(
                distance(here, _point(document, point)) <= MATCH
                for other in traces
                if other is not first[0] and other is not second[0]
                for point in other.findall("./Points/Point")[1:-1]
            )
            if not passing:  # an end on a trace that passes is that trace's T
                return first, second
    return None


def _snap(
    document: DipTraceDocument, net: ET.Element, trace: ET.Element, end: str, reach: float
) -> int:
    """Move a free end that stops within reach of another trace's vertex onto it, or onto the
    segment it stops beside. Of two free ends the one moves whose own segment turns less."""
    if trace.get(f"Connected{end}") != "Free":  # joined by an earlier move
        return 0
    here, layer, own = _at(document, trace, end)
    others = [item for item in net.findall("./Traces/Trace") if item is not trace]
    own_points = trace.findall("./Points/Point")
    before = _point(document, own_points[1] if end == "1" else own_points[-2])
    near: tuple[float, ET.Element, ET.Element, int] | None = None
    for other in others:
        points = other.findall("./Points/Point")
        for at, point in enumerate(points):
            gap = distance(here, _point(document, point))
            layers = {item.get("Lay") for item in points[max(at, 1) : at + 2]}
            if (
                MATCH < gap <= reach
                and (near is None or gap < near[0])
                and (layer in layers or _has_via(point) or _has_via(own))
                and distance(before, _point(document, point)) > reach  # never down to no length
            ):
                near = (gap, other, point, at)
    if near is not None:
        _, other, point, at = near
        row = other.findall("./Points/Point")
        other_end = {0: "1", len(row) - 1: "2"}.get(at)
        there = _point(document, point)
        if (
            other_end is not None
            and other.get(f"Connected{other_end}") == "Free"
            and distance(_point(document, row[1] if at == 0 else row[-2]), here) > reach
            and _turn(document, other, other_end, here) < _turn(document, trace, end, there)
        ):
            own, point = point, own
        own.set("X", point.get("X", ""))
        own.set("Y", point.get("Y", ""))
        return 1
    width = xml_number_mm(document, own_points[1] if end == "1" else own_points[-1], "Width")
    run = distance(before, here)
    for other in others:  # the end's own line meets a segment whose copper it already touches
        points = other.findall("./Points/Point")
        for at in range(1, len(points)):
            if points[at].get("Lay") != layer or points[at].get("Arc") == "Y" or run <= MATCH:
                continue
            start, stop = _point(document, points[at - 1]), _point(document, points[at])
            ux, uy = (here.x - before.x) / run, (here.y - before.y) / run
            vx, vy = stop.x - start.x, stop.y - start.y
            cross = ux * vy - uy * vx
            if abs(cross) <= 1e-9:
                continue
            ahead = ((start.x - here.x) * vy - (start.y - here.y) * vx) / cross
            along = ((start.x - here.x) * uy - (start.y - here.y) * ux) / cross
            touch = (width + xml_number_mm(document, points[at], "Width")) / 2.0
            if MATCH < abs(ahead) <= touch and ahead > MATCH - run and 0.0 <= along <= 1.0:
                _set_point(document, own, Point(here.x + ahead * ux, here.y + ahead * uy))
                return 1
    for other in others:
        points = other.findall("./Points/Point")
        for at in range(1, len(points)):
            if points[at].get("Lay") != layer or points[at].get("Arc") == "Y":
                continue
            start, stop = _point(document, points[at - 1]), _point(document, points[at])
            length = distance(start, stop)
            if length <= MATCH or not MATCH < point_to_segment_distance(here, start, stop) <= reach:
                continue
            along = (
                (here.x - start.x) * (stop.x - start.x) + (here.y - start.y) * (stop.y - start.y)
            ) / length**2
            if not MATCH < along * length < length - MATCH:
                continue
            _set_point(
                document,
                own,
                Point(start.x + along * (stop.x - start.x), start.y + along * (stop.y - start.y)),
            )
            return 1
    return 0


def _turn(document: DipTraceDocument, trace: ET.Element, end: str, to: Point) -> float:
    """How far the end's own segment leaves its line when the end moves to the point."""
    points = trace.findall("./Points/Point")
    first, second = (points[1], points[0]) if end == "1" else (points[-2], points[-1])
    start, stop = _point(document, first), _point(document, second)
    length = distance(start, stop)
    if length <= MATCH:
        return 0.0
    return (
        abs((stop.x - start.x) * (to.y - start.y) - (stop.y - start.y) * (to.x - start.x)) / length
    )


def _oriented(trace: ET.Element, forward: bool) -> list[dict[str, str]]:
    old = [dict(point.attrib) for point in trace.findall("./Points/Point")]
    if forward:
        return old
    new = []
    for number, point in enumerate(reversed(old)):
        arriving = old[len(old) - number] if number else old[-1]
        item = {
            key: arriving.get(key, value) if key in SEGMENT else value
            for key, value in point.items()
            if key not in SEGMENT or key in arriving
        }
        item.update({key: arriving[key] for key in SEGMENT if key in arriving and key not in item})
        new.append(item)
    return new


def _splice(document: DipTraceDocument, net: ET.Element, first: End, second: End) -> None:
    """The first trace runs on through the second from the point where their free ends meet."""
    traces = net.find("./Traces")
    assert traces is not None
    (head, head_end), (tail, tail_end) = first, second
    before = _oriented(head, head_end == "2")
    after = _oriented(tail, tail_end == "1")
    if not _via_mark(before[-1]) and _via_mark(after[0]):
        before[-1]["ViaStyle"] = after[0]["ViaStyle"]
    whole = ET.Element("Trace", dict(head.attrib))
    attached = [*_references(net, head), *_references(net, tail)]
    far = {
        "1": (head, "1" if head_end == "2" else "2"),
        "2": (tail, "2" if tail_end == "1" else "1"),
    }
    for end, (piece, piece_end) in far.items():
        # a piece that ended on the other one is left free: no trace is a T on itself
        _set_end(whole, end, FREE if (piece, piece_end) in attached else _end(piece, piece_end))
    points = ET.SubElement(whole, "Points")
    for attributes in [*before, *after[1:]]:  # new elements: the raw-tree writer moves none
        ET.SubElement(points, "Point", attributes)
    _starts_trace(points[0])
    _renumber(whole)
    traces.insert(list(traces).index(head), whole)
    traces.remove(head)
    _reattach(document, net, attached, [whole])
    last = traces[-1]
    if last is not tail:  # the net's last trace takes the freed place: no other changes its number
        traces.insert(list(traces).index(tail), copy.deepcopy(last))
        traces.remove(last)
    traces.remove(tail)


def _via_mark(attributes: dict[str, str]) -> bool:
    return attributes.get("ViaStyle") not in (None, "", "-1")


def _trace_record(net: ET.Element, trace: ET.Element, at: int) -> dict[str, str]:
    return {
        "Connected": "Trace",
        "Object": net.get("Id", ""),
        "SubObject": trace.get("Id", ""),
        "Point": str(at),
    }


def _on_trace(
    document: DipTraceDocument, net: ET.Element, trace: ET.Element, end: str
) -> list[str]:
    """Attach the end to the vertex of another trace it lies on, or to a new vertex inside a
    segment of one; returns what was done."""
    here, layer, own = _at(document, trace, end)
    best: tuple[ET.Element, int, bool] | None = None
    others = [item for item in net.findall("./Traces/Trace") if item is not trace]
    for other in others:
        points = other.findall("./Points/Point")
        for at, point in enumerate(points):
            if distance(here, _point(document, point)) > MATCH:
                continue
            layers = {item.get("Lay") for item in points[max(at, 1) : at + 2]}
            if layer not in layers and not _has_via(point) and not _has_via(own):
                continue
            inner = 0 < at < len(points) - 1
            if best is None or (inner and not best[2]):
                best = (other, at, inner)
    if best is not None:
        other, at, inner = best
        other_end = "1" if at == 0 else "2"
        far = _end(trace, "2" if end == "1" else "1")
        if not inner and other.get(f"Connected{other_end}") == "Pad":
            if _same_pad(_end(other, other_end), far):
                return []
            _set_end(trace, end, _end(other, other_end))  # both end on that pad
            return ["on_pad"]
        _set_end(trace, end, _trace_record(net, other, at))
        return ["on_trace" if inner else "on_trace_end"]
    for other in others:
        points = other.findall("./Points/Point")
        container = other.find("./Points")
        assert container is not None
        for at in range(1, len(points)):
            if points[at].get("Lay") != layer or points[at].get("Arc") == "Y":
                continue
            start, stop = _point(document, points[at - 1]), _point(document, points[at])
            if (
                point_to_segment_distance(here, start, stop) > MATCH
                or min(distance(here, start), distance(here, stop)) <= MATCH
            ):
                continue
            vertex = ET.Element("Point", {**points[at].attrib, "ViaStyle": "-1"})
            _set_point(document, vertex, here)
            container.insert(list(container).index(points[at]), vertex)
            for attached, attached_end in _references(net, other):
                index = int(attached.get(f"Point{attached_end}", "-1"))
                if index >= at:
                    attached.set(f"Point{attached_end}", str(index + 1))
            _renumber(other)
            _set_end(trace, end, _trace_record(net, other, at))
            return ["new_vertex", "on_trace"]
    return []


def _number_traces(net: ET.Element) -> None:
    """Trace Ids as DipTrace writes them, 0 up in file order, with the Ts that name them."""
    traces = net.findall("./Traces/Trace")
    new = {trace.get("Id", ""): str(number) for number, trace in enumerate(traces)}
    for trace in traces:
        for end in ("1", "2"):
            if trace.get(f"Connected{end}") == "Trace" and trace.get(f"Object{end}") == net.get(
                "Id"
            ):
                trace.set(f"SubObject{end}", new.get(trace.get(f"SubObject{end}", ""), "-1"))
    for trace in traces:
        trace.set("Id", new[trace.get("Id", "")])
