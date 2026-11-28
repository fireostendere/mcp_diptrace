"""One reading of a schematic file that every schematic gate shares.

Conventions, checked on DipTrace 5.3 files: Y points up, the sheet origin is the middle
of the page, a part is flipped in its own frame, then rotated counter-clockwise by
``Angle`` radians, a pin runs from its base ``(X, Y)`` by ``Length`` in the direction
``(-cos, sin)`` of ``Orientation`` degrees, and a marking offset is in sheet axes.
``Sheet="n"`` on a part, wire or shape is the position of the sheet in the list, as in
the rest of this package; DipTrace's own files number their sheets that way.
"""

from __future__ import annotations

import math
import xml.etree.ElementTree as ET
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..xml_document import DipTraceDocument
from .geom import Box, Point, Shape, box_of, box_union, rectangle, transform
from .text import block_size, text_corners, text_size

MAX_XML_BYTES = 128 * 1024 * 1024

# Used when the file has no Schematic/Settings/Markings font size.
DEFAULT_FONT_PT = 8.0
# Not measured: a shown pin name starts this far inside the body from the pin's base.
PIN_NAME_GAP_MM = 1.0
# Not measured: where DipTrace puts a marking whose Align is not "Position".
AUTO_MARKING_GAP_MM = 1.0

# Drawn as their real outline; every other symbol shape becomes its bounding box.
OUTLINE_TYPES = frozenset({"Line", "Polyline", "Rectangle", "Polygon"})
FILLED_TYPES = frozenset({"Rectangle", "Polygon"})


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


@dataclass
class Text:
    sheet: str
    role: str  # refdes | value | name | pin_name | symbol_text | note
    text: str
    box: Box
    owner: Part | None = None
    estimated: bool = False  # position not stored in the file

    @property
    def label(self) -> str:
        shown = self.text if len(self.text) <= 28 else self.text[:25] + "..."
        who = self.owner.refdes + " " if self.owner is not None else ""
        return f'{who}{self.role} "{shown}"'

    @property
    def internal(self) -> bool:
        """Part of the library symbol: placed with it, not by the schematic's author."""
        return self.role in ("pin_name", "symbol_text")


@dataclass
class Pin:
    part: Part
    index: int
    number: str
    name: str
    net: str | None
    base: Point
    tip: Point
    not_connected: bool = False
    power: bool = False
    kind: str = ""  # ElectricType of the library pin: Passive, Input, Output, Power, ...
    pad: str = ""  # Id of the footprint pad this pin lands on

    @property
    def shape(self) -> Shape:
        return Shape((self.base, self.tip) if self.base != self.tip else (self.tip,))

    @property
    def label(self) -> str:
        return f"{self.part.refdes} pin {self.number or self.index + 1}"


@dataclass
class Part:
    id: str
    refdes: str
    sheet: str
    port: bool
    style: str
    section: str
    value: str
    name: str
    at: Point
    pins: list[Pin] = field(default_factory=list)
    outline: list[Shape] = field(default_factory=list)
    texts: list[Text] = field(default_factory=list)
    library_pin_count: int = 0  # pins of the whole library component, all sections
    pattern: str = ""  # footprint style of the library symbol; "" when it has none

    @property
    def net(self) -> str | None:
        """The net a port stands for; a normal part's body belongs to no net."""
        return self.pins[0].net if self.port and self.pins else None

    @property
    def box(self) -> Box | None:
        boxes = [s.box for s in self.outline] + [p.shape.box for p in self.pins]
        return box_union(boxes) if boxes else None


@dataclass(frozen=True)
class WireEnd:
    kind: str  # Pin | Wire | Free | whatever the file says
    obj: int | None
    sub: int | None
    bus: str | None


@dataclass
class Wire:
    net: str
    net_id: str
    index: int  # position in the net's wire list, which is what a wire end refers to
    sheet: str
    points: tuple[Point, ...]
    ends: tuple[WireEnd, WireEnd]

    @property
    def label(self) -> str:
        return f"wire {self.net} #{self.index}"

    @property
    def length(self) -> float:
        return sum(math.dist(a, b) for a, b in zip(self.points, self.points[1:], strict=False))


@dataclass
class Net:
    id: str
    name: str
    pins: list[tuple[str, int]]  # (part Id, pin index) as listed under the net
    wires: list[Wire]


@dataclass
class Sheet:
    id: str
    name: str
    area: Box | None  # inside the margins; None when the file has no page size


