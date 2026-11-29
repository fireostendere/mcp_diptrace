"""One reading of a board file that every board gate shares.

Conventions: a pad is rotated by its own ``Angle``, moved to its place in the pattern,
mirrored in X for a bottom-side component, rotated counter-clockwise by the component's
``Angle`` (radians) and moved to the component. The rotation sense was checked against
DipTrace 5.3's own PDF export of the reference board; the bottom-side mirror is the
convention of this repository's adapters and has no native sample here. A trace point
carries the layer and width of the segment that ends in it and the via that sits on it.
A marking offset is in board axes, it does not turn with the component.
"""

from __future__ import annotations

import math
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..xml_document import DipTraceDocument
from .geom import Point, Shape, box_of, distance, rectangle, transform
from .text import HEIGHT_MM_PER_PT, block_size, text_corners

MAX_XML_BYTES = 128 * 1024 * 1024
ELLIPSE_SIDES = 24  # a non-round ellipse pad becomes a polygon of this many sides
MIRROR_ATTRIBUTES = ("Mirror", "Mirrored", "TextMirror", "Flip", "HorzFlip")


def _f(element: ET.Element, name: str, default: float = 0.0) -> float:
    raw = element.get(name)
    if raw is None or raw == "":
        return default
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError(f"<{element.tag} {name}> is not a finite number")
    return value


def _points(element: ET.Element) -> list[Point]:
    return [(_f(p, "X"), _f(p, "Y")) for p in element.findall("Points/Point")]


def _fill(element: ET.Element | None, line_width: float) -> Fill | None:
    """<Fill>: <L> holds "x1 y1 x2 y2 island" per hatch line, <S> "x1 y1 x2 y2 width island"
    per spoke (DipTrace 5.3; seen on boards it poured and saved itself)."""
    if element is None:
        return None
    lines = [float(v) for v in (element.findtext("L") or "").split()]
    spokes = [float(v) for v in (element.findtext("S") or "").split()]
    if len(lines) < 5 or len(lines) % 5 or len(spokes) % 6:
        return None
    ys = sorted({lines[i + 1] for i in range(0, len(lines), 5)}, reverse=True)
    pitch = min((a - b for a, b in zip(ys, ys[1:], strict=False)), default=0.0)
    rows: dict[int, list[tuple[float, float, int]]] = {}
    for i in range(0, len(lines), 5):
        x0, y, x1, _, island = lines[i:i + 5]
        row = round((ys[0] - y) / pitch) if pitch > 0.0 else 0
        rows.setdefault(row, []).append((min(x0, x1), max(x0, x1), int(island)))
    return Fill(ys[0], pitch, max(line_width, pitch) / 2.0, rows,
                [(Shape(((spokes[i], spokes[i + 1]), (spokes[i + 2], spokes[i + 3])),
                        spokes[i + 4] / 2.0), int(spokes[i + 5]))
                 for i in range(0, len(spokes), 6)])


@dataclass
class Pad:
    owner: str  # RefDes; "via" for a via
    number: str
    net: str | None
    layers: frozenset[int] | None  # None: every copper layer
    shape: Shape
    at: Point
    hole: float = 0.0
    via: bool = False

    @property
    def through(self) -> bool:
        return self.layers is None

    @property
    def label(self) -> str:
        if self.via:
            return f"via {self.net or 'no net'} ({self.at[0]:.2f}, {self.at[1]:.2f})"
        return f"{self.owner} pad {self.number}"

    def on(self, layer: int) -> bool:
        return self.layers is None or layer in self.layers


@dataclass
class Segment:
    net: str
    layer: int
    width: float
    a: Point
    b: Point
    trace: int
    arc: bool = False

    @property
    def shape(self) -> Shape:
        return Shape((self.a, self.b) if self.a != self.b else (self.a,), self.width / 2.0)

    @property
    def length(self) -> float:
        return math.dist(self.a, self.b)

    @property
    def label(self) -> str:
        return f"trace {self.net} #{self.trace}"


@dataclass
class Turn:
    """A trace point where the layer changes."""

    net: str
    at: Point
    trace: int
    has_via: bool


