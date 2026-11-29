"""Synthetic DipTrace exports for the gate tests: a schematic and a board that pass
every gate, built so that a test can change one thing and watch one gate fail.

Nothing here comes from a real design; the XML only follows the structure of
DipTrace 5.3 exports.
"""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

# A two-pin part 10.16 mm between pin tips, a supply flag (pin down), a ground symbol
# (pin up) and an arrow port (pin to the left). Pins are 2.54 mm long.
SCHEMATIC_LIBRARY = """
<Library Type="DipTrace-ComponentLibrary" Units="mm">
<Library Type="DipTrace-PatternLibrary" Units="mm"><Patterns>
 <Pattern PatternStyle="Chip"><Name>R_0603</Name><Pads>
  <Pad Id="1" X="-0.8" Y="0"><Number>1</Number></Pad>
  <Pad Id="2" X="0.8" Y="0"><Number>2</Number></Pad></Pads></Pattern></Patterns></Library>
<Components>
 <Component Id="0" ComponentStyle="TwoPin"><Part Id="0" RefDes="R" PartType="Normal">
  <Pattern Style="Chip"/><Pins>
   <Pin X="-2.54" Y="0" Orientation="0" Length="2.54" ElectricType="Passive" ShowName="N"
    PadId="1">
    <Name>1</Name><PadNumber>1</PadNumber></Pin>
   <Pin X="2.54" Y="0" Orientation="180" Length="2.54" ElectricType="Passive" ShowName="N"
    PadId="2">
    <Name>2</Name><PadNumber>2</PadNumber></Pin>
  </Pins>
  <Shapes><Shape Type="Rectangle"><Points><Point X="-2.54" Y="-1"/><Point X="2.54" Y="1"/>
  </Points></Shape></Shapes></Part></Component>
 <Component Id="1" ComponentStyle="Flag"><Part Id="0" RefDes="PWR" PartType="Net Port">
  <Pins><Pin X="0" Y="0" Orientation="270" Length="2.54" ElectricType="Power" ShowName="N">
   <Name>VCC</Name><PadNumber>1</PadNumber></Pin></Pins>
  <Shapes><Shape Type="Line"><Points><Point X="-2" Y="0"/><Point X="2" Y="0"/></Points></Shape>
  </Shapes></Part></Component>
 <Component Id="2" ComponentStyle="Ground"><Part Id="0" RefDes="GND" PartType="Net Port">
  <Pins><Pin X="0" Y="0" Orientation="90" Length="2.54" ElectricType="Power" ShowName="N">
   <Name>GND</Name><PadNumber>1</PadNumber></Pin></Pins>
  <Shapes><Shape Type="Line"><Points><Point X="-2" Y="0"/><Point X="2" Y="0"/></Points></Shape>
   <Shape Type="Line"><Points><Point X="-1" Y="-1"/><Point X="1" Y="-1"/></Points></Shape>
  </Shapes></Part></Component>
 <Component Id="3" ComponentStyle="Arrow"><Part Id="0" RefDes="NP" PartType="Net Port">
  <Pins><Pin X="0" Y="0" Orientation="0" Length="2.54" ElectricType="Passive" ShowName="N">
   <Name>1</Name><PadNumber>1</PadNumber></Pin></Pins>
  <Shapes><Shape Type="Polyline"><Points><Point X="0" Y="1.27"/><Point X="1.27" Y="0"/>
   <Point X="0" Y="-1.27"/></Points></Shape></Shapes></Part></Component>
</Components></Library>"""


