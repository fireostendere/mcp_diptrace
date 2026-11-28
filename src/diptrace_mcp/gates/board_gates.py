"""Board gates. Limits live here, at the top; docs/QUALITY_GATES.md gives their source."""

from __future__ import annotations

import fnmatch
import hashlib
import json
import math
from collections import defaultdict
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .board_reader import Board, Pad, Segment, read_board
from .geom import (
    Grid,
    Point,
    Shape,
    box_of,
    distance,
    nearest_point,
    point_in_polygon,
    polygon_area,
)
from .model import Finding, GateResult, not_run
from .text import GROUND_NAME, SUPPLY_NAME

# PCB-UNROUTED
CONTACT_TOLERANCE_MM = 0.001  # copper nearer than this is joined
# DipTrace's router sets copper at exactly the clearance and the file keeps four decimals:
# its own traces measure 0.19997 mm against a 0.2 mm rule. Half a micrometre is rounding.
CLEARANCE_ROUNDING_MM = 0.0005
# PCB-ANGLES
ANGLE_TOLERANCE_DEG = 0.5
ANGLE_MIN_SEGMENT_MM = 0.01  # a shorter segment is coordinate rounding, not a direction
# PCB-WIDTH
DEFAULT_SUPPLY_WIDTH_MM = 0.5
DEFAULT_COPPER_OZ = 1.0
DEFAULT_TEMPERATURE_RISE_C = 10.0
IPC2221_K_OUTER, IPC2221_K_INNER, IPC2221_B, IPC2221_C = 0.048, 0.024, 0.44, 0.725
MIL_PER_OZ, MM_PER_MIL = 1.378, 0.0254
# PCB-VIAS
LAYER_CHANGE_TOLERANCE_MM = 0.01  # two trace ends this close on two layers are one point
# PCB-STITCH
STITCH_CM2_PER_VIA = 4.0
STITCH_REACH_MM = 25.0
STITCH_SAMPLE_MM = 1.0
# PCB-SILK
SILK_MIN_HEIGHT_MM = 0.8
SILK_UPSIDE_DOWN_TOLERANCE_DEG = 1.0
# PCB-DIFFPAIR
DIFFPAIR_LENGTH_MM = 1.5
DIFFPAIR_SUFFIXES = (("_DP", "_DM"), ("D+", "D-"))
# PCB-CLEARANCE: which DRC value applies to a pair of copper kinds
CLEARANCE_KEYS = {
    ("trace", "trace"): "TraceToTrace", ("trace", "via"): "TraceToVia",
    ("pad", "trace"): "TraceToPad", ("smd", "trace"): "TraceToSmd",
    ("via", "via"): "ViaToVia", ("pad", "via"): "ViaToPad", ("smd", "via"): "ViaToSmd",
}
REFILL = "open the board in DipTrace, run Objects > Update All Copper Pours, save, export again"


@dataclass(frozen=True)
class Copper:
    kind: str  # trace | via | pad | smd
    label: str
    net: str | None
    shape: Shape
    node: int
    ref: Any


class Layout:
    """Copper of every layer, indexed for neighbour queries."""

    def __init__(self, board: Board) -> None:
        self.board = board
        self.node_count = len(board.pads) + len(board.segments)
        self.layers: dict[int, tuple[list[Copper], Grid]] = {}
        for layer in sorted(set(board.layers) | {s.layer for s in board.segments}):
            items: list[Copper] = []
            for node, pad in enumerate(board.pads):
                if pad.on(layer):
                    kind = "via" if pad.via else "pad" if pad.through else "smd"
                    items.append(Copper(kind, pad.label, pad.net, pad.shape, node, pad))
            for offset, seg in enumerate(board.segments):
                if seg.layer == layer:
                    items.append(Copper("trace", seg.label, seg.net, seg.shape,
                                        len(board.pads) + offset, seg))
            grid = Grid(2.0)
            for item in items:
                grid.add(item.shape.box)
            self.layers[layer] = (items, grid)

    def pairs(self, layer: int, reach: float) -> Iterator[tuple[Copper, Copper]]:
        items, grid = self.layers[layer]
        for i, a in enumerate(items):
            for j in grid.near(a.shape.box, reach):
                if j > i:
                    yield a, items[j]