@dataclass
class Fill:
    """The copper DipTrace poured for one pour, as it saves it: hatch lines side by side, each
    with the number of the island it belongs to, and the spokes into thermally relieved pads."""

    top: float  # y of the first row of lines
    pitch: float
    half_line: float
    rows: dict[int, list[tuple[float, float, int]]]  # row -> (x from, x to, island)
    spokes: list[tuple[Shape, int]]

    def island_at(self, p: Point) -> int | None:
        """The island whose copper covers the point."""
        if self.pitch <= 0.0:
            return None
        row = round((self.top - p[1]) / self.pitch)
        for near in (row, row - 1, row + 1):
            y = self.top - near * self.pitch
            if abs(p[1] - y) > self.half_line + 1e-6:
                continue
            for x0, x1, island in self.rows.get(near, ()):
                if x0 - self.half_line <= p[0] <= x1 + self.half_line:
                    return island
        return None

    def islands_of(self, shape: Shape, reach: float) -> set[int]:
        """Islands that cover a point of the shape or send a spoke into it."""
        found = {island for spoke, island in self.spokes
                 if spoke.box[0] - reach <= shape.box[2] and shape.box[0] <= spoke.box[2] + reach
                 and spoke.box[1] - reach <= shape.box[3] and shape.box[1] <= spoke.box[3] + reach
                 and distance(spoke, shape) <= reach}
        points = [shape.centre(), *shape.points]
        points += [((a[0] + b[0]) / 2.0, (a[1] + b[1]) / 2.0) for a, b in shape.edges()]
        return found | {i for i in map(self.island_at, points) if i is not None}


@dataclass
class Pour:
    net: str | None
    layer: int
    poured: bool
    spoke: str
    outline: tuple[Point, ...]
    fill: Fill | None = None  # None: the file does not hold the poured copper


@dataclass
class BoardText:
    layer: str  # "Top Silk", "Bottom Assy", ...
    owner: str
    text: str
    shape: Shape  # the text box; one point when the place is unknown
    height: float | None  # visible height in mm
    angle: float
    mirrored: bool
    placed: bool  # False: DipTrace decides the place, the file does not hold it

    @property
    def label(self) -> str:
        return f'{self.owner} "{self.text}"' if self.owner != self.text else f'"{self.text}"'


@dataclass
class Board:
    path: Path
    outline: tuple[Point, ...]
    layers: list[int]  # copper layer ids, top first
    layer_names: dict[int, str]
    pads: list[Pad]
    segments: list[Segment]
    turns: list[Turn]
    pours: list[Pour]
    texts: list[BoardText]
    strokes: list[tuple[str, Shape, str]]  # board-level silk and assembly graphics
    holes: list[tuple[Point, float, str]]  # centre, diameter, owner
    ratlines: int
    ratline_ends: list[tuple[Point, Point]]  # the two pad places of every ratline
    clearances: dict[int | None, dict[str, float]]  # layer (None: all) -> DRC values
    silk_clearance: float | None
    class_clearance: float | None
    stats: dict[str, Any]

    def layer_name(self, layer: int) -> str:
        return self.layer_names.get(layer) or f"layer {layer}"

    def silk_layer(self, layer_name: str) -> int | None:
        if not self.layers:
            return None
        return self.layers[-1] if layer_name.startswith("Bottom") else self.layers[0]


def _pad_shape(
    style: ET.Element | None, unknown: Counter[str]
) -> list[Point] | tuple[Point, Point, float]:
    """Local outline of a pad: a polygon, or (p, q, radius) for a round or obround one."""
    stack = style.find("MainStack") if style is not None else None
    if stack is None:
        unknown["no pad style"] += 1
        return [(-0.05, -0.05), (0.05, -0.05), (0.05, 0.05), (-0.05, 0.05)]
    w, h = _f(stack, "Width"), _f(stack, "Height")
    ox, oy = _f(stack, "XOff"), _f(stack, "YOff")
    kind = stack.get("Shape") or "?"
    if kind == "Polygon" and stack.find("Points") is not None:
        return [(x + ox, y + oy) for x, y in _points(stack)]
    if kind == "Obround" or (kind in ("Ellipse", "Round", "Circle") and abs(w - h) < 1e-9):
        r, half = min(w, h) / 2.0, abs(w - h) / 2.0
        along = (half, 0.0) if w >= h else (0.0, half)
        return ((ox - along[0], oy - along[1]), (ox + along[0], oy + along[1]), r)
    if kind in ("Ellipse", "Round", "Circle"):
        return [(ox + w / 2 * math.cos(2 * math.pi * i / ELLIPSE_SIDES),
                 oy + h / 2 * math.sin(2 * math.pi * i / ELLIPSE_SIDES))
                for i in range(ELLIPSE_SIDES)]
    if kind != "Rectangle":
        unknown[kind] += 1
    # Corner: the radius of a rounded rectangle in percent of its shorter side (a 2.24 x 2.22
    # land with Corner="11.2613" has the 0.25 mm corners of its IPC footprint)
    r = min(_f(stack, "Corner") / 100.0, 0.5) * min(w, h) if kind == "Rectangle" else 0.0
    if r <= 1e-9:
        return [(ox - w / 2, oy - h / 2), (ox + w / 2, oy - h / 2), (ox + w / 2, oy + h / 2),
                (ox - w / 2, oy + h / 2)]
    ring: list[Point] = []
    for i, (sx, sy) in enumerate(((-1, -1), (1, -1), (1, 1), (-1, 1))):
        cx, cy = ox + sx * (w / 2 - r), oy + sy * (h / 2 - r)
        start = math.pi + i * math.pi / 2  # each corner is a quarter turn, in five points
        turns = [start + k * math.pi / 8 for k in range(5)]
        ring += [(cx + r * math.cos(a), cy + r * math.sin(a)) for a in turns]
    return ring