class Sch:
    """A schematic under construction. Part Ids are positions, as DipTrace keeps them."""

    def __init__(self) -> None:
        self.parts: list[str] = []
        self.nets: dict[str, dict[str, list[str]]] = {}
        self.shapes: list[str] = []
        self.sheet = (297.0, 210.0, 10.0)  # width, height, margin

    def _net(self, name: str) -> tuple[int, dict[str, list[str]]]:
        net = self.nets.setdefault(name, {"pins": [], "wires": []})
        return list(self.nets).index(name), net

    def part(self, refdes: str, style: str, at: tuple[float, float], nets: list[str | None], *,
             marks: dict[str, tuple[float, float]] | None = None, value: str = "",
             angle: float = 0.0, align: str = "Position") -> int:
        """Place a part; `marks` maps RefDes/Value/Name to the offset of a shown marking."""
        part_id = len(self.parts)
        pins = ""
        for index, name in enumerate(nets):
            net_id = -1
            if name is not None:
                net_id, net = self._net(name)
                net["pins"].append(f'<Item Part="{part_id}" Pin="{index}"/>')
            pins += f'<Pin NetId="{net_id}"/>'
        shown = "".join(
            f'<{tag}Marking Show="{"Show" if tag in (marks or {}) else "Hide"}" Align="{align}" '
            f'Horz="Center" Vert="Center" X="{(marks or {}).get(tag, (0, 0))[0]}" '
            f'Y="{(marks or {}).get(tag, (0, 0))[1]}" Angle="0"/>'
            for tag in ("RefDes", "Value", "Name"))
        self.parts.append(
            f'<Part Id="{part_id}" ComponentStyle="{style}" ComponentPart="0" Sheet="0" '
            f'X="{at[0]}" Y="{at[1]}" Angle="{angle}"><RefDes>{refdes}</RefDes>'
            f"<Value>{value}</Value><Name>{value}</Name>{shown}<Pins>{pins}</Pins></Part>")
        return part_id

    def wire(self, net: str, points: list[tuple[float, float]], start: tuple[Any, ...],
             end: tuple[Any, ...]) -> int:
        """Add a wire; an end is ("Pin", part, pin), ("Wire", index, point) or ("Free",)."""
        net_id, found = self._net(net)
        ends = ""
        for side, spec in (("1", start), ("2", end)):
            obj, sub = (list(spec[1:]) + [-1, -1])[:2]
            bus = net_id if spec[0] == "Wire" else -1
            ends += (f' Connected{side}="{spec[0]}" Bus{side}="{bus}" Object{side}="{obj}" '
                     f'SubObject{side}="{sub}"')
        body = "".join(f'<Point X="{x}" Y="{y}"/>' for x, y in points)
        found["wires"].append(f'<Wire Id="{len(found["wires"])}" Sheet="0"{ends}>'
                              f"<Points>{body}</Points></Wire>")
        return len(found["wires"]) - 1

    def note(self, text: str, at: tuple[float, float], size: float = 8.0) -> None:
        self.shapes.append(
            f'<Shape Type="Text" Sheet="0" Angle="0" FontSizeFloat="{size}" HorzAlign="Left" '
            f'VertAlign="Center"><Points><Point X="{at[0]}" Y="{at[1]}"/></Points>'
            f"<TextLines><TextLine>{text}</TextLine></TextLines></Shape>")

    def line(self, a: tuple[float, float], b: tuple[float, float]) -> None:
        self.shapes.append(
            f'<Shape Id="{len(self.shapes)}" Type="Line" Sheet="0"><Points>'
            f'<Point X="{a[0]}" Y="{a[1]}"/><Point X="{b[0]}" Y="{b[1]}"/></Points></Shape>')

    def xml(self) -> bytes:
        w, h, margin = self.sheet
        nets = "".join(
            f'<Net Id="{i}"><Name>{name}</Name><Pins>{"".join(net["pins"])}</Pins>'
            f'<Wires>{"".join(net["wires"])}</Wires></Net>'
            for i, (name, net) in enumerate(self.nets.items()))
        margins = "".join(f"<{side}Margin>{margin}</{side}Margin>"
                          for side in ("Left", "Top", "Right", "Bottom"))
        return (
            '<Source Type="DipTrace-Schematic" Version="5.3.0.3" Units="mm">'
            f"{SCHEMATIC_LIBRARY}<Schematic><SheetSettings><Sheets><Sheet><Id>0</Id>"
            f"<Name>Main</Name><SheetWidth>{w}</SheetWidth><SheetHeight>{h}</SheetHeight>"
            f"{margins}</Sheet></Sheets></SheetSettings><Settings><Markings>"
            "<FontSizeFloat>8</FontSizeFloat></Markings></Settings>"
            f'<Components>{"".join(self.parts)}</Components><Nets>{nets}</Nets>'
            f'<Shapes>{"".join(self.shapes)}</Shapes></Schematic></Source>').encode()

    def write(self, folder: Path, name: str = "design.dchxml") -> Path:
        path = folder / name
        path.write_bytes(self.xml())
        return path


LABELS = {"RefDes": (0.0, 3.0), "Value": (0.0, -3.0)}