@dataclass
class Schematic:
    path: Path
    sheets: dict[str, Sheet]
    parts: dict[str, Part]
    nets: list[Net]
    notes: list[Text]
    lines: list[tuple[str, Shape, str]]  # documentary strokes: sheet, shape, label
    frames: list[tuple[str, Shape, str]]  # documentary rectangles and other shapes
    supply_names: frozenset[str]
    ground_names: frozenset[str]
    stats: dict[str, Any]
    # footprint style -> (name, {pad Id: pad number}); only footprints the file carries
    patterns: dict[str, tuple[str, dict[str, str]]] = field(default_factory=dict)
    # footprint style -> {pad number: (x, y)} in the footprint's own frame, Y up
    pad_places: dict[str, dict[str, Point]] = field(default_factory=dict)

    def sheet_ids(self) -> list[str]:
        return sorted(self.sheets, key=lambda s: (len(s), s))

    def wires(self) -> list[Wire]:
        return [wire for net in self.nets for wire in net.wires]

    def texts(self) -> list[Text]:
        return [t for part in self.parts.values() for t in part.texts] + self.notes


def _visible(marking: ET.Element, global_show: str | None) -> bool:
    show = marking.get("Show")
    return (global_show if show in (None, "Common") else show) == "Show"


def _part_shapes(lib: ET.Element, place: Any, boxed: Counter[str]) -> list[Shape]:
    shapes: list[Shape] = []
    for shape in lib.findall("Shapes/Shape"):
        kind = shape.get("Type") or "?"
        pts = _points(shape)
        if kind == "Text" or not pts:
            continue
        if kind not in OUTLINE_TYPES:
            boxed[kind] += 1
            shapes.append(rectangle(box_of([place(p) for p in rectangle(box_of(pts)).points])))
        elif kind == "Rectangle" and len(pts) == 2:
            corners = rectangle(box_of(pts)).points
            shapes.append(Shape(tuple(place(p) for p in corners), filled=True))
        else:
            shapes.append(Shape(tuple(place(p) for p in pts), filled=kind in FILLED_TYPES))
    return shapes