def _mid(seg: Segment) -> Point:
    return ((seg.a[0] + seg.b[0]) / 2.0, (seg.a[1] + seg.b[1]) / 2.0)


def is_ground(net: str | None) -> bool:
    return bool(net) and bool(GROUND_NAME.match(net or ""))


def _reader_limits(gate: GateResult, board: Board) -> None:
    for key in ("bottom_components", "arc_segments_as_chords", "outline_arcs_as_chords"):
        gate.numbers[key] = board.stats[key]
    gate.numbers["pad_shapes_as_rectangle"] = sum(board.stats["pad_shapes_as_rectangle"].values())


class _Worst:
    """Keeps, per pair of objects, the closest approach."""

    def __init__(self) -> None:
        self.found: dict[tuple[str, ...], Finding] = {}

    def add(self, key: tuple[str, ...], finding: Finding) -> None:
        old = self.found.get(key)
        if old is None or (finding.measured or 0.0) < (old.measured or 0.0):
            self.found[key] = finding


# --------------------------------------------------------------------------- PCB-UNROUTED


def _islands(layout: Layout, with_pours: bool) -> dict[str, list[list[Pad]]]:
    """Net -> groups of component pads that copper joins, largest first."""
    board = layout.board
    parent = list(range(layout.node_count + len(board.pours)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for layer in layout.layers:
        for a, b in layout.pairs(layer, CONTACT_TOLERANCE_MM):
            if a.net and a.net == b.net and find(a.node) != find(b.node) \
                    and distance(a.shape, b.shape) <= CONTACT_TOLERANCE_MM:
                parent[find(a.node)] = find(b.node)
        if not with_pours:
            continue
        for index, item in enumerate(board.pours):
            if not (item.poured and item.layer == layer and item.net and len(item.outline) > 2):
                continue
            for copper in layout.layers[layer][0]:
                if copper.net == item.net and point_in_polygon(copper.shape.centre(), item.outline):
                    parent[find(copper.node)] = find(layout.node_count + index)
    groups: dict[str, dict[int, list[Pad]]] = defaultdict(lambda: defaultdict(list))
    for node, pad in enumerate(board.pads):
        if pad.net and not pad.via:
            groups[pad.net][find(node)].append(pad)
    return {net: sorted(found.values(), key=lambda g: (-len(g), g[0].label))
            for net, found in groups.items()}


def unrouted(layout: Layout) -> GateResult:
    board = layout.board
    gate = GateResult("PCB-UNROUTED", "every net is joined by copper, no ratlines",
                      limits={"contact_tolerance_mm": CONTACT_TOLERANCE_MM})
    if board.ratlines:
        gate.add(Finding("board", (), "the file holds ratlines", measured=float(board.ratlines),
                         limit=0.0))
    bare, full = _islands(layout, False), _islands(layout, True)
    nets = by_pour = 0
    for net in sorted(full):
        groups = full[net]
        if sum(len(g) for g in groups) < 2:
            continue
        nets += 1
        by_pour += len(groups) == 1 and len(bare[net]) > 1
        if len(groups) > 1:
            loose = [pad.label for group in groups[1:] for pad in group]
            gate.add(Finding("board", (net, *loose[:6]),
                             f"net is in {len(groups)} pieces: {len(loose)} pad(s) are not joined "
                             "to the largest piece by traces, vias or a poured pour",
                             at=groups[1][0].at, measured=float(len(groups)), limit=1.0))
    gate.numbers.update(nets=nets, ratlines=board.ratlines, joined_only_through_a_pour=by_pour)
    _reader_limits(gate, board)
    return gate.close()


# --------------------------------------------------------------------------- PCB-ANGLES


def angles(layout: Layout) -> GateResult:
    board = layout.board
    gate = GateResult("PCB-ANGLES", "trace segments run at 0, 45 or 90 degrees",
                      limits={"tolerance_deg": ANGLE_TOLERANCE_DEG,
                              "min_segment_mm": ANGLE_MIN_SEGMENT_MM})
    measured = 0
    total = odd = 0.0
    for seg in board.segments:
        if seg.arc or seg.length < ANGLE_MIN_SEGMENT_MM:
            continue
        measured += 1
        total += seg.length
        turn = math.degrees(math.atan2(seg.b[1] - seg.a[1], seg.b[0] - seg.a[0])) % 45.0
        off = min(turn, 45.0 - turn)
        if off > ANGLE_TOLERANCE_DEG:
            odd += seg.length
            gate.add(Finding(board.layer_name(seg.layer), (seg.label,),
                             f"segment of {seg.length:.2f} mm is off the 0/45/90 directions",
                             at=_mid(seg), measured=off, limit=ANGLE_TOLERANCE_DEG))
    gate.numbers.update(segments=measured, off_grid_mm=round(odd, 1),
                        off_grid_percent=round(100.0 * odd / total, 1) if total else 0.0,
                        arc_segments_skipped=board.stats["arc_segments_as_chords"])
    return gate.close()


# --------------------------------------------------------------------------- PCB-WIDTH


def ipc2221_width_mm(amperes: float, copper_oz: float, rise_c: float, outer: bool = True) -> float:
    """Minimum trace width for a current, IPC-2221: I = k * dT^0.44 * A^0.725, A in mil2."""
    k = IPC2221_K_OUTER if outer else IPC2221_K_INNER
    area_mil2 = math.pow(amperes / (k * math.pow(rise_c, IPC2221_B)), 1.0 / IPC2221_C)
    return area_mil2 / (copper_oz * MIL_PER_OZ) * MM_PER_MIL


def _rules(path: Path) -> tuple[dict[str, float], float, float]:
    data = json.loads(path.read_text(encoding="utf-8"))
    nets = data.get("nets") if isinstance(data, dict) else None
    if not isinstance(nets, dict) or not nets:
        raise ValueError('it needs {"nets": {"<name or pattern>": <amperes>}}')
    copper = float(data.get("copper_oz", DEFAULT_COPPER_OZ))
    rise = float(data.get("temperature_rise_c", DEFAULT_TEMPERATURE_RISE_C))
    currents = {str(name): float(value) for name, value in nets.items()}
    for label, value in (("copper_oz", copper), ("temperature_rise_c", rise), *currents.items()):
        if not (math.isfinite(value) and value > 0.0):
            raise ValueError(f"{label} must be a finite number above zero")
    return currents, copper, rise


def width(layout: Layout, rules: Path | None) -> GateResult:
    board = layout.board
    gate = GateResult("PCB-WIDTH", "power traces are wide enough for their current",
                      limits={"default_supply_width_mm": DEFAULT_SUPPLY_WIDTH_MM})
    currents: dict[str, float] = {}
    copper, rise = DEFAULT_COPPER_OZ, DEFAULT_TEMPERATURE_RISE_C
    if rules is not None:
        try:
            currents, copper, rise = _rules(rules)
        except (OSError, ValueError, TypeError) as error:
            gate.add(Finding("rules", (str(rules),), f"rules file cannot be used: {error}"))
            return gate.close()
        gate.limits.update(copper_oz=copper, temperature_rise_c=rise, source="IPC-2221")
    by_net: dict[str, list[Segment]] = defaultdict(list)
    for seg in board.segments:
        by_net[seg.net].append(seg)
    names = sorted({pad.net for pad in board.pads if pad.net} | set(by_net))
    narrowest: dict[str, float] = {}
    required: dict[str, float] = {}
    outer = {board.layers[0], board.layers[-1]} if board.layers else set()
    for pattern in currents:
        if not any(fnmatch.fnmatchcase(name, pattern) for name in names):
            gate.add(Finding("rules", (pattern,), "rule matches no net of the board"))
    for name in names:
        match = name if name in currents else next(
            (p for p in currents if fnmatch.fnmatchcase(name, p)), None)
        if match is None and (is_ground(name) or not SUPPLY_NAME.match(name)):
            continue
        segments = [s for s in by_net.get(name, []) if s.length >= ANGLE_MIN_SEGMENT_MM]
        if not segments:
            continue
        narrowest[name] = min(s.width for s in segments)
        short: list[tuple[float, int, Segment, float]] = []
        for seg in segments:
            need = DEFAULT_SUPPLY_WIDTH_MM if match is None else ipc2221_width_mm(
                currents[match], copper, rise, seg.layer in outer)
            required[name] = max(required.get(name, 0.0), need)
            if seg.width < need - 1e-9:
                short.append((seg.width - need, seg.trace, seg, need))
        if short:
            _, _, seg, need = min(short, key=lambda s: s[:2])
            basis = "house default for a supply net" if match is None else \
                f"IPC-2221 for {currents[match]:g} A"
            gate.add(Finding(board.layer_name(seg.layer), (name, seg.label),
                             f"{len(short)} segment(s), {sum(s[2].length for s in short):.1f} mm, "
                             f"are narrower than {need:.2f} mm ({basis})", at=_mid(seg),
                             measured=seg.width, limit=round(need, 3)))
    gate.numbers.update(power_nets=len(narrowest), rules_file=rules is not None,
                        narrowest_mm=narrowest,
                        required_mm={k: round(v, 3) for k, v in required.items()})
    return gate.close()


# --------------------------------------------------------------------------- PCB-VIAS


def vias(layout: Layout) -> GateResult:
    board = layout.board
    gate = GateResult("PCB-VIAS", "a trace changes layer only at a via",
                      limits={"layer_change_tolerance_mm": LAYER_CHANGE_TOLERANCE_MM})
    barrels: dict[str, list[Pad]] = defaultdict(list)
    for pad in board.pads:
        if pad.net and pad.through:
            barrels[pad.net].append(pad)

    def plated(net: str, at: Point) -> bool:
        spot = Shape((at,))
        return any(distance(spot, pad.shape) <= LAYER_CHANGE_TOLERANCE_MM for pad in barrels[net])

    changes = 0
    seen: set[tuple[str, int, int]] = set()
    for turn in board.turns:
        changes += 1
        seen.add((turn.net, round(turn.at[0] * 10), round(turn.at[1] * 10)))
        if not (turn.has_via or plated(turn.net, turn.at)):
            gate.add(Finding("board", (turn.net, f"trace {turn.net} #{turn.trace}"),
                             "trace changes layer where there is no via", at=turn.at))
    grids: dict[str, Grid] = {}
    ends: dict[str, list[tuple[Point, Segment]]] = defaultdict(list)
    for seg in board.segments:
        for end in (seg.a, seg.b):
            grids.setdefault(seg.net, Grid(1.0)).add(box_of([end]))
            ends[seg.net].append((end, seg))
    for net, grid in grids.items():
        for i, (end, seg) in enumerate(ends[net]):
            for j in grid.near(box_of([end]), LAYER_CHANGE_TOLERANCE_MM):
                other_end, other = ends[net][j]
                key = (net, round(end[0] * 10), round(end[1] * 10))
                if j <= i or other.layer == seg.layer or key in seen or \
                        math.dist(end, other_end) > LAYER_CHANGE_TOLERANCE_MM:
                    continue
                seen.add(key)
                changes += 1
                if not plated(net, end):
                    gate.add(Finding("board", (net, seg.label, other.label),
                                     f"traces on {board.layer_name(seg.layer)} and "
                                     f"{board.layer_name(other.layer)} meet where there is no via "
                                     "or through-hole pad", at=end))
    count = board.stats["vias"]
    if len(board.layers) == 2 and len({seg.layer for seg in board.segments}) > 1 and count == 0:
        gate.add(Finding("board", (), "traces run on both layers and the board has no via"))
    gate.numbers.update(layer_changes=changes, vias=count,
                        vias_on_traces=board.stats["vias_on_traces"])
    return gate.close()


# --------------------------------------------------------------------------- PCB-POUR


def pour(layout: Layout) -> GateResult:
    board = layout.board
    gate = GateResult("PCB-POUR", "poured GND planes on both outer layers, thermals on "
                      "through-hole pads")
    outer = list(dict.fromkeys([board.layers[0], board.layers[-1]])) if board.layers else []
    holes = sum(1 for pad in board.pads if pad.through and not pad.via and is_ground(pad.net))
    poured = 0
    if not outer:
        gate.add(Finding("board", (), "the file names no copper layer"))
    for layer in outer:
        found = [p for p in board.pours if p.layer == layer and is_ground(p.net)]
        if not found:
            gate.add(Finding(board.layer_name(layer), (), "no GND pour on this outer layer"))
        for item in found:
            poured += item.poured
            if not item.poured:
                gate.add(Finding(board.layer_name(layer), (item.net or "",),
                                 f"pour is not poured: {REFILL}"))
            if holes and "spoke" not in item.spoke.casefold():
                gate.add(Finding(board.layer_name(layer), (item.net or "",),
                                 f"through-hole pads join the pour '{item.spoke or 'unset'}', "
                                 "not by thermal spokes", measured=float(holes)))
    gate.numbers.update(outer_layers=len(outer), pours=len(board.pours), poured_gnd_pours=poured,
                        through_hole_gnd_pads=holes)
    return gate.close()


# --------------------------------------------------------------------------- PCB-STITCH


def stitch(layout: Layout) -> GateResult:
    board = layout.board
    gate = GateResult("PCB-STITCH", "GND vias tie the two planes together across the board",
                      limits={"cm2_per_via": STITCH_CM2_PER_VIA, "reach_mm": STITCH_REACH_MM,
                              "sample_mm": STITCH_SAMPLE_MM})
    if len(board.layers) < 2 or len(board.outline) < 3:
        return not_run(gate.id, gate.title, "needs two copper layers and a board outline")
    area = polygon_area(board.outline) / 100.0
    ties = [pad.at for pad in board.pads if pad.via and is_ground(pad.net)]
    anchors = ties + [pad.at for pad in board.pads
                      if pad.through and not pad.via and is_ground(pad.net)]
    need = math.ceil(area / STITCH_CM2_PER_VIA - 1e-9)
    if len(ties) < need:
        gate.add(Finding("board", ("GND",), f"{len(ties)} GND via(s) on {area:.1f} cm2, at least "
                         f"one per {STITCH_CM2_PER_VIA:g} cm2 is required",
                         measured=float(len(ties)), limit=float(need)))
    cells: dict[tuple[int, int], list[Point]] = defaultdict(list)
    for at in anchors:
        cells[(math.floor(at[0] / STITCH_REACH_MM), math.floor(at[1] / STITCH_REACH_MM))].append(at)
    x0, y0, x1, y1 = box_of(board.outline)
    worst: tuple[float, Point] = (0.0, (x0, y0))
    samples = far = 0
    for i in range(int((x1 - x0) / STITCH_SAMPLE_MM) + 1):
        for j in range(int((y1 - y0) / STITCH_SAMPLE_MM) + 1):
            p = (x0 + (i + 0.5) * STITCH_SAMPLE_MM, y0 + (j + 0.5) * STITCH_SAMPLE_MM)
            if not point_in_polygon(p, board.outline):
                continue
            samples += 1
            cx, cy = math.floor(p[0] / STITCH_REACH_MM), math.floor(p[1] / STITCH_REACH_MM)
            near = min((math.dist(p, at) for dx in (-1, 0, 1) for dy in (-1, 0, 1)
                        for at in cells.get((cx + dx, cy + dy), ())), default=math.inf)
            if near > STITCH_REACH_MM:
                far += 1
                near = min((math.dist(p, at) for at in anchors), default=math.inf)
            if near > worst[0]:
                worst = (near, p)
    if far:
        gate.add(Finding("board", ("GND",), f"{100.0 * far / samples:.0f} % of the board is "
                         "farther from a GND via or through-hole GND pad than allowed",
                         at=worst[1], measured=worst[0] if math.isfinite(worst[0]) else None,
                         limit=STITCH_REACH_MM))
    gate.numbers.update(gnd_vias=len(ties), required_vias=need, board_cm2=round(area, 1),
                        farthest_mm=round(worst[0], 1) if math.isfinite(worst[0]) else "no anchor")
    return gate.close()


# --------------------------------------------------------------------------- PCB-SILK


def _on_board(shape: Shape, outline: tuple[Point, ...]) -> bool:
    edges = list(Shape(outline, filled=True).edges())
    return all(point_in_polygon(p, outline) for p in shape.points) and all(
        distance(Shape((a, b), shape.radius), Shape((c, d))) > 0.0
        for a, b in shape.edges() for c, d in edges)


def silk(layout: Layout) -> GateResult:
    board = layout.board
    margin = board.silk_clearance or 0.0
    gate = GateResult("PCB-SILK", "silk texts are readable, clear of pads, vias and holes, "
                      "and on the board",
                      limits={"min_height_mm": SILK_MIN_HEIGHT_MM, "clearance_mm": margin,
                              "upside_down_tolerance_deg": SILK_UPSIDE_DOWN_TOLERANCE_DEG})
    texts = [t for t in board.texts if "Silk" in t.layer]
    unplaced = [t for t in texts if not t.placed]
    if unplaced:
        gate.add(Finding("board", tuple(sorted(t.label for t in unplaced)[:5]),
                         f"{len(unplaced)} marking(s) are placed by DipTrace (Align is not "
                         "Position); their place is not in the file and was not checked",
                         measured=float(len(unplaced))))
    for item in texts:
        if item.layer.startswith("Top") and item.mirrored:
            gate.add(Finding(item.layer, (item.label,), "text is mirrored on the top side",
                             at=item.shape.centre()))
        turn = math.degrees(item.angle) % 360.0
        if 90.0 + SILK_UPSIDE_DOWN_TOLERANCE_DEG < turn < 270.0 - SILK_UPSIDE_DOWN_TOLERANCE_DEG:
            gate.add(Finding(item.layer, (item.label,), "text reads upside down",
                             at=item.shape.centre(), measured=turn))
        if item.height is None:
            gate.add(Finding(item.layer, (item.label,), "text has no font size in the file"))
        elif item.height < SILK_MIN_HEIGHT_MM:
            gate.add(Finding(item.layer, (item.label,), "text is too small to read",
                             at=item.shape.centre(), measured=item.height,
                             limit=SILK_MIN_HEIGHT_MM))
    marks = [(t.layer, t.shape, t.label, True) for t in texts if t.placed]
    strokes = [(layer, shape, label, False) for layer, shape, label in board.strokes
               if "Silk" in layer]
    worst = _Worst()
    sides: dict[str, tuple[list[tuple[Shape, str, bool]], Grid]] = {}
    for layer, shape, label, is_text in marks + strokes:
        items, grid = sides.setdefault(layer, ([], Grid(2.0)))
        items.append((shape, label, is_text))
        grid.add(shape.box)
        if len(board.outline) > 2 and not _on_board(shape, board.outline):
            worst.add((layer, label, "outline"), Finding(
                layer, (label,), "silk is not inside the board outline", at=shape.centre()))
    for layer, (items, grid) in sides.items():
        copper = board.silk_layer(layer)
        obstacles = [(pad.shape, pad.label) for pad in board.pads
                     if copper is not None and pad.on(copper)]
        obstacles += [(Shape((at,), size / 2.0), f"{owner} hole")
                      for at, size, owner in board.holes]
        for shape, label in obstacles:
            for i in grid.near(shape.box, margin):
                gap = distance(items[i][0], shape)
                if gap <= margin:
                    worst.add((layer, items[i][1], label), Finding(
                        layer, (items[i][1], label), "silk lies on a pad, via or hole",
                        at=nearest_point(items[i][0], shape), measured=gap, limit=margin))
        for i, (shape, label, is_text) in enumerate(items):
            for j in grid.near(shape.box, 0.0):
                if j > i and is_text and items[j][2] and distance(shape, items[j][0]) <= 0.0:
                    worst.add((layer, label, items[j][1]), Finding(
                        layer, (label, items[j][1]), "two silk texts overlap",
                        at=nearest_point(shape, items[j][0]), measured=0.0))
    gate.findings.extend(worst.found.values())
    gate.numbers.update(silk_texts=len(texts), silk_strokes=len(strokes),
                        markings_without_position=len(unplaced))
    return gate.close()


# --------------------------------------------------------------------------- PCB-DIFFPAIR


def diffpair(layout: Layout) -> GateResult:
    board = layout.board
    gate = GateResult("PCB-DIFFPAIR", "the two nets of a differential pair match in length "
                      "and layers", limits={"length_mm": DIFFPAIR_LENGTH_MM})
    length: dict[str, float] = defaultdict(float)
    on: dict[str, set[int]] = defaultdict(set)
    for seg in board.segments:
        length[seg.net] += seg.length
        on[seg.net].add(seg.layer)
    names = {pad.net for pad in board.pads if pad.net} | set(length)

    def shown(net: str) -> str:
        return "+".join(board.layer_name(i) for i in sorted(on[net])) or "none"

    pairs: dict[str, list[float]] = {}
    for name in sorted(names):
        for plus, minus in DIFFPAIR_SUFFIXES:
            mate = name[: -len(plus)] + minus
            if not name.endswith(plus) or mate not in names:
                continue
            pairs[f"{name} / {mate}"] = [round(length[name], 3), round(length[mate], 3)]
            delta = abs(length[name] - length[mate])
            if delta > DIFFPAIR_LENGTH_MM:
                gate.add(Finding("board", (name, mate), f"lengths {length[name]:.2f} and "
                                 f"{length[mate]:.2f} mm differ", measured=delta,
                                 limit=DIFFPAIR_LENGTH_MM))
            if on[name] != on[mate]:
                gate.add(Finding("board", (name, mate), f"layers differ: {shown(name)} against "
                                 f"{shown(mate)}"))
    gate.numbers.update(pairs=len(pairs), lengths_mm=pairs)
    return gate.close()


# --------------------------------------------------------------------------- PCB-CLEARANCE


def clearance(layout: Layout) -> GateResult:
    board = layout.board
    gate = GateResult("PCB-CLEARANCE", "traces and vias keep the document's DRC clearances")
    values = {layer: board.clearances.get(layer, board.clearances.get(None, {}))
              for layer in layout.layers}
    if not any(values.values()) and board.class_clearance is None:
        return not_run(gate.id, gate.title, "the file has no DRC or net-class clearance")

    def need(layer: int, a: str, b: str) -> float:
        table = values.get(layer) or {}
        key = CLEARANCE_KEYS.get((min(a, b), max(a, b)), "TraceToTrace")
        found = table.get(key, table.get("TraceToTrace", board.class_clearance))
        return found if found is not None else 0.0

    worst = _Worst()
    reach = max([v for table in values.values() for v in table.values()]
                + [board.class_clearance or 0.0])
    pairs = 0
    kinds: dict[str, int] = defaultdict(int)
    edges = list(Shape(board.outline, filled=True).edges()) if len(board.outline) > 2 else []
    for layer in sorted(layout.layers):
        where = board.layer_name(layer)
        for a, b in layout.pairs(layer, reach):
            if "trace" not in (a.kind, b.kind) and "via" not in (a.kind, b.kind):
                continue  # pad to pad is the footprint's own geometry
            if a.net is not None and a.net == b.net:
                continue
            pairs += 1
            limit = need(layer, a.kind, b.kind)
            gap = distance(a.shape, b.shape)
            if gap < limit - CLEARANCE_ROUNDING_MM:
                kinds["-".join(sorted((a.kind, b.kind)))] += 1
                worst.add((where, *sorted((a.label, b.label))), Finding(
                    where, (a.label, b.label, a.net or "no net", b.net or "no net"),
                    "copper of two nets touches" if gap <= 0.0 else
                    "copper of two nets is closer than the DRC clearance",
                    at=nearest_point(a.shape, b.shape), measured=gap, limit=limit))
        limit = need(layer, "trace", "trace")
        for item in layout.layers[layer][0] if edges else []:
            if item.kind not in ("trace", "via"):
                continue
            inside = all(point_in_polygon(p, board.outline) for p in item.shape.points)
            gap = min(distance(item.shape, Shape((p, q))) for p, q in edges)
            if not inside or gap < limit - 1e-9:
                worst.add((where, item.label, "outline"), Finding(
                    where, (item.label, "board outline"),
                    "copper is off the board" if not inside else
                    "copper is closer to the board edge than the trace clearance",
                    at=item.shape.centre(), measured=gap if inside else 0.0, limit=limit))
    gate.findings.extend(worst.found.values())
    gate.limits.update(drc={str(k): v for k, v in board.clearances.items()},
                       net_class_clearance_mm=board.class_clearance,
                       outline="TraceToTrace of the layer: the file holds no edge clearance")
    gate.numbers.update(pairs_measured=pairs,
                        shorts=sum((f.measured or 0.0) <= 0.0 for f in worst.found.values()),
                        violations_by_kind=dict(sorted(kinds.items())))
    _reader_limits(gate, board)
    return gate.close()


# --------------------------------------------------------------------------- PCB-NATIVE


def native(board: Board, folder: Path | None) -> GateResult:
    gate = GateResult("PCB-NATIVE", "DipTrace's own DRC after a pour refill reports nothing")
    if folder is None:
        return not_run(gate.id, gate.title, "no native acceptance folder given (--native)")

    def fail(message: str) -> None:
        gate.add(Finding("native run", (), message))

    try:
        result = json.loads((folder / "result.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        fail(f"result.json cannot be read: {error}")
        return gate.close()
    digest = hashlib.sha256(board.path.read_bytes()).hexdigest()
    if (result.get("source_sha256") or result.get("project_sha256_before")) != digest:
        fail("the run was made on another file: its recorded SHA-256 does not match")
    if result.get("completed") is not True:
        fail("the run did not complete")
    steps = [str(step.get("step", "")) for step in result.get("native_steps", [])
             if isinstance(step, dict)]
    if not any("refill" in step or "Update All Copper Pours" in step for step in steps):
        fail("the run has no copper pour refill step")
    if result.get("drc_status") != "pass":
        fail(f"DipTrace DRC is '{result.get('drc_status')}', required 'pass'")
    gate.numbers.update(drc=str(result.get("drc_status")), steps=len(steps))
    return gate.close()


def run_board_gates(
    path: Path, native_folder: Path | None = None, rules: Path | None = None
) -> list[GateResult]:
    board = read_board(path)
    layout = Layout(board)
    return [unrouted(layout), angles(layout), width(layout, rules), vias(layout), pour(layout),
            stitch(layout), silk(layout), diffpair(layout), clearance(layout),
            native(board, native_folder)]