def base_schematic(*, r1_marks: dict[str, tuple[float, float]] | None = None,
                   r2_at: tuple[float, float] = (20.0, 0.0),
                   flag_at: tuple[float, float] = (-10.0, 6.0),
                   ground_at: tuple[float, float] = (30.0, -6.0),
                   ground_angle: float = 0.0, flag_angle: float = 0.0) -> Sch:
    """+5V flag - R1 - R2 - ground symbol in one row, every connection wired.

    Parts: 0 R1 at (0, 0), 1 R2, 2 the flag PWR1, 3 the ground symbol GND1.
    Wires: +5V #0 R1.1 -> flag, MID #0 R1.2 -> R2.1, GND #0 R2.2 -> ground.
    """
    sch = Sch()
    x2, y2 = r2_at
    sch.part("R1", "TwoPin", (0, 0), ["+5V", "MID"], marks=r1_marks or LABELS, value="10k")
    sch.part("R2", "TwoPin", r2_at, ["MID", "GND"], marks=LABELS, value="22k")
    sch.part("PWR1", "Flag", flag_at, ["+5V"], marks={"Name": (0, 2.5)}, value="+5V",
             angle=flag_angle)
    sch.part("GND1", "Ground", ground_at, ["GND"], value="GND", angle=ground_angle)
    flag_tip = (flag_at[0], flag_at[1] + (2.54 if flag_angle else -2.54))
    ground_tip = (ground_at[0], ground_at[1] + (-2.54 if ground_angle else 2.54))
    sch.wire("+5V", [(-5.08, 0), (flag_at[0], 0), flag_tip], ("Pin", 0, 0), ("Pin", 2, 0))
    sch.wire("MID", [(5.08, 0), (x2 - 5.08, y2)], ("Pin", 0, 1), ("Pin", 1, 0))
    sch.wire("GND", [(x2 + 5.08, y2), (ground_at[0], y2), ground_tip], ("Pin", 1, 1),
             ("Pin", 3, 0))
    return sch


def complete_schematic(**options: Any) -> Sch:
    """The base plus C1 from +5V to GND, so that no net ends on a single pin."""
    sch = base_schematic(**options)
    c1 = sch.part("C1", "TwoPin", (10, -15), ["+5V", "GND"], marks=LABELS, value="100n")
    sch.wire("+5V", [(4.92, -15.0), (-10.0, -15.0), (-10.0, 0.0)], ("Pin", c1, 0), ("Wire", 0, 1))
    sch.wire("GND", [(15.08, -15.0), (27.0, -15.0), (27.0, 0.0)], ("Pin", c1, 1), ("Wire", 0, 1))
    return sch


def contract(folder: Path) -> Path:
    """A rules file whose schematic contract the complete schematic keeps."""
    path = folder / "rules.json"
    path.write_text(json.dumps({"schematic": [
        {"pin": "R1.1", "net": "+5V", "why": "the divider hangs on the rail"},
        {"between": ["+5V", "GND"], "value": "100nF", "min": 1, "why": "decoupling"}]}))
    return path


def native_schematic_run(folder: Path, source: Path, *, erc: str = "no_errors_found",
                         copy: Path | None = None) -> Path:
    """The folder a native acceptance run leaves: result.json, erc.json and saved copies."""
    folder.mkdir()
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    (folder / "result.json").write_text(json.dumps({
        "completed": True, "source_sha256": digest, "source_sha256_after": digest,
        "erc_status": erc}), encoding="utf-8")
    (folder / "erc.json").write_text(json.dumps({"status": erc}), encoding="utf-8")
    for name in ("open-save.dchxml", "reexport.dchxml"):
        shutil.copy(copy or source, folder / name)
    return folder


BOARD_LIBRARY = """
<Library Type="DipTrace-ComponentLibrary" Units="mm"><Library Type="DipTrace-PatternLibrary">
 <PadStyles>
  <PadStyle Name="Smd" Type="Surface"><MainStack Shape="Rectangle" Width="1" Height="1"/>
  </PadStyle>
  <PadStyle Name="Pin" Type="Through" HoleType="Round" Hole="0.8">
   <MainStack Shape="Rectangle" Width="1.6" Height="1.6"/></PadStyle>
 </PadStyles>
 <Patterns>
  <Pattern PatternStyle="Chip"><Name>CHIP</Name><Pads>
   <Pad Id="1" Style="Smd" X="-1" Y="0" Angle="0" Side="Top"><Number>1</Number></Pad>
   <Pad Id="2" Style="Smd" X="1" Y="0" Angle="0" Side="Top"><Number>2</Number></Pad>
  </Pads></Pattern>
  <Pattern PatternStyle="Header"><Name>HDR2</Name><Pads>
   <Pad Id="1" Style="Pin" X="-1.27" Y="0" Angle="0" Side="Top"><Number>1</Number></Pad>
   <Pad Id="2" Style="Pin" X="1.27" Y="0" Angle="0" Side="Top"><Number>2</Number></Pad>
  </Pads></Pattern>
 </Patterns></Library></Library>"""


