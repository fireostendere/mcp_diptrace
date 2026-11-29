"""Board gates. Limits live here, at the top; docs/QUALITY_GATES.md gives their source."""

from __future__ import annotations

import fnmatch
import hashlib
import heapq
import json
import math
from collections import Counter, defaultdict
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
COPPER_RESISTIVITY_OHM_M = 2.0e-8  # at about 60 degrees C
COPPER_CONDUCTIVITY_W_MK = 385.0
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
        self._pour_links: list[tuple[str, int, int]] | None = None
        self.pour_nodes = 0
        self.pours_by_outline = 0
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

    def pour_links(self, nets: set[str] | None = None) -> list[tuple[int, int]]:
        """(copper node, pour node) for the copper a poured pour of its net joins. With the
        poured copper in the file (a board DipTrace filled and saved) a pour is as many nodes
        as it has islands, and copper is joined to the island that covers it or sends a spoke
        into it. Without it the pour is one node and joins all copper of its net inside its
        outline, which is more than a real fill reaches."""
        if self._pour_links is None:
            links: list[tuple[str, int, int]] = []
            node = self.node_count
            for item in self.board.pours:
                if not (item.poured and item.net and item.layer in self.layers):
                    continue
                coppers = [c for c in self.layers[item.layer][0] if c.net == item.net]
                if item.fill is None:
                    if len(item.outline) > 2:
                        links += [(item.net, c.node, node) for c in coppers
                                  if point_in_polygon(c.shape.centre(), item.outline)]
                        self.pours_by_outline += 1
                    node += 1
                    continue
                islands: dict[int, int] = {}
                for c in coppers:
                    for island in item.fill.islands_of(c.shape, CONTACT_TOLERANCE_MM):
                        target = islands.setdefault(island, node + len(islands))
                        links.append((item.net, c.node, target))
                node += len(islands)
            self._pour_links, self.pour_nodes = links, node - self.node_count
        return [(a, b) for net, a, b in self._pour_links if nets is None or net in nets]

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


def _pieces(layout: Layout, with_pours: bool) -> list[int]:
    """For every pad and segment (the nodes of the layout) the piece of copper it is part of."""
    links = layout.pour_links() if with_pours else []
    parent = list(range(layout.node_count + layout.pour_nodes))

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
    for copper_node, pour_node in links:
        parent[find(copper_node)] = find(pour_node)
    return [find(node) for node in range(layout.node_count)]


def _islands(layout: Layout, pieces: list[int]) -> dict[str, list[list[Pad]]]:
    """Net -> groups of component pads that copper joins, largest first."""
    groups: dict[str, dict[int, list[Pad]]] = defaultdict(lambda: defaultdict(list))
    for node, pad in enumerate(layout.board.pads):
        if pad.net and not pad.via:
            groups[pad.net][pieces[node]].append(pad)
    return {net: sorted(found.values(), key=lambda g: (-len(g), g[0].label))
            for net, found in groups.items()}