def read_schematic(path: Path) -> Schematic:
    document = DipTraceDocument.load(path, MAX_XML_BYTES)
    root = document.root
    sch = root.find("Schematic")
    if sch is None:
        raise ValueError(f"{path} has no <Schematic>: not a DipTrace schematic export")
    markings = sch.find("Settings/Markings")
    default_pt = float((markings.findtext("FontSizeFloat") if markings is not None else None)
                       or DEFAULT_FONT_PT)
    global_show: dict[str, str | None] = {}
    for tag in ("RefDes", "Value", "Name"):
        common = markings.find(tag + "Global") if markings is not None else None
        global_show[tag] = common.get("Show") if common is not None else None
    numbers = sch.find("Settings/PinNumbers")
    numbers_on = numbers is not None and numbers.get("Visible") == "Y"

    sheets: dict[str, Sheet] = {}
    for item in sch.findall("SheetSettings/Sheets/Sheet"):
        sid = str(len(sheets))  # parts and wires name a sheet by its position in this list
        w, h = float(item.findtext("SheetWidth") or 0), float(item.findtext("SheetHeight") or 0)
        left, right, top, bottom = (float(item.findtext(side + "Margin") or 0)
                                    for side in ("Left", "Right", "Top", "Bottom"))
        area = (-w / 2 + left, -h / 2 + bottom, w / 2 - right, h / 2 - top) if w and h else None
        sheets[sid] = Sheet(sid, item.findtext("Name") or sid, area)

    library: dict[tuple[str, str], ET.Element] = {}
    pin_counts: dict[str, int] = {}
    for component in root.findall("Library/Components/Component"):
        style = component.get("ComponentStyle") or ""
        symbols = component.findall("Part")
        pin_counts[style] = sum(len(s.findall("Pins/Pin")) for s in symbols)
        for index, symbol in enumerate(symbols):
            library[(style, str(index))] = symbol

    net_names = {n.get("Id") or "": n.findtext("Name") or "" for n in sch.findall("Nets/Net")}
    stats: dict[str, Any] = {}
    boxed: Counter[str] = Counter()
    no_symbol: list[str] = []
    estimated = unverified = hidden_numbers = 0
    parts: dict[str, Part] = {}
    for element in sch.findall("Components/Part"):
        style, section = element.get("ComponentStyle") or "", element.get("ComponentPart") or "0"
        at = (_f(element, "X"), _f(element, "Y"))
        angle = _f(element, "Angle")
        flip_x, flip_y = element.get("HorzFlip") == "Y", element.get("VertFlip") == "Y"
        unverified += bool(angle) and (flip_x or flip_y)
        sheet = element.get("Sheet") or "0"
        sheets.setdefault(sheet, Sheet(sheet, sheet, None))
        lib = library.get((style, section))
        footprint = lib.find("Pattern") if lib is not None else None
        part = Part(
            id=element.get("Id") or "", refdes=element.findtext("RefDes") or "?", sheet=sheet,
            port=lib is not None and lib.get("PartType") == "Net Port", style=style,
            section=section, value=element.findtext("Value") or "",
            name=element.findtext("Name") or "", at=at,
            library_pin_count=pin_counts.get(style, 0),
            pattern=(footprint.get("Style") or "") if footprint is not None else "",
        )
        parts[part.id] = part
        if lib is None:
            no_symbol.append(part.refdes)
            continue

        def place(p: Point, at: Point = at, angle: float = angle, flip_x: bool = flip_x,
                  flip_y: bool = flip_y) -> Point:
            return transform(p, at=at, angle=angle, flip_x=flip_x, flip_y=flip_y)

        placed = element.findall("Pins/Pin")
        show_numbers = numbers_on and element.get("ShowNumbers") != "Hide"
        for index, pin in enumerate(lib.findall("Pins/Pin")):
            net_id = placed[index].get("NetId") if index < len(placed) else None
            turn = math.radians(_f(pin, "Orientation"))
            away = (-math.cos(turn), math.sin(turn))
            base, length = (_f(pin, "X"), _f(pin, "Y")), _f(pin, "Length")
            tip = (base[0] + away[0] * length, base[1] + away[1] * length)
            part.pins.append(Pin(
                part=part, index=index, number=pin.findtext("PadNumber") or "",
                name=pin.findtext("Name") or "", net=net_names.get(net_id or "") or None,
                base=place(base), tip=place(tip),
                not_connected=index < len(placed) and placed[index].get("NotConnected") == "Y",
                power=pin.get("ElectricType") == "Power",
                kind=pin.get("ElectricType") or "", pad=pin.get("PadId") or "",
            ))
            hidden_numbers += show_numbers
            if pin.get("ShowName") == "Y" and part.pins[-1].name:
                font = pin.find("NameFont")
                size = text_size(part.pins[-1].name, _f(font, "FontSizeFloat") if font is not None
                                 and font.get("FontSizeFloat") else default_pt)
                start = (base[0] - away[0] * PIN_NAME_GAP_MM + _f(pin, "NameXShift"),
                         base[1] - away[1] * PIN_NAME_GAP_MM + _f(pin, "NameYShift"))
                corners = text_corners(start, size, "Left", "Center",
                                       math.atan2(-away[1], -away[0]))
                part.texts.append(Text(sheet, "pin_name", part.pins[-1].name,
                                       box_of([place(p) for p in corners]), part))
        part.outline = _part_shapes(lib, place, boxed)
        for shape in lib.findall("Shapes/Shape"):
            pts = _points(shape)
            if shape.get("Type") != "Text" or not pts:
                continue
            shown = {"Value": part.value, "Name": part.name, "RefDes": part.refdes}.get(
                shape.get("TextShow") or "")
            rows = [shown] if shown else _rows(shape)
            block = block_size(rows, _font(shape, default_pt), _f(shape, "LineSpacing", 1.0))
            corners = text_corners(pts[0], block, shape.get("HorzAlign") or "Left",
                                   shape.get("VertAlign") or "Center", _f(shape, "Angle"))
            if any(rows):
                part.texts.append(Text(sheet, "symbol_text", " / ".join(rows),
                                       box_of([place(p) for p in corners]), part))
        body = box_union([s.box for s in part.outline]) if part.outline else (*at, *at)
        points = (_f(element, "MarkingFontSizeFloat") if element.get("CustomMarkingFont") == "Y"
                  else 0.0) or default_pt
        for tag, role, shown_text in (("RefDes", "refdes", part.refdes),
                                      ("Value", "value", part.value), ("Name", "name", part.name)):
            marking = element.find(tag + "Marking")
            if marking is None or not shown_text or not _visible(marking, global_show[tag]):
                continue
            size = text_size(shown_text, points)
            if marking.get("Align") == "Position":
                corners = text_corners((at[0] + _f(marking, "X"), at[1] + _f(marking, "Y")), size,
                                       marking.get("Horz") or "Center",
                                       marking.get("Vert") or "Center", _f(marking, "Angle"))
                guessed = False
            else:  # DipTrace decides: assume RefDes above the body, everything else below
                above = role == "refdes"
                y = body[3] + AUTO_MARKING_GAP_MM if above else body[1] - AUTO_MARKING_GAP_MM
                corners = text_corners(((body[0] + body[2]) / 2, y), size, "Center",
                                       "Bottom" if above else "Top", 0.0)
                guessed = True
                estimated += 1
            part.texts.append(Text(sheet, role, shown_text, box_of(corners), part, guessed))

    nets: list[Net] = []
    for element in sch.findall("Nets/Net"):
        net = Net(element.get("Id") or "", element.findtext("Name") or "", [], [])
        for item in element.findall("Pins/Item"):
            net.pins.append((item.get("Part") or "", int(item.get("Pin") or 0)))
        for index, wire in enumerate(element.findall("Wires/Wire")):
            ends = tuple(
                WireEnd(wire.get("Connected" + k) or "?", _int(wire.get("Object" + k)),
                        _int(wire.get("SubObject" + k)), wire.get("Bus" + k))
                for k in "12"
            )
            net.wires.append(Wire(net.name, net.id, index, wire.get("Sheet") or "0",
                                  tuple(_points(wire)), (ends[0], ends[1])))
        nets.append(net)

    notes: list[Text] = []
    strokes: list[tuple[str, Shape, str]] = []
    frames: list[tuple[str, Shape, str]] = []
    for shape in sch.findall("Shapes/Shape"):
        sheet, kind, pts = shape.get("Sheet") or "0", shape.get("Type") or "?", _points(shape)
        if not pts:
            continue
        label = f"{kind.lower()} #{shape.get('Id')}"
        if kind == "Text":
            rows = _rows(shape)
            block = block_size(rows, _font(shape, default_pt), _f(shape, "LineSpacing", 1.0))
            corners = text_corners(pts[0], block, shape.get("HorzAlign") or "Left",
                                   shape.get("VertAlign") or "Center", _f(shape, "Angle"))
            if any(rows):
                notes.append(Text(sheet, "note", " / ".join(rows), box_of(corners)))
        elif kind in ("Line", "Polyline", "Arrow"):
            strokes.append((sheet, Shape(tuple(pts)), label))
        else:
            frames.append((sheet, rectangle(box_of(pts)), label))

    erc = sch.find("ERC")
    stats.update(
        sheets=len(sheets), parts=len(parts), nets=len(nets),
        wires=sum(len(n.wires) for n in nets), default_font_pt=default_pt,
        shapes_as_bounding_box=dict(sorted(boxed.items())),
        parts_without_symbol=sorted(no_symbol),
        markings_placed_by_diptrace=estimated,
        parts_flipped_and_rotated=unverified,
        pin_numbers_not_modelled=hidden_numbers,
    )
    return Schematic(
        path=path, sheets=sheets, parts=parts, nets=nets, notes=notes, lines=strokes,
        frames=frames,
        supply_names=_template(erc, "VCCTemplate"), ground_names=_template(erc, "GNDTemplate"),
        stats=stats,
        patterns={
            pattern.get("PatternStyle") or "": (
                pattern.findtext("Name") or "",
                {pad.get("Id") or "": pad.findtext("Number") or ""
                 for pad in pattern.findall("Pads/Pad")})
            for pattern in root.findall("Library/Library/Patterns/Pattern")
        },
        pad_places={
            pattern.get("PatternStyle") or "": {
                pad.findtext("Number") or "": (_f(pad, "X"), _f(pad, "Y"))
                for pad in pattern.findall("Pads/Pad")}
            for pattern in root.findall("Library/Library/Patterns/Pattern")
        },
    )


def _rows(shape: ET.Element) -> list[str]:
    return [line.text or "" for line in shape.findall("TextLines/TextLine")]


def _font(shape: ET.Element, default: float) -> float:
    return _f(shape, "FontSizeFloat") or _f(shape, "FontSize") or default


def _int(raw: str | None) -> int | None:
    try:
        return int(raw) if raw is not None else None
    except ValueError:
        return None


def _template(erc: ET.Element | None, tag: str) -> frozenset[str]:
    raw = erc.findtext(tag) if erc is not None else None
    return frozenset(name.strip() for name in (raw or "").split(";") if name.strip())