class Pcb:
    """A two-layer board under construction (layer 0 Top, layer 1 Bottom)."""

    def __init__(self, size: tuple[float, float] = (20.0, 20.0)) -> None:
        self.size = size
        self.components: list[str] = []
        self.nets: dict[str, list[str]] = {}
        self.pours: list[str] = []
        self.fills: list[str] = []
        self.shapes: list[str] = []
        self.ratlines = ""
        self.design_errors: int | None = None  # a number: DipTrace ran its DRC and saved this many
        self.clearance = 0.2

    def _net(self, name: str) -> int:
        self.nets.setdefault(name, [])
        return list(self.nets).index(name)

    def comp(self, refdes: str, pattern: str, at: tuple[float, float],
             nets: dict[int, str], *, angle: float = 0.0, side: str = "Top",
             silk: tuple[float, float] | None = (0.0, 2.0), font: float = 3.0,
             mark: str = 'Align="Position" Angle="0"') -> None:
        pads = "".join(f'<Pad Id="{pad}" NetId="{self._net(net)}"/>' for pad, net in nets.items())
        x, y = silk or (0.0, 0.0)
        self.components.append(
            f'<Component Id="{len(self.components)}" PatternStyle="{pattern}" X="{at[0]}" '
            f'Y="{at[1]}" Angle="{angle}" Side="{side}" MarkingFontSizeFloat="{font}" '
            f'CustomMarkingFont="Y"><RefDes>{refdes}</RefDes><Pads>{pads}</Pads><RefDesMarking>'
            f'<Silk Show="{"Show" if silk else "Hide"}" Horz="Center" Vert="Center" X="{x}" '
            f'Y="{y}" {mark}/></RefDesMarking></Component>')

    def via(self, net: str, at: tuple[float, float]) -> None:
        self.components.append(
            f'<Component Id="{len(self.components)}" Type="Via" ViaStyle="0" X="{at[0]}" '
            f'Y="{at[1]}"><Pads><Pad Id="1" NetId="{self._net(net)}"/></Pads></Component>')

    def trace(self, net: str, points: list[tuple[Any, ...]]) -> None:
        """Points are (x, y) for the first, then (x, y, layer, width[, "via"]): the layer
        and width of the segment that ends there, and a via on that point."""
        self._net(net)
        body = f'<Point X="{points[0][0]}" Y="{points[0][1]}"/>'
        for x, y, layer, width, *via in points[1:]:
            body += (f'<Point X="{x}" Y="{y}" Lay="{layer}" Width="{width}" '
                     f'ViaStyle="{0 if via else -1}"/>')
        self.nets[net].append(f"<Trace><Points>{body}</Points></Trace>")

    def pour(self, layer: int, *, net: str = "GND", poured: bool = True,
             spoke: str = "4 spoke", fill: tuple[list[tuple[float, float, float, float]],
                                                 list[tuple[float, ...]]] | None = None) -> None:
        """fill: the copper as DipTrace saves it after pouring: boxes (x0, y0, x1, y1, island)
        hatched every 0.1 mm, and spokes (x1, y1, x2, y2, width, island)."""
        w, h = self.size
        corners = [(0.5, 0.5), (w - 0.5, 0.5), (w - 0.5, h - 0.5), (0.5, h - 0.5)]
        body = "".join(f'<Point X="{x}" Y="{y}"/>' for x, y in corners)
        self.pours.append(
            f'<CopperPour Id="{len(self.pours)}" NetId="{self._net(net)}" Lay="{layer}" '
            f'Poured="{"Y" if poured else "N"}" Spoke="{spoke}" LineWidth="0.1">'
            f"<Points>{body}</Points></CopperPour>")
        if fill is not None:
            boxes, spokes = fill
            rows = [(x0, round(y0 + 0.1 * row, 4), x1, island) for x0, y0, x1, y1, island in boxes
                    for row in range(round((y1 - y0) / 0.1) + 1)]
            lines = " ".join(f"{x0} {y} {x1} {y} {island}" for x0, y, x1, island in rows)
            self.fills.append(f'<Fill Id="{len(self.pours) - 1}"><L>{lines}</L><S>'
                              f'{" ".join(" ".join(map(str, s)) for s in spokes)}</S></Fill>')

    def xml(self) -> bytes:
        w, h = self.size
        nets = "".join(f'<Net Id="{i}"><Name>{name}</Name><Traces>{"".join(traces)}</Traces></Net>'
                       for i, (name, traces) in enumerate(self.nets.items()))
        done = "" if self.design_errors is None else "<DRCDone>Y</DRCDone>"
        errors = f'<DesignErrors>{"<DesignError/>" * self.design_errors}</DesignErrors>' \
            if self.design_errors else ""
        rule = (f'TraceToTrace="{self.clearance}" TraceToPad="{self.clearance}" '
                f'TraceToSmd="{self.clearance}" TraceToVia="{self.clearance}"')
        return (
            f'<Source Type="DipTrace-PCB" Version="5.3.0.3" Units="mm">{BOARD_LIBRARY}<Board>'
            f'<BoardOutline><Points><Point X="0" Y="0"/><Point X="{w}" Y="0"/>'
            f'<Point X="{w}" Y="{h}"/><Point X="0" Y="{h}"/></Points></BoardOutline>'
            '<CopperLayers><Lay Id="0"><Name>Top</Name></Lay><Lay Id="1"><Name>Bottom</Name>'
            '</Lay></CopperLayers><ViaStyles><ViaStyle Id="0" Size="0.6" HoleSize="0.3"/>'
            f'</ViaStyles><DRC><LayClearances><LayClearance Lay="0" {rule}/>'
            f'<LayClearance Lay="1" {rule}/></LayClearances>{done}</DRC>'
            f'<Components>{"".join(self.components)}</Components>'
            f"{errors}<Ratlines>{self.ratlines}</Ratlines><Nets>{nets}</Nets>"
            f'<CopperPours>{"".join(self.pours)}</CopperPours>'
            f'<CopperPourFills>{"".join(self.fills)}</CopperPourFills>'
            f'<Shapes>{"".join(self.shapes)}</Shapes></Board></Source>').encode()

    def write(self, folder: Path, name: str = "board.dipxml") -> Path:
        path = folder / name
        path.write_bytes(self.xml())
        return path