def unrouted(layout: Layout) -> GateResult:
    board = layout.board
    gate = GateResult("PCB-UNROUTED", "every net is joined by copper, no ratlines",
                      limits={"contact_tolerance_mm": CONTACT_TOLERANCE_MM})
    pieces = _pieces(layout, True)
    bare, full = _islands(layout, _pieces(layout, False)), _islands(layout, pieces)
    # DipTrace does not take a ratline out of the file when a pour joins its two pads. With the
    # poured copper in the file those are told apart; without it every ratline counts.
    open_lines = board.ratlines
    if board.ratlines and not layout.pours_by_outline and any(p.fill for p in board.pours):
        cells: dict[tuple[int, int], list[tuple[Point, int]]] = defaultdict(list)
        for node, pad in enumerate(board.pads):
            cells[round(pad.at[0] * 10), round(pad.at[1] * 10)].append((pad.at, pieces[node]))

        def pieces_at(p: Point) -> set[int]:  # of the pads whose middle is this point
            x, y = round(p[0] * 10), round(p[1] * 10)
            return {piece for i in (x - 1, x, x + 1) for j in (y - 1, y, y + 1)
                    for at, piece in cells.get((i, j), ()) if math.dist(at, p) <= 0.01}

        open_lines = sum(1 for a, b in board.ratline_ends if not pieces_at(a) & pieces_at(b))
    if open_lines:
        gate.add(Finding("board", (), "the file holds ratlines between pads that copper does "
                         "not join" if open_lines < board.ratlines else "the file holds ratlines",
                         measured=float(open_lines), limit=0.0))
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
    # A via or trace that joins none of its net's pads: DipTrace's Check Net Connectivity counts
    # it as an area of its own ("GND is broken (3 areas)" for two stitching vias in pockets the
    # pour did not reach, run 14 of the fixture's Rev I board).
    with_pads: dict[str, set[int]] = defaultdict(set)
    for node, pad in enumerate(board.pads):
        if pad.net and not pad.via:
            with_pads[pad.net].add(pieces[node])
    loose_copper: dict[tuple[str, int], Pad | Segment] = {}
    items: list[Pad | Segment] = [*board.pads, *board.segments]
    for node, item in enumerate(items):
        if item.net in with_pads and pieces[node] not in with_pads[item.net]:
            loose_copper.setdefault((item.net, pieces[node]), item)
    for (net, _), item in sorted(loose_copper.items(), key=lambda kv: (kv[0][0], kv[1].label)):
        gate.add(Finding("board", (net, item.label), "copper that joins none of the net's pads: "
                         "DipTrace's connectivity check counts it as a piece of its own",
                         at=item.at if isinstance(item, Pad) else item.a, measured=1.0, limit=0.0))
    gate.numbers.update(nets=nets, ratlines=board.ratlines, loose_copper=len(loose_copper),
                        ratlines_between_joined_pads=board.ratlines - open_lines,
                        joined_only_through_a_pour=by_pour,
                        pours_without_their_fill_in_the_file=layout.pours_by_outline)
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


@dataclass(frozen=True)
class _Feed:
    """Where a supply net's current comes in and where it goes: pads as "RefDes.pad"."""

    sources: tuple[str, ...]
    loads: dict[str, float]