def _flip_layer(layer: str) -> str:
    if layer.startswith("Top"):
        return "Bottom" + layer[3:]
    return "Top" + layer[6:] if layer.startswith("Bottom") else layer


def _mirrored(element: ET.Element) -> bool:
    return any(element.get(name) == "Y" for name in MIRROR_ATTRIBUTES)


def _text(element: ET.Element, layer: str, owner: str, place: Any, default_pt: float | None,
          extra_angle: float = 0.0) -> BoardText | None:
    lines = [t.text or "" for t in element.findall("TextLines/TextLine")]
    pts = _points(element)
    if not pts or not any(lines):
        return None
    points = _f(element, "FontSizeFloat") or _f(element, "FontSize") or default_pt
    size = block_size(lines, points or 0.0, _f(element, "LineSpacing", 1.0))
    if element.get("TextWidth"):
        size = (_f(element, "TextWidth"), size[1])  # DipTrace's own width of the block
    angle = _f(element, "Angle")
    corners = text_corners(pts[0], size, element.get("HorzAlign") or "Left",
                           element.get("VertAlign") or "Center", angle)
    return BoardText(layer, owner, " / ".join(lines), Shape(tuple(place(p) for p in corners),
                     filled=True), HEIGHT_MM_PER_PT * points if points else None,
                     angle + extra_angle, _mirrored(element), True)