def base_board(*, supply_width: float = 0.5, supply_bend: tuple[float, float] = (1.73, 10.0),
               signal: bool = True, ground_via: bool = True, poured: bool = True,
               spoke: str = "4 spoke", size: tuple[float, float] = (20.0, 20.0),
               font: float = 3.0, r1_silk: tuple[float, float] = (0.0, 2.0),
               r1_mark: str = 'Align="Position" Angle="0"') -> Pcb:
    """Header J1 (+5V, GND), R1 and R2 in series, GND back on Bottom through one via.

    +5V runs J1.1 -> R1.1 on Top, SIG R1.2 -> R2.1 on Top, GND R2.2 -> via (17, 10) on
    Top and on to the through-hole J1.2 on Bottom; both layers carry a poured GND plane.
    """
    pcb = Pcb(size)
    pcb.comp("J1", "Header", (3, 5), {1: "+5V", 2: "GND"}, silk=(0, 2.5), font=font)
    pcb.comp("R1", "Chip", (8, 10), {1: "+5V", 2: "SIG"}, silk=r1_silk, font=font, mark=r1_mark)
    pcb.comp("R2", "Chip", (14, 10), {1: "SIG", 2: "GND"}, font=font)
    pcb.trace("+5V", [(1.73, 5), (*supply_bend, 0, supply_width), (7, 10, 0, supply_width)])
    if signal:
        pcb.trace("SIG", [(9, 10), (13, 10, 0, 0.25)])
    via = ("via",) if ground_via else ()
    pcb.trace("GND", [(15, 10), (17, 10, 0, 0.25, *via), (17, 5, 1, 0.25), (4.27, 5, 1, 0.25)])
    pcb.pour(0, poured=poured, spoke=spoke)
    pcb.pour(1, poured=poured, spoke=spoke)
    return pcb


def native_board_run(folder: Path, source: Path, *, drc: str = "pass",
                     steps: tuple[str, ...] = ("open", "refill_copper", "run_drc", "save"),
                     name: str = "evidence.json", saved: bool = False) -> Path:
    """The evidence of `pcb_native_acceptance run` on `source`; `saved`: source is the file
    DipTrace wrote after its DRC, not the one it opened."""
    folder.mkdir()
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    (folder / name).write_text(json.dumps({
        "completed": True, "project_sha256_before": "0" * 64 if saved else digest,
        "output_xml_sha256": digest if saved else "1" * 64,
        "drc_status": drc, "native_steps": [{"name": step, "status": "completed"}
                                            for step in steps]}), encoding="utf-8")
    return folder