def _rules(path: Path) -> tuple[dict[str, float], float, float, dict[str, _Feed]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    nets = data.get("nets") if isinstance(data, dict) else None
    if not isinstance(nets, dict) or not nets:
        raise ValueError('it needs {"nets": {"<name or pattern>": <amperes>}}')
    copper = float(data.get("copper_oz", DEFAULT_COPPER_OZ))
    rise = float(data.get("temperature_rise_c", DEFAULT_TEMPERATURE_RISE_C))
    currents: dict[str, float] = {}
    feeds: dict[str, _Feed] = {}
    checked: list[tuple[str, float]] = [("copper_oz", copper), ("temperature_rise_c", rise)]
    for name, value in nets.items():
        if isinstance(value, dict):
            sources, loads = value.get("from"), value.get("to")
            if isinstance(sources, str):
                sources = [sources]
            if not (isinstance(sources, list) and sources and isinstance(loads, dict) and loads):
                raise ValueError(f'{name} needs {{"amps": <amperes>, "from": ["<RefDes.pad>"], '
                                 '"to": {"<RefDes.pad>": <amperes>}}')
            feeds[str(name)] = _Feed(tuple(str(s) for s in sources),
                                     {str(pad): float(amps) for pad, amps in loads.items()})
            checked += [(f"{name} to {pad}", amps) for pad, amps in feeds[str(name)].loads.items()]
            value = value.get("amps", sum(feeds[str(name)].loads.values()))
        currents[str(name)] = float(value)
        checked.append((str(name), currents[str(name)]))
    for label, number in checked:
        if not (math.isfinite(number) and number > 0.0):
            raise ValueError(f"{label} must be a finite number above zero")
    return currents, copper, rise, feeds


def neck_rise_c(amperes: float, width_mm: float, length_mm: float, copper_oz: float,
                cooled_ends: int) -> float:
    """How much hotter a narrow run gets than the wider copper it ends on.

    A copper bar heated by its own current and cooled only along itself, into the wider
    copper at one end (dT = rho I^2 L^2 / (2 k A^2)) or at both (.. / (8 k A^2)). The board
    under it and the air take heat away too, so the real figure is lower."""
    area = width_mm * 1e-3 * copper_oz * MIL_PER_OZ * MM_PER_MIL * 1e-3
    heat = COPPER_RESISTIVITY_OHM_M * amperes ** 2 * (length_mm * 1e-3) ** 2
    return heat / ((8.0 if cooled_ends >= 2 else 2.0) * COPPER_CONDUCTIVITY_W_MK * area ** 2)


def _net_copper(layout: Layout, nets: set[str]) -> dict[int, set[int]]:
    """Which copper of the given nets touches which: node -> nodes. A poured pour is a node
    of its own, or one per island of its fill (Layout.pour_links)."""
    touch: dict[int, set[int]] = defaultdict(set)
    for layer in layout.layers:
        for a, b in layout.pairs(layer, CONTACT_TOLERANCE_MM):
            if a.net in nets and a.net == b.net and b.node not in touch[a.node] \
                    and distance(a.shape, b.shape) <= CONTACT_TOLERANCE_MM:
                touch[a.node].add(b.node)
                touch[b.node].add(a.node)
    for copper_node, pour_node in layout.pour_links(nets):
        touch[copper_node].add(pour_node)
        touch[pour_node].add(copper_node)
    return touch


def _carried(layout: Layout, touch: dict[int, set[int]], net: str, feed: _Feed, limit: float,
             gate: GateResult) -> tuple[dict[int, float], dict[str, float]]:
    """Segment node -> amperes, when every load draws its current along the widest copper
    path from a source (the shortest of them when several are as wide). Also the narrowest
    width on each load's path."""
    board = layout.board
    first = len(board.pads)
    named = {f"{pad.owner}.{pad.number}": node for node, pad in enumerate(board.pads)
             if pad.net == net and not pad.via}
    for name in (*feed.sources, *feed.loads):
        if name not in named:
            gate.add(Finding("rules", (net, name), "rule names no pad of this net"))
    wide: dict[int, tuple[float, float]] = {}
    back: dict[int, int | None] = {}
    heap: list[tuple[float, float, int, int | None]] = [
        (-math.inf, 0.0, named[name], None) for name in feed.sources if name in named]
    heapq.heapify(heap)
    while heap:
        negative, length, node, origin = heapq.heappop(heap)
        if node in wide:
            continue
        wide[node], back[node] = (-negative, length), origin
        for other in touch.get(node, ()):
            if other in wide:
                continue
            seg = board.segments[other - first] if first <= other < layout.node_count else None
            heapq.heappush(heap, (max(negative, -seg.width) if seg else negative,
                                  length + (seg.length if seg else 0.0), other, node))
    carried: dict[int, float] = defaultdict(float)
    narrowest: dict[str, float] = {}
    for name, amperes in feed.loads.items():
        at: int | None = named.get(name)
        if at is None:
            continue
        if at not in wide:
            gate.add(Finding("board", (net, name), "no copper joins this load to the net's source"))
            continue
        if math.isfinite(wide[at][0]):
            narrowest[name] = round(wide[at][0], 3)
        while at is not None:
            if first <= at < layout.node_count:
                carried[at] = min(limit, carried[at] + amperes)
            at = back[at]
    return carried, narrowest


def width(layout: Layout, rules: Path | None) -> GateResult:
    board = layout.board
    gate = GateResult("PCB-WIDTH", "power traces are wide enough for their current",
                      limits={"default_supply_width_mm": DEFAULT_SUPPLY_WIDTH_MM})
    currents: dict[str, float] = {}
    feeds: dict[str, _Feed] = {}
    copper, rise = DEFAULT_COPPER_OZ, DEFAULT_TEMPERATURE_RISE_C
    if rules is not None:
        try:
            currents, copper, rise, feeds = _rules(rules)
        except (OSError, ValueError, TypeError) as error:
            gate.add(Finding("rules", (str(rules),), f"rules file cannot be used: {error}"))
            return gate.close()
        gate.limits.update(copper_oz=copper, temperature_rise_c=rise, source="IPC-2221")
    first = len(board.pads)
    by_net: dict[str, list[int]] = defaultdict(list)
    for offset, seg in enumerate(board.segments):
        if seg.length >= ANGLE_MIN_SEGMENT_MM:
            by_net[seg.net].append(first + offset)
    names = sorted({pad.net for pad in board.pads if pad.net} | set(by_net))
    outer = {board.layers[0], board.layers[-1]} if board.layers else set()
    for pattern in currents:
        if not any(fnmatch.fnmatchcase(name, pattern) for name in names):
            gate.add(Finding("rules", (pattern,), "rule matches no net of the board"))
    ruled = {name: next((p for p in (name, *currents) if p in currents
                         and fnmatch.fnmatchcase(name, p)), None) for name in names}
    touch = _net_copper(layout, {name for name, match in ruled.items() if match})
    narrowest: dict[str, float] = {}
    required: dict[str, float] = {}
    on_path: dict[str, dict[str, float]] = {}
    for name in names:
        match = ruled[name]
        if match is None and (is_ground(name) or not SUPPLY_NAME.match(name)):
            continue
        nodes = by_net.get(name, [])
        if not nodes:
            continue
        narrowest[name] = min(board.segments[n - first].width for n in nodes)
        if match is None:  # a supply net by its name, current unknown
            short = [board.segments[n - first] for n in nodes
                     if board.segments[n - first].width < DEFAULT_SUPPLY_WIDTH_MM - 1e-9]
            required[name] = DEFAULT_SUPPLY_WIDTH_MM
            if short:
                seg = min(short, key=lambda s: (s.width, s.trace))
                gate.add(Finding(board.layer_name(seg.layer), (name, seg.label),
                                 f"{len(short)} segment(s), "
                                 f"{sum(s.length for s in short):.1f} mm, are narrower than "
                                 f"{DEFAULT_SUPPLY_WIDTH_MM:.2f} mm (house default for a supply "
                                 "net)", at=_mid(seg), measured=seg.width,
                                 limit=DEFAULT_SUPPLY_WIDTH_MM))
            continue
        if match in feeds:
            carried, on_path[name] = _carried(layout, touch, name, feeds[match],
                                              currents[match], gate)
        else:  # no path given: every segment may carry the net's whole current
            carried = dict.fromkeys(nodes, currents[match])
        need = {n: ipc2221_width_mm(carried[n], copper, rise,
                                    board.segments[n - first].layer in outer)
                for n in nodes if carried.get(n, 0.0) > 0.0}
        required[name] = max(need.values(), default=0.0)
        narrow = {n for n, value in need.items() if board.segments[n - first].width < value - 1e-9}
        while narrow:  # one run: narrow segments that touch each other
            run, edge = set(), [next(iter(narrow))]
            while edge:
                node = edge.pop()
                if node in run:
                    continue
                run.add(node)
                edge += [other for other in touch.get(node, ()) if other in narrow]
            narrow -= run
            segs = sorted((board.segments[n - first] for n in run),
                          key=lambda s: (s.width, s.trace))
            amperes, wanted = max(carried[n] for n in run), max(need[n] for n in run)
            cooled = {other for n in run for other in touch.get(n, ()) if other not in run and (
                other >= layout.node_count or first <= other
                and board.segments[other - first].width >= wanted - 1e-9)}
            length = sum(s.length for s in segs)
            hotter = neck_rise_c(amperes, segs[0].width, length, copper, len(cooled)) if cooled \
                else math.inf
            if hotter <= rise:
                continue
            said = f"{hotter:.0f} K hotter than the wider copper at {min(len(cooled), 2)} end(s)" \
                if cooled else "no wider copper at either end"
            gate.add(Finding(board.layer_name(segs[0].layer), (name, segs[0].label),
                             f"{len(segs)} segment(s), {length:.1f} mm, are narrower than "
                             f"{wanted:.2f} mm (IPC-2221 for {amperes:g} A): {said}",
                             at=_mid(segs[0]), measured=segs[0].width, limit=round(wanted, 3)))
    gate.numbers.update(power_nets=len(narrowest), rules_file=rules is not None,
                        narrowest_mm=narrowest,
                        required_mm={k: round(v, 3) for k, v in required.items()},
                        narrowest_on_the_path_mm=on_path)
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
    # the two ends of every trace: a corner inside a trace is no place where it could change layer
    met: dict[tuple[str, int], Counter[Point]] = defaultdict(Counter)
    for seg in board.segments:
        met[seg.net, seg.trace].update((seg.a, seg.b))
    grids: dict[str, Grid] = {}
    ends: dict[str, list[tuple[Point, Segment]]] = defaultdict(list)
    for seg in board.segments:
        for end in (seg.a, seg.b):
            if met[seg.net, seg.trace][end] > 1:
                continue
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


NATIVE_EVIDENCE = ("result.json", "evidence.json", "*.native-evidence.json")


def native(board: Board, folder: Path | None) -> GateResult:
    """Reads what `python -m diptrace_mcp.pcb_native_acceptance run` writes as its evidence."""
    gate = GateResult("PCB-NATIVE", "DipTrace's own DRC after a pour refill reports nothing")
    if folder is None:
        return not_run(gate.id, gate.title, "no native acceptance folder given (--native)")

    def fail(message: str) -> None:
        gate.add(Finding("native run", (), message))

    found = [path for pattern in NATIVE_EVIDENCE for path in sorted(folder.glob(pattern))]
    try:
        result = json.loads(found[0].read_text(encoding="utf-8")) if found else None
    except (OSError, ValueError) as error:
        fail(f"{found[0].name} cannot be read: {error}")
        return gate.close()
    if not isinstance(result, dict):
        fail("the evidence of a native run cannot be read: the folder holds none of "
             + ", ".join(NATIVE_EVIDENCE))
        return gate.close()
    # the board judged is the file the run opened or the file DipTrace saved after its DRC
    digest = hashlib.sha256(board.path.read_bytes()).hexdigest()
    if digest not in (result.get("source_sha256"), result.get("project_sha256_before"),
                      result.get("output_xml_sha256")):
        fail("the run was made on another file: its recorded SHA-256 does not match")
    if result.get("completed") is not True:
        fail("the run did not complete")
    steps = [str(step.get("name") or step.get("step") or "")
             for step in result.get("native_steps", []) if isinstance(step, dict)]
    if not any("refill" in step or "Update All Copper Pours" in step for step in steps):
        fail("the run has no copper pour refill step")
    # The run names its DRC "pass" when it can read DipTrace's message. That message is drawn,
    # not text, and is recognised at one screen scaling only; otherwise the run says
    # "review_required". The board DipTrace saved after the DRC carries the result itself.
    status = str(result.get("drc_status"))
    saved = digest == result.get("output_xml_sha256") and board.stats["drc_done"]
    listed = board.stats["design_errors"]
    if saved and listed:
        fail(f"DipTrace's DRC left {listed} error(s) in the board it saved")
    elif status != "pass" and not (status == "review_required" and saved):
        fail(f"DipTrace DRC is '{status}', required 'pass'")
    gate.numbers.update(drc=status, steps=len(steps), evidence=found[0].name,
                        errors_in_the_saved_board=listed if saved else None)
    return gate.close()


def run_board_gates(
    path: Path, native_folder: Path | None = None, rules: Path | None = None
) -> list[GateResult]:
    board = read_board(path)
    layout = Layout(board)
    return [unrouted(layout), angles(layout), width(layout, rules), vias(layout), pour(layout),
            stitch(layout), silk(layout), diffpair(layout), clearance(layout),
            native(board, native_folder)]