def read_board(path: Path) -> Board:
    root = DipTraceDocument.load(path, MAX_XML_BYTES).root
    board = root.find("Board")
    if board is None:
        raise ValueError(f"{path} has no <Board>: not a DipTrace board export")
    lays = board.findall("CopperLayers/Lay")
    layers = [int(lay.get("Id") or i) for i, lay in enumerate(lays)]
    layer_names = {int(lay.get("Id") or i): lay.findtext("Name") or ""
                   for i, lay in enumerate(lays)}
    if len(layers) >= 1 and not layer_names[layers[0]]:
        layer_names[layers[0]] = "Top"
    if len(layers) >= 2 and not layer_names[layers[-1]]:
        layer_names[layers[-1]] = "Bottom"
    nets = {n.get("Id") or "": n.findtext("Name") or "" for n in board.findall("Nets/Net")}
    via_styles = {v.get("Id") or "": (_f(v, "Size"), _f(v, "HoleSize"))
                  for v in board.findall("ViaStyles/ViaStyle")}
    pad_styles = {s.get("Name") or "": s
                  for s in root.findall("Library/Library/PadStyles/PadStyle")}
    patterns = {p.get("PatternStyle") or "": p
                for p in root.findall("Library/Library/Patterns/Pattern")}
    markings = board.find("Settings/Markings")
    default_pt = float(markings.findtext("FontSizeFloat") or 0) if markings is not None else 0.0
    unknown: Counter[str] = Counter()
    stats: dict[str, Any] = {}
    pads: list[Pad] = []
    holes: list[tuple[Point, float, str]] = []
    texts: list[BoardText] = []
    strokes: list[tuple[str, Shape, str]] = []
    bottom = components = 0

    def via(net: str | None, at: Point, style: str | None) -> Pad:
        size, hole = via_styles.get(style or "", (0.0, 0.0))
        return Pad("via", "", net, None, Shape((at,), size / 2.0), at, hole, via=True)

    for comp in board.findall("Components/Component"):
        at = (_f(comp, "X"), _f(comp, "Y"))
        pad_nets = {p.get("Id") or "": nets.get(p.get("NetId") or "") or None
                    for p in comp.findall("Pads/Pad")}
        if comp.get("Type") == "Via":
            pads.append(via(next(iter(pad_nets.values()), None), at, comp.get("ViaStyle")))
            continue
        components += 1
        refdes = comp.findtext("RefDes") or f"component {comp.get('Id')}"
        pattern = patterns.get(comp.get("PatternStyle") or "")
        under = comp.get("Side") == "Bottom"
        bottom += under
        angle = _f(comp, "Angle")

        def place(p: Point, at: Point = at, angle: float = angle, under: bool = under) -> Point:
            return transform(p, at=at, angle=angle, flip_x=under)

        if pattern is None:
            unknown["component without pattern"] += 1
        for pad in pattern.findall("Pads/Pad") if pattern is not None else []:
            style = pad_styles.get(pad.get("Style") or "")
            spot, turn = (_f(pad, "X"), _f(pad, "Y")), _f(pad, "Angle")
            local = _pad_shape(style, unknown)
            if isinstance(local, tuple):
                shape = Shape(tuple(dict.fromkeys(
                    place(transform(p, at=spot, angle=turn)) for p in local[:2])), local[2])
            else:
                shape = Shape(tuple(place(transform(p, at=spot, angle=turn)) for p in local),
                              filled=True)
            through = style is not None and style.get("Type") == "Through"
            on_bottom = under != (pad.get("Side") == "Bottom")
            side = layers[-1] if on_bottom and layers else layers[0] if layers else 0
            centre = place(spot)
            hole = _f(style, "Hole") if style is not None and through else 0.0
            pads.append(Pad(refdes, pad.findtext("Number") or pad.get("Id") or "",
                            pad_nets.get(pad.get("Id") or ""),
                            None if through else frozenset({side}), shape, centre, hole))
            if hole:
                holes.append((centre, hole, refdes))
        for hole_el in pattern.findall("Holes/Hole") if pattern is not None else []:
            holes.append((place((_f(hole_el, "X"), _f(hole_el, "Y"))),
                          _f(hole_el, "HoleDiam") or _f(hole_el, "Diam"), refdes))
        for shape_el in pattern.findall("Shapes/Shape") if pattern is not None else []:
            layer = shape_el.get("Layer") or ""
            if shape_el.get("Type") == "Text" and ("Silk" in layer or "Assy" in layer):
                found = _text(shape_el, _flip_layer(layer) if under else layer, refdes, place,
                              default_pt, angle)
                if found is not None:
                    texts.append(found)
        points = (_f(comp, "MarkingFontSizeFloat") if comp.get("CustomMarkingFont") == "Y"
                  else 0.0) or default_pt
        shown = {"RefDes": refdes, "Value": comp.findtext("Value") or "",
                 "Name": comp.findtext("Name") or "",
                 "Pattern": pattern.findtext("Name") or "" if pattern is not None else ""}
        for tag, value in shown.items():
            for kind in ("Silk", "Assy"):
                mark = comp.find(f"{tag}Marking/{kind}")
                glob = markings.find(tag + "Global") if markings is not None else None
                show = mark.get("Show") if mark is not None else None
                if show in (None, "Common"):
                    show = glob.get(kind + "Show") if glob is not None else None
                if mark is None or show != "Show" or not value:
                    continue
                layer = f"{'Bottom' if under else 'Top'} {kind}"
                placed = mark.get("Align") == "Position"
                size = block_size([value], points or 0.0)
                corners = text_corners((at[0] + _f(mark, "X"), at[1] + _f(mark, "Y")), size,
                                       mark.get("Horz") or "Center", mark.get("Vert") or "Center",
                                       _f(mark, "Angle")) if placed else [at]
                texts.append(BoardText(layer, refdes, value, Shape(tuple(corners), filled=placed),
                                       HEIGHT_MM_PER_PT * points if points else None,
                                       _f(mark, "Angle"), _mirrored(mark), placed))

    segments: list[Segment] = []
    turns: list[Turn] = []
    arcs = trace_vias = 0
    trace_id = 0
    for net in board.findall("Nets/Net"):
        name = net.findtext("Name") or ""
        for trace in net.findall("Traces/Trace"):
            pts = trace.findall("Points/Point")
            last_layer: int | None = None
            for i, point in enumerate(pts):
                here = (_f(point, "X"), _f(point, "Y"))
                on_via = point.get("ViaStyle") not in (None, "-1")
                if on_via:
                    trace_vias += 1
                    pads.append(via(name, here, point.get("ViaStyle")))
                if i == 0:
                    continue
                copper = int(point.get("Lay") or pts[i - 1].get("Lay") or 0)
                previous = pts[i - 1]
                start = (_f(previous, "X"), _f(previous, "Y"))
                if last_layer is not None and copper != last_layer:
                    turns.append(Turn(name, start, trace_id,
                                      previous.get("ViaStyle") not in (None, "-1")))
                last_layer = copper
                arc = point.get("Arc") == "Y"
                arcs += arc
                segments.append(Segment(name, copper, _f(point, "Width") or _f(trace, "Width"),
                                        start, here, trace_id, arc))
            trace_id += 1

    fills = {f.get("Id"): f for f in board.findall("CopperPourFills/Fill")}
    pours = [Pour(nets.get(p.get("NetId") or "") or None, int(p.get("Lay") or 0),
                  p.get("Poured") == "Y", p.get("Spoke") or "", tuple(_points(p)),
                  _fill(fills.get(p.get("Id")), _f(p, "LineWidth", 0.1)))
             for p in board.findall("CopperPours/CopperPour")]
    for shape_el in board.findall("Shapes/Shape"):
        layer, kind = shape_el.get("Layer") or "", shape_el.get("Type") or "?"
        if "Silk" not in layer and "Assy" not in layer:
            continue
        label = f"{layer} {kind.lower()} #{shape_el.get('Id')}"
        if kind == "Text":
            found = _text(shape_el, layer, "board text", lambda p: p, default_pt)
            if found is not None:
                texts.append(found)
            continue
        drawn = _points(shape_el)
        if not drawn:
            continue
        if kind not in ("Line", "Polyline", "Polygon"):
            drawn = list(rectangle(box_of(drawn)).points)
        strokes.append((layer, Shape(tuple(drawn), _f(shape_el, "LineWidth") / 2.0,
                                     filled=kind not in ("Line", "Polyline")), label))

    outline_el = board.find("BoardOutline")
    outline = tuple(_points(outline_el)) if outline_el is not None else ()
    curved = sum(p.get("Arc") == "Y" for p in board.findall("BoardOutline/Points/Point"))
    drc = board.find("DRC")
    clearances: dict[int | None, dict[str, float]] = {}
    for item in drc.findall("LayClearances/LayClearance") if drc is not None else []:
        values = {k: float(v) for k, v in item.attrib.items() if k != "Lay" and _number(v)}
        values.update({c.tag: float(c.text or "") for c in item.findall("ClearanceDetails/*")
                       if _number(c.text)})
        key = None if drc is not None and drc.get("AllLayers") == "Y" else int(item.get("Lay") or 0)
        clearances[key] = values
    class_values = [_f(c, "Clearance") for c in board.findall("NetClasses/NetClass//*[@Clearance]")]
    class_values += [_f(c, "Clearance") for c in board.findall("NetClasses/NetClass[@Clearance]")]
    ratlines = board.find("Ratlines")
    # DipTrace saves the result of its last DRC with the board: the flag, and one record per error
    errors = board.find("DesignErrors")
    stats["drc_done"] = board.findtext("DRC/DRCDone") == "Y"
    stats["design_errors"] = len(errors) if errors is not None else 0
    stats.update(
        components=components, pads=sum(not p.via for p in pads),
        vias=sum(p.via for p in pads), vias_on_traces=trace_vias, segments=len(segments),
        bottom_components=bottom, arc_segments_as_chords=arcs, outline_arcs_as_chords=curved,
        pad_shapes_as_rectangle=dict(sorted(unknown.items())),
    )
    return Board(
        path=path, outline=outline, layers=layers, layer_names=layer_names, pads=pads,
        segments=segments, turns=turns, pours=pours, texts=texts, strokes=strokes, holes=holes,
        ratlines=len(ratlines) if ratlines is not None else 0,
        ratline_ends=[((_f(line, "X1"), _f(line, "Y1")), (_f(line, "X2"), _f(line, "Y2")))
                      for line in (ratlines if ratlines is not None else ())],
        clearances=clearances,
        silk_clearance=_f(drc, "SilkClearance") if drc is not None and drc.get("SilkClearance")
        else None,
        class_clearance=max(class_values) if class_values else None, stats=stats,
    )


def _number(raw: str | None) -> bool:
    try:
        return raw is not None and math.isfinite(float(raw))
    except ValueError:
        return False
