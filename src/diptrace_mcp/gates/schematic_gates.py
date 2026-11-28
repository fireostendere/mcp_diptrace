"""Schematic gates. Every gate looks at every sheet of the file.

Limits live here, at the top; docs/QUALITY_GATES.md says where each one comes from.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .electrical_gates import run_electrical_gates
from .geom import (
    Box,
    Grid,
    Point,
    Shape,
    box_gap,
    box_inside,
    collinear_overlap,
    distance,
    nearest_point,
    point_segment_distance,
    rectangle,
    segments_cross,
)
from .model import Finding, GateResult, not_run
from .schematic_reader import Net, Part, Pin, Schematic, Text, Wire, read_schematic
from .text import GROUND_NAME

# SCH-WIRE-FORM
END_TOLERANCE_MM = 0.001  # a wire end against its pin tip or its target segment
MIN_WIRE_MM = 0.5  # DipTrace saves a wire of about 0.25 mm as a point; 0.5 mm survives
# SCH-CROSSING
TOUCH_TOLERANCE_MM = 0.01  # nearer than this is drawn as contact
OWN_PIN_TRIM_MM = 0.05  # a wire's last 0.05 mm on its own pin is not "through" that part
# SCH-CLEARANCE
CLEARANCE_MM = 1.0
# SCH-CONTACT. DipTrace reported a pin 0.07 mm from a foreign pin as superimposed and saves
# a wire of about 0.25 mm as a point: nearer than this, two conductors are one to it.
CONTACT_MM = 0.25
PORT_PITCH_MM = 2.54  # two ports of one style at this pin pitch may touch
# SCH-TEXT
TEXT_MARGIN_MM = 0.3
# SCH-LABEL-OWNER
LABEL_REACH_MM = 8.0
# SCH-POWER-UP
VERTICAL_TOLERANCE_DEG = 1.0
# SCH-LOCAL
LOCAL_REACH_MM = 40.0
PASSIVE_PREFIXES = ("R", "C", "L", "FB", "D", "F")
# SCH-NATIVE
NATIVE_LINE_TOLERANCE_MM = 0.001  # DipTrace re-serialises coordinates below this
NATIVE_COPIES = ("open-save.dchxml", "reexport.dchxml")


@dataclass(frozen=True)
class Item:
    kind: str  # wire | pin | symbol | text | line
    label: str
    shape: Shape
    nets: frozenset[str] = frozenset()
    part: str | None = None
    ref: Any = None
    seg: int = 0


class Scene:
    """Everything drawn on each sheet, indexed for neighbour queries."""

    def __init__(self, sch: Schematic) -> None:
        self.sch = sch
        self.items: dict[str, list[Item]] = {sheet: [] for sheet in sch.sheet_ids()}
        for part in sch.parts.values():
            out = self.items[part.sheet]
            nets = frozenset({part.net}) if part.net else frozenset()
            out += [Item("symbol", f"{part.refdes} symbol", s, nets, part.id, part)
                    for s in part.outline]
            out += [Item("pin", p.label, p.shape, frozenset({p.net}) if p.net else frozenset(),
                         part.id, p) for p in part.pins]
            out += [Item("text", t.label, rectangle(t.box), part=part.id, ref=t)
                    for t in part.texts if not t.estimated]
        for wire in sch.wires():
            out = self.items.setdefault(wire.sheet, [])
            pts = wire.points
            for i, (a, b) in enumerate(zip(pts, pts[1:], strict=False)):
                out.append(Item("wire", wire.label, Shape((a, b) if a != b else (a,)),
                                frozenset({wire.net}), ref=wire, seg=i))
        for note in sch.notes:
            self.items.setdefault(note.sheet, []).append(
                Item("text", note.label, rectangle(note.box), ref=note))
        for sheet, shape, label in sch.lines:
            for i, (a, b) in enumerate(zip(shape.points, shape.points[1:], strict=False)):
                self.items.setdefault(sheet, []).append(
                    Item("line", label, Shape((a, b)), ref=label, seg=i))
        self.grids: dict[str, Grid] = {}
        for sheet, items in self.items.items():
            grid = self.grids[sheet] = Grid(5.0)
            for item in items:
                grid.add(item.shape.box)

    def sheets(self) -> list[str]:
        return sorted(self.items, key=lambda s: (len(s), s))

    def pairs(
        self, sheet: str, reach: float, first: frozenset[str], second: frozenset[str]
    ) -> Iterator[tuple[Item, Item]]:
        """Every pair (a of `first`, b of `second`) whose boxes are within `reach`, once."""
        items, grid = self.items[sheet], self.grids[sheet]
        for i, a in enumerate(items):
            if a.kind not in first:
                continue
            for j in grid.near(a.shape.box, reach):
                b = items[j]
                if j == i or b.kind not in second:
                    continue
                if j < i and b.kind in first and a.kind in second:
                    continue
                yield a, b


class _Worst:
    """Keeps, per pair of objects, the closest approach."""

    def __init__(self) -> None:
        self.found: dict[tuple[str, tuple[str, ...], str], Finding] = {}

    def add(self, finding: Finding, objects: tuple[str, ...] | None = None) -> None:
        key = (finding.where, objects or finding.objects, "" if objects else finding.message)
        old = self.found.get(key)
        if old is None or (finding.measured or 0.0) < (old.measured or 0.0):
            self.found[key] = finding

    def into(self, gate: GateResult) -> None:
        gate.findings.extend(self.found.values())


def _where(sheet: str) -> str:
    return f"sheet {sheet}"


def _per_sheet(gate: GateResult, sheets: list[str]) -> None:
    count = {sheet: 0 for sheet in sheets}
    for finding in gate.findings:
        count[finding.where.removeprefix("sheet ")] = count.get(
            finding.where.removeprefix("sheet "), 0) + 1
    gate.numbers["sheets_checked"] = len(sheets)
    gate.numbers["findings_per_sheet"] = count


def _unplaced(gate: GateResult, sch: Schematic, roles: tuple[str, ...] = ()) -> None:
    """A marking DipTrace places itself has no position in the file: say so, per sheet."""
    lost: dict[str, list[str]] = defaultdict(list)
    for mark in sch.texts():
        if mark.estimated and (not roles or mark.role in roles):
            lost[mark.sheet].append(mark.label)
    for sheet, labels in lost.items():
        gate.add(Finding(_where(sheet), tuple(sorted(labels)[:5]),
                         f"{len(labels)} marking(s) are placed by DipTrace (Align is not "
                         "Position); their place is not in the file and was not checked",
                         measured=float(len(labels))))
    gate.numbers["markings_without_position"] = sum(len(v) for v in lost.values())


def _geometry_limits(gate: GateResult, sch: Schematic) -> None:
    boxed = sch.stats["shapes_as_bounding_box"]
    gate.numbers["curved_shapes_as_box"] = sum(boxed.values())
    gate.numbers["curved_shapes_by_type"] = boxed
    gate.numbers["parts_flipped_and_turned"] = sch.stats["parts_flipped_and_rotated"]


def _pinned(wire: Wire) -> dict[int, str]:
    """End side (0 or 1) -> Id of the part whose pin that end is on."""
    return {side: str(end.obj) for side, end in enumerate(wire.ends) if end.kind == "Pin"}


# --------------------------------------------------------------------------- SCH-WIRE-FORM


def _net_trees(net: Net) -> list[tuple[list[Wire], set[tuple[str, int]]]]:
    """The net's wires grouped into drawn trees, each with the pins its wire ends name."""
    parent = list(range(len(net.wires)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    first: dict[tuple[str, int], int] = {}
    for wire in net.wires:
        for end in wire.ends:
            if end.kind == "Pin":
                key = (str(end.obj), end.sub if end.sub is not None else -1)
                parent[find(wire.index)] = find(first.setdefault(key, wire.index))
            elif end.kind == "Wire" and end.obj is not None and 0 <= end.obj < len(parent):
                parent[find(wire.index)] = find(end.obj)
    trees: dict[int, tuple[list[Wire], set[tuple[str, int]]]] = {}
    for wire in net.wires:
        trees.setdefault(find(wire.index), ([], set()))[0].append(wire)
    for key, index in first.items():
        trees[find(index)][1].add(key)
    return [trees[root] for root in sorted(trees)]


def _pin_end(sch: Schematic, net: Net, wire: Wire, side: int) -> Iterator[Finding]:
    end, at = wire.ends[side], wire.points[-side]
    where, n = _where(wire.sheet), side + 1
    part = sch.parts.get(str(end.obj))
    if part is None or end.sub is None or not 0 <= end.sub < len(part.pins):
        yield Finding(where, (wire.label,), f"end {n} names a pin that is not in the file "
                      f"(part {end.obj}, pin {end.sub})", at=at)
        return
    pin, objects = part.pins[end.sub], (wire.label, part.pins[end.sub].label)
    off = math.dist(at, pin.tip)
    if part.sheet != wire.sheet:
        yield Finding(where, objects, f"end {n} is on a pin of sheet {part.sheet}", at=at)
    elif off > END_TOLERANCE_MM:
        yield Finding(where, objects, f"end {n} is off the pin tip", at=at, measured=off,
                      limit=END_TOLERANCE_MM)
    if pin.net != net.name:
        yield Finding(where, objects, f"end {n} is on a pin of net {pin.net or 'none'}", at=at)


def _joint_end(net: Net, wire: Wire, side: int) -> Iterator[Finding]:
    """An end on another wire: wire `obj` of the same net, on the segment ending in point `sub`."""
    end, at = wire.ends[side], wire.points[-side]
    where, n = _where(wire.sheet), side + 1
    known = end.obj is not None and 0 <= end.obj < len(net.wires) and end.obj != wire.index
    target = net.wires[end.obj] if known and end.obj is not None else None
    if target is None or end.sub is None or not 0 <= end.sub < len(target.points):
        yield Finding(where, (wire.label,), f"end {n} names wire {end.obj} point {end.sub}, "
                      "which the net does not have", at=at)
        return
    objects = (wire.label, target.label)
    off = point_segment_distance(at, target.points[max(end.sub - 1, 0)], target.points[end.sub])
    if target.sheet != wire.sheet:
        yield Finding(where, objects, f"end {n} is on a wire of sheet {target.sheet}", at=at)
    elif off > END_TOLERANCE_MM:
        yield Finding(where, objects, f"end {n} is not on the segment that ends in point "
                      f"{end.sub} of its target", at=at, measured=off, limit=END_TOLERANCE_MM)
    if end.bus is not None and end.bus != net.id:
        yield Finding(where, objects, f"end {n} names net {end.bus}, the wire is in net {net.id}",
                      at=at)


def wire_form(scene: Scene) -> GateResult:
    sch = scene.sch
    gate = GateResult("SCH-WIRE-FORM", "wires start on a pin and end on a pin or a wire point",
                      limits={"end_tolerance_mm": END_TOLERANCE_MM, "min_wire_mm": MIN_WIRE_MM})
    wires = starts_off_pin = free = 0
    for net in sch.nets:
        wired: set[tuple[str, int]] = set()
        for wire in net.wires:
            wires += 1
            where, objects = _where(wire.sheet), (wire.label,)
            if len(wire.points) < 2:
                gate.add(Finding(where, objects, "wire has fewer than two points"))
                continue
            if wire.ends[0].kind != "Pin":
                starts_off_pin += 1
                gate.add(Finding(where, objects, f"starts on {wire.ends[0].kind}, not on a pin: "
                                 "DipTrace redraws such a wire when it opens the file",
                                 at=wire.points[0]))
            for side, end in enumerate(wire.ends):
                if end.kind == "Free":
                    free += 1
                    gate.add(Finding(where, objects, f"end {side + 1} is free",
                                     at=wire.points[-side]))
                elif end.kind == "Pin":
                    wired.add((str(end.obj), end.sub if end.sub is not None else -1))
                    gate.findings.extend(_pin_end(sch, net, wire, side))
                elif end.kind == "Wire":
                    gate.findings.extend(_joint_end(net, wire, side))
                elif side == 1:
                    gate.add(Finding(where, objects, f"ends on {end.kind}, not on a pin or a wire",
                                     at=wire.points[-1]))
            if wire.length < MIN_WIRE_MM:
                gate.add(Finding(where, objects, "wire is too short, DipTrace may save it as a "
                                 "point", at=wire.points[0], measured=wire.length,
                                 limit=MIN_WIRE_MM))
        for part_id, index in net.pins:
            part = sch.parts.get(part_id)
            if part is None or index >= len(part.pins):
                gate.add(Finding("schematic", (net.name,), f"the net lists part {part_id} pin "
                                 f"{index}, which is not in the file"))
            elif (part_id, index) not in wired:
                pin = part.pins[index]
                message = "pin is listed in the net and has no wire on its tip" \
                    if pin.net == net.name else \
                    f"the net lists this pin, the part puts it on net {pin.net or 'none'}"
                gate.add(Finding(_where(part.sheet), (pin.label, net.name), message, at=pin.tip))
        for tree, pins in _net_trees(net):
            if len(pins) < 2 and len(tree[0].points) >= 2:
                gate.add(Finding(_where(tree[0].sheet), (tree[0].label,), "drawn tree of the net "
                                 f"reaches {len(pins)} pin(s), a connection needs two",
                                 at=tree[0].points[0]))
    gate.numbers.update(wires=wires, starts_off_pin=starts_off_pin, free_ends=free)
    gate.close()
    _per_sheet(gate, scene.sheets())
    return gate


# --------------------------------------------------------------------------- SCH-CROSSING


def _trimmed(item: Item, part: str | None) -> Shape | None:
    """The wire segment without its last 0.05 mm on a pin of `part`."""
    wire: Wire = item.ref
    pts = list(item.shape.points)
    if len(pts) < 2:
        return item.shape
    for side, owner in _pinned(wire).items():
        if owner != part or item.seg != (0 if side == 0 else len(wire.points) - 2):
            continue
        near, far = (0, 1) if side == 0 else (1, 0)
        length = math.dist(pts[0], pts[1])
        if length <= OWN_PIN_TRIM_MM:
            return None
        t = OWN_PIN_TRIM_MM / length
        pts[near] = (pts[near][0] + (pts[far][0] - pts[near][0]) * t,
                     pts[near][1] + (pts[far][1] - pts[near][1]) * t)
    return Shape((pts[0], pts[1]))


def crossing(scene: Scene) -> GateResult:
    gate = GateResult("SCH-CROSSING", "no wire crosses, touches or overlaps a foreign net, "
                      "pin stub or symbol", limits={"touch_tolerance_mm": TOUCH_TOLERANCE_MM})
    worst = _Worst()
    kinds: dict[str, dict[str, int]] = {}
    for sheet in scene.sheets():
        seen: dict[str, set[tuple[str, str]]] = defaultdict(set)
        for a, b in scene.pairs(sheet, TOUCH_TOLERANCE_MM, frozenset({"wire"}),
                                frozenset({"wire", "pin", "symbol"})):
            if b.nets and b.nets == a.nets:
                continue  # the wire's own net: another wire, a pin or a port of it
            shape = a.shape if b.kind != "symbol" else _trimmed(a, b.part)
            if shape is None or distance(shape, b.shape) >= TOUCH_TOLERANCE_MM:
                continue
            if b.kind == "wire":
                p, q = a.shape.points[0], a.shape.points[-1]
                r, s = b.shape.points[0], b.shape.points[-1]
                if collinear_overlap(p, q, r, s, TOUCH_TOLERANCE_MM) > TOUCH_TOLERANCE_MM:
                    what, message = "overlaps", "wires of different nets overlap on one line"
                elif segments_cross(p, q, r, s):
                    what, message = "crossings", "wires of different nets cross"
                else:
                    what, message = "touches", "wires of different nets touch"
            elif b.kind == "pin":
                what, message = "pin_stub", "wire runs on a pin stub of another net"
            else:
                what, message = "symbol", "wire runs through a symbol"
            seen[what].add((a.label, b.label))
            worst.add(Finding(_where(sheet), (a.label, b.label), message,
                              at=nearest_point(shape, b.shape), measured=0.0))
        for a, b in scene.pairs(sheet, TOUCH_TOLERANCE_MM, frozenset({"line"}),
                                frozenset({"line"})):
            if a.ref == b.ref:
                continue
            p, q, r, s = *a.shape.points, *b.shape.points
            if segments_cross(p, q, r, s) or \
                    collinear_overlap(p, q, r, s, TOUCH_TOLERANCE_MM) > TOUCH_TOLERANCE_MM:
                seen["documentary"].add((a.label, b.label))
                worst.add(Finding(_where(sheet), (a.label, b.label),
                                  "documentary lines cross or overlap",
                                  at=nearest_point(a.shape, b.shape), measured=0.0))
        kinds[sheet] = {what: len(seen[what]) for what in
                        ("crossings", "touches", "overlaps", "pin_stub", "symbol", "documentary")}
    worst.into(gate)
    gate.numbers["wire_segments"] = sum(i.kind == "wire" for v in scene.items.values() for i in v)
    for what in ("crossings", "touches", "overlaps", "pin_stub", "symbol", "documentary"):
        gate.numbers[what] = sum(k[what] for k in kinds.values())
    gate.numbers["kinds_per_sheet"] = kinds
    _geometry_limits(gate, scene.sch)
    gate.close()
    _per_sheet(gate, scene.sheets())
    return gate


# --------------------------------------------------------------------------- SCH-CLEARANCE


def _stacked_ports(a: Part, b: Part) -> bool:
    if not (a.port and b.port and a.style == b.style and a.pins and b.pins):
        return False
    return abs(math.dist(a.pins[0].tip, b.pins[0].tip) - PORT_PITCH_MM) <= TOUCH_TOLERANCE_MM


def _reached_parts(sch: Schematic) -> dict[int, set[str]]:
    """id(wire) -> parts with a pin of the wire's net whose tip lies on the wire."""
    tips: dict[tuple[str, str], list[Pin]] = defaultdict(list)
    for part in sch.parts.values():
        for pin in part.pins:
            if pin.net:
                tips[(part.sheet, pin.net)].append(pin)
    out: dict[int, set[str]] = {}
    for wire in sch.wires():
        segments = list(zip(wire.points, wire.points[1:], strict=False))
        out[id(wire)] = {
            pin.part.id for pin in tips[(wire.sheet, wire.net)]
            if any(point_segment_distance(pin.tip, a, b) <= END_TOLERANCE_MM for a, b in segments)
        }
    return out


def clearance(scene: Scene) -> GateResult:
    gate = GateResult("SCH-CLEARANCE", "symbols and pin stubs keep clear of other nets",
                      limits={"clearance_mm": CLEARANCE_MM, "port_pitch_mm": PORT_PITCH_MM})
    worst = _Worst()
    checked = 0
    reached = _reached_parts(scene.sch)
    for sheet in scene.sheets():
        for a, b in scene.pairs(sheet, CLEARANCE_MM, frozenset({"symbol", "pin"}),
                                frozenset({"symbol", "pin", "wire"})):
            if a.nets & b.nets:
                continue  # same net may touch
            if b.kind != "wire" and a.part == b.part:
                continue  # one part: its own glyph and pins
            if b.kind == "wire" and a.kind == "symbol" and a.part in reached[id(b.ref)]:
                continue  # a wire on a pin tip of this part; SCH-CROSSING checks "through"
            if a.kind == "symbol" and b.kind == "symbol" and _stacked_ports(a.ref, b.ref):
                continue
            checked += 1
            gap = distance(a.shape, b.shape)
            if gap < CLEARANCE_MM:
                owners = (a.ref.part.refdes if a.kind == "pin" else a.ref.refdes,
                          b.label if b.kind == "wire" else
                          b.ref.part.refdes if b.kind == "pin" else b.ref.refdes)
                worst.add(Finding(_where(sheet), (a.label, b.label),
                                  "closer than the clearance to another net",
                                  at=nearest_point(a.shape, b.shape), measured=gap,
                                  limit=CLEARANCE_MM), tuple(sorted(owners)))
    worst.into(gate)
    gate.numbers["pairs_measured"] = checked
    gate.numbers["contacts_under_0.1mm"] = sum(
        (f.measured or 0.0) < 0.1 for f in gate.findings)
    _geometry_limits(gate, scene.sch)
    gate.close()
    _per_sheet(gate, scene.sheets())
    return gate


# ------------------------------------------------------------------------ SCH-CONTACT


def _ends_touch(a: Shape, b: Shape, limit: float) -> bool:
    """An end or corner of one wire segment lies on the other: drawn as a junction."""
    pa, pb = a.points, b.points
    if len(pa) < 2 or len(pb) < 2:
        return distance(a, b) < limit
    return (any(point_segment_distance(p, pb[0], pb[1]) < limit for p in pa)
            or any(point_segment_distance(p, pa[0], pa[1]) < limit for p in pb))


def contact(scene: Scene) -> GateResult:
    """Wires and pin stubs only: a symbol's glyph is a picture, these are the circuit."""
    gate = GateResult("SCH-CONTACT", "wires and pins of different nets do not touch",
                      limits={"contact_mm": CONTACT_MM})
    worst = _Worst()
    checked = 0
    for sheet in scene.sheets():
        for a, b in scene.pairs(sheet, CONTACT_MM, frozenset({"wire", "pin"}),
                                frozenset({"wire", "pin"})):
            if a.nets & b.nets or (a.kind == "pin" and b.kind == "pin" and a.part == b.part):
                continue
            if a.kind == "pin" and not a.nets and b.kind == "pin" and not b.nets:
                continue  # two unconnected pins: SCH-NET decides about each
            checked += 1
            both_wires = a.kind == "wire" and b.kind == "wire"
            if both_wires and not _ends_touch(a.shape, b.shape, CONTACT_MM):
                continue  # a plain crossing joins nothing; SCH-CROSSING remarks on it
            gap = distance(a.shape, b.shape)
            if gap < CONTACT_MM:
                worst.add(Finding(_where(sheet), (a.label, b.label),
                                  "two nets drawn in contact: DipTrace and a reader take "
                                  "this for a connection",
                                  at=nearest_point(a.shape, b.shape), measured=gap,
                                  limit=CONTACT_MM), tuple(sorted((a.label, b.label))))
    worst.into(gate)
    gate.numbers["pairs_measured"] = checked
    gate.close()
    _per_sheet(gate, scene.sheets())
    return gate


# --------------------------------------------------------------------------- SCH-TEXT


def text(scene: Scene) -> GateResult:
    gate = GateResult("SCH-TEXT", "no visible text lies on another text, a wire, a pin stub "
                      "or a foreign symbol", limits={"margin_mm": TEXT_MARGIN_MM})
    worst = _Worst()
    for sheet in scene.sheets():
        for a, b in scene.pairs(sheet, TEXT_MARGIN_MM, frozenset({"text"}),
                                frozenset({"text", "wire", "pin", "symbol", "line"})):
            mark: Text = a.ref
            if b.kind == "text" and mark.internal and b.ref.internal and a.part == b.part:
                continue  # two texts of one library symbol
            if b.kind == "pin" and mark.internal and a.part == b.part:
                continue  # a pin name beside its own pins
            if b.kind == "symbol" and a.part == b.part:
                continue  # a part's own symbol is not foreign
            gap = distance(a.shape, b.shape)
            if gap < TEXT_MARGIN_MM:
                what = {"text": "another text", "wire": "a wire", "pin": "a pin stub",
                        "symbol": "a foreign symbol", "line": "a documentary line"}[b.kind]
                worst.add(Finding(_where(sheet), (a.label, b.label), f"text lies on {what}",
                                  at=nearest_point(a.shape, b.shape), measured=gap,
                                  limit=TEXT_MARGIN_MM))
    worst.into(gate)
    texts = scene.sch.texts()
    _unplaced(gate, scene.sch)
    gate.numbers.update(
        texts=len(texts), pin_names_modelled=sum(t.role == "pin_name" for t in texts),
        pin_numbers_not_modelled=scene.sch.stats["pin_numbers_not_modelled"],
        default_font_pt=scene.sch.stats["default_font_pt"],
    )
    _geometry_limits(gate, scene.sch)
    gate.close()
    _per_sheet(gate, scene.sheets())
    return gate


# --------------------------------------------------------------------------- SCH-LABEL-OWNER


def label_owner(scene: Scene) -> GateResult:
    sch = scene.sch
    gate = GateResult("SCH-LABEL-OWNER", "every label stands by its own part",
                      limits={"reach_mm": LABEL_REACH_MM})
    boxes: dict[str, list[tuple[Part, Box]]] = defaultdict(list)
    grids: dict[str, Grid] = defaultdict(lambda: Grid(10.0))
    for part in sch.parts.values():
        if part.box is not None:
            boxes[part.sheet].append((part, part.box))
            grids[part.sheet].add(part.box)
    labels = 0
    for part in sch.parts.values():
        own = part.box
        if own is None:
            continue
        for mark in part.texts:
            if mark.role not in ("refdes", "value") or mark.estimated:
                continue
            labels += 1
            gap = box_gap(mark.box, own)
            centre = ((mark.box[0] + mark.box[2]) / 2, (mark.box[1] + mark.box[3]) / 2)
            if gap > LABEL_REACH_MM:
                gate.add(Finding(_where(part.sheet), (mark.label,), "label is too far from its "
                                 "part", at=centre, measured=gap, limit=LABEL_REACH_MM))
                continue
            rivals = [(box_gap(mark.box, box), other.refdes)
                      for i in grids[part.sheet].near(mark.box, gap)
                      for other, box in [boxes[part.sheet][i]] if other is not part]
            rivals = [r for r in rivals if r[0] <= gap]
            if rivals:
                other_gap, other_ref = min(rivals)
                gate.add(Finding(_where(part.sheet), (mark.label, f"{other_ref} symbol"),
                                 f"label is {gap:.2f} mm from its own part and {other_gap:.2f} mm "
                                 "from another", at=centre, measured=gap, limit=other_gap))
    gate.numbers["labels"] = labels
    _unplaced(gate, sch, ("refdes", "value"))
    gate.close()
    _per_sheet(gate, scene.sheets())
    return gate


# --------------------------------------------------------------------------- SCH-POWER-UP


def is_ground(sch: Schematic, net: str) -> bool:
    return net in sch.ground_names or bool(GROUND_NAME.match(net))


def power_up(scene: Scene) -> GateResult:
    sch = scene.sch
    gate = GateResult("SCH-POWER-UP", "supply flags above, ground symbols below",
                      limits={"vertical_tolerance_deg": VERTICAL_TOLERANCE_DEG})
    fed: dict[tuple[str, int], list[Point]] = defaultdict(list)
    for wire in sch.wires():
        if len(wire.points) < 2:
            continue
        for side, end in enumerate(wire.ends):
            if end.kind == "Pin":
                fed[(str(end.obj), end.sub or 0)].append(wire.points[-1 if side == 0 else 0])
    flags = grounds = 0
    for part in sch.parts.values():
        if not (part.port and part.pins and part.pins[0].power and part.pins[0].net):
            continue
        pin = part.pins[0]
        ground = is_ground(sch, pin.net or "")
        grounds += ground
        flags += not ground
        what = "ground symbol" if ground else "supply flag"
        want = 1.0 if ground else -1.0  # the pin leaves a ground symbol upwards
        dx, dy = pin.tip[0] - pin.base[0], pin.tip[1] - pin.base[1]
        lean = math.degrees(math.atan2(abs(dx), dy * want)) if (dx or dy) else 180.0
        where, objects = _where(part.sheet), (part.refdes, pin.net or "")
        if lean > VERTICAL_TOLERANCE_DEG:
            gate.add(Finding(where, objects, f"{what} is turned: its pin must point "
                             f"{'up' if ground else 'down'}", at=pin.tip, measured=lean,
                             limit=VERTICAL_TOLERANCE_DEG))
        for other in fed.get((part.id, 0), []):
            drop = (pin.tip[1] - other[1]) * want  # > 0: the symbol is on the wrong side
            if drop > END_TOLERANCE_MM:
                gate.add(Finding(where, objects, f"{what} sits {'above' if ground else 'below'} "
                                 "the point it feeds", at=other, measured=drop, limit=0.0))
    gate.numbers.update(supply_flags=flags, ground_symbols=grounds)
    gate.close()
    _per_sheet(gate, scene.sheets())
    return gate


# --------------------------------------------------------------------------- SCH-LOCAL


def _trees(sch: Schematic) -> dict[tuple[str, int], frozenset[tuple[str, int]]]:
    """Pin -> the pins its drawn tree reaches (itself included)."""
    return {key: frozenset(pins) for net in sch.nets for _, pins in _net_trees(net)
            for key in pins}


def local(scene: Scene) -> GateResult:
    sch = scene.sch
    gate = GateResult("SCH-LOCAL", "local two-pin parts are wired, not labelled",
                      limits={"reach_mm": LOCAL_REACH_MM, "prefixes": list(PASSIVE_PREFIXES)})
    trees = _trees(sch)
    by_net: dict[tuple[str, str], list[Pin]] = defaultdict(list)
    for part in sch.parts.values():
        if not part.port:
            for pin in part.pins:
                if pin.net:
                    by_net[(part.sheet, pin.net)].append(pin)
    candidates = 0
    for part in sch.parts.values():
        prefix = re.match(r"[A-Za-z]+", part.refdes)
        if part.port or part.library_pin_count != 2 or len(part.pins) != 2 or \
                prefix is None or prefix.group(0).upper() not in PASSIVE_PREFIXES:
            continue
        candidates += 1
        reached = [trees.get((part.id, pin.index), frozenset()) - {(part.id, pin.index)}
                   for pin in part.pins]
        if not all(r and all(sch.parts[p].port for p, _ in r) for r in reached):
            continue
        near = [(math.dist(pin.tip, other.tip), other) for pin in part.pins
                for other in by_net[(part.sheet, pin.net or "")] if other.part is not part]
        near = [n for n in near if n[0] <= LOCAL_REACH_MM]
        if near:
            gap, other = min(near, key=lambda n: (n[0], n[1].label))
            gate.add(Finding(_where(part.sheet), (part.refdes, other.label, other.net or ""),
                             "both pins go only to net ports although a pin of the same net is "
                             "near: wire it", at=part.at, measured=gap, limit=LOCAL_REACH_MM))
    gate.numbers["two_pin_parts"] = candidates
    gate.close()
    _per_sheet(gate, scene.sheets())
    return gate


# --------------------------------------------------------------------------- SCH-PAGE


def page(scene: Scene) -> GateResult:
    sch = scene.sch
    gate = GateResult("SCH-PAGE", "everything is inside the sheet margins")
    if not any(sheet.area for sheet in sch.sheets.values()):
        return not_run(gate.id, gate.title, "the file has no sheet sizes")
    objects = 0
    for sheet in scene.sheets():
        area = sch.sheets[sheet].area if sheet in sch.sheets else None
        things = [(i.label, i.shape) for i in scene.items[sheet]]
        things += [(label, shape) for s, shape, label in sch.frames if s == sheet]
        if area is None:
            if things:
                gate.add(Finding(_where(sheet), (), "sheet has objects and no page size"))
            continue
        out: dict[str, tuple[float, Point]] = {}
        for label, shape in things:
            objects += 1
            box = shape.box
            if not box_inside(box, area, END_TOLERANCE_MM):
                over = max(area[0] - box[0], area[1] - box[1], box[2] - area[2], box[3] - area[3])
                if over > out.get(label, (0.0, (0.0, 0.0)))[0]:
                    out[label] = (over, shape.centre())
        for label, (over, at) in out.items():
            gate.add(Finding(_where(sheet), (label,), "outside the sheet margins", at=at,
                             measured=over, limit=0.0))
    for refdes in sch.stats["parts_without_symbol"]:
        gate.add(Finding("schematic", (refdes,), "part has no symbol in the file's library, "
                         "its place cannot be checked"))
    gate.numbers["objects"] = objects
    gate.close()
    _per_sheet(gate, scene.sheets())
    return gate


# --------------------------------------------------------------------------- SCH-NATIVE


def pin_records(sch: Schematic) -> list[tuple[str, str, int, str, str, str, bool]]:
    """(RefDes, section, pin index, pad number, pin name, net, NC) for every pin."""
    return sorted((p.refdes, p.section, pin.index, pin.number, pin.name, pin.net or "",
                   pin.not_connected) for p in sch.parts.values() for pin in p.pins)


def _drawn(sch: Schematic) -> dict[tuple[str, str], list[tuple[Point, Point]]]:
    lines: dict[tuple[str, str], list[tuple[Point, Point]]] = defaultdict(list)
    for wire in sch.wires():
        lines[(wire.net, wire.sheet)] += [(a, b) for a, b in
                                          zip(wire.points, wire.points[1:], strict=False) if a != b]
    return lines


def _uncovered(a: list[tuple[Point, Point]], b: list[tuple[Point, Point]]) -> Point | None:
    """A point of the lines `a` that the lines `b` do not draw, or None."""
    tol = NATIVE_LINE_TOLERANCE_MM
    for p, q in a:
        length = math.dist(p, q)
        cuts = {0.0, 1.0}
        for r, s in b:
            for end in (r, s):
                if point_segment_distance(end, p, q) <= tol:
                    cuts.add(max(0.0, min(1.0, math.dist(p, end) / length)))
        marks = sorted(cuts)
        for t0, t1 in zip(marks, marks[1:], strict=False):
            mid = (p[0] + (q[0] - p[0]) * (t0 + t1) / 2, p[1] + (q[1] - p[1]) * (t0 + t1) / 2)
            if (t1 - t0) * length > tol and not any(
                    point_segment_distance(mid, r, s) <= tol for r, s in b):
                return mid
    return None


def native(sch: Schematic, folder: Path | None) -> GateResult:
    gate = GateResult("SCH-NATIVE", "DipTrace opens, saves and checks the file without a change",
                      limits={"line_tolerance_mm": NATIVE_LINE_TOLERANCE_MM})
    if folder is None:
        return not_run(gate.id, gate.title, "no native acceptance folder given (--native)")

    def fail(message: str, *objects: str) -> None:
        gate.add(Finding("native run", objects, message))

    try:
        result = json.loads((folder / "result.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        fail(f"result.json cannot be read: {error}")
        return gate.close()
    digest = hashlib.sha256(sch.path.read_bytes()).hexdigest()
    if result.get("source_sha256") != digest or result.get("source_sha256_after", digest) != digest:
        fail("the run was made on another file: source_sha256 does not match")
    if result.get("completed") is not True:
        fail("the run did not complete")
    statuses = {"result.json": result.get("erc_status")}
    try:
        statuses["erc.json"] = json.loads(
            (folder / "erc.json").read_text(encoding="utf-8")).get("status")
    except (OSError, ValueError) as error:
        fail(f"erc.json cannot be read: {error}")
    for name, status in statuses.items():
        if status != "no_errors_found":
            fail(f"DipTrace ERC is '{status}' in {name}, required 'no_errors_found'")
    source_pins, source_lines = pin_records(sch), _drawn(sch)
    copies = [folder / name for name in NATIVE_COPIES if (folder / name).is_file()]
    if not copies:
        fail(f"no saved copy ({' or '.join(NATIVE_COPIES)}) in the folder")
    for copy in copies:
        try:
            saved = read_schematic(copy)
        except (OSError, ValueError) as error:
            fail(f"cannot be read: {error}", copy.name)
            continue
        saved_pins = pin_records(saved)
        if saved_pins != source_pins:
            changed = sorted(set(saved_pins) ^ set(source_pins))
            fail(f"{len(changed)} pin record(s) differ, first: {changed[0]}", copy.name)
        saved_lines = _drawn(saved)
        for key in sorted(set(source_lines) | set(saved_lines)):
            lost = _uncovered(source_lines.get(key, []), saved_lines.get(key, []))
            extra = _uncovered(saved_lines.get(key, []), source_lines.get(key, []))
            for at, message in ((lost, "DipTrace's copy lacks a line of the source"),
                                (extra, "DipTrace's copy draws a line the source does not have")):
                if at is not None:
                    gate.add(Finding(_where(key[1]), (copy.name, key[0]), message, at=at))
    gate.numbers.update(erc=str(result.get("erc_status")), copies_compared=len(copies),
                        pin_records=len(source_pins))
    return gate.close()


def run_schematic_gates(
    path: Path, native_folder: Path | None = None, rules_file: Path | None = None
) -> list[GateResult]:
    """First the gates that can stop the circuit, then the remarks on the drawing."""
    sch = read_schematic(path)
    scene = Scene(sch)
    return [*run_electrical_gates(sch, rules_file), contact(scene), wire_form(scene),
            native(sch, native_folder),
            crossing(scene), clearance(scene), text(scene), label_owner(scene),
            power_up(scene), local(scene), page(scene)]
