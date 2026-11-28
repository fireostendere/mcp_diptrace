# Quality gates

The gates read one DipTrace XML export, a schematic (`.dchxml`) or a board (`.dipxml`),
and answer per gate: PASS, FAIL or NOT_RUN, with the numbers behind the answer and a list
of findings (sheet or layer, objects by RefDes and net name, place in mm, measured value,
limit). Code: `src/diptrace_mcp/gates/`. Every limit is a constant at the top of
`schematic_gates.py` or `board_gates.py`.

```bash
python -m diptrace_mcp.gates <file.dchxml|file.dipxml> [--native <folder>] [--rules <file.json>] [--json] [--offline]
```

One line per gate, then every finding. Exit 0 only when no gate FAILs and none is NOT_RUN;
exit 1 when a gate stops the file; exit 2 when the file cannot be read. `--offline` lets
NOT_RUN gates through and prints that it did: an offline pass is a working check, not an
acceptance. `scripts/pcb_quality_gate.py` and the `run_quality_gate` tool take their stage
decision from these gates: the SCH gates in the schematic stage, the PCB gates in the
board stage.

Where a limit comes from is named in the last column: **measured** (DipTrace 5.3
behaviour seen on its own output), **file** (a value the document itself holds),
**IPC-2221**, or **house** (a rule of this project, `AGENTS.md`).

## Schematic gates

Every gate looks at every sheet and reports the count per sheet.

| Gate | What it measures | Limit | Source |
|---|---|---|---|
| SCH-WIRE-FORM | Every wire starts on a pin and has no `Free` end. An end on another wire names a wire of the same net and sheet by its position in the net's wire list and a point `k` of it, and lies on the segment that ends in point `k`. A pin end sits on the pin tip. Every pin listed in a net has a wire end on its tip. No drawn tree reaches fewer than two pins. | end within 0.001 mm; wire at least 0.5 mm long | measured: DipTrace redraws, on open, every wire whose first end is on a wire or that has a free end, straight through parts; it saves a mid-run joint without a point of its own; it saves a wire of about 0.25 mm as a point, 0.5 mm survives. 0.001 mm is the size of its coordinate rounding. |
| SCH-CROSSING | No wire crosses, touches or runs along a wire of another net; no wire lies on a pin stub of another net; no wire runs through a symbol (a port of the wire's own net excepted; the last 0.05 mm of a wire on a part's own pin is not "through"). Documentary lines of the overview sheet are checked among themselves: they may share an end, not cross or overlap. | contact is anything nearer than 0.01 mm | house |
| SCH-CLEARANCE | Distance between a symbol or pin stub and a wire, pin stub or symbol of a different net. A normal part's body belongs to no net. Not foreign: the same net, the pins and glyph of one part, a wire that reaches a pin tip of that part, and two ports of one style whose pin tips are 2.54 mm apart. | at least 1.0 mm | house. DipTrace reports "Pin superimposing" at 0.07 mm and nothing at 0.19 mm, so its ERC cannot stand in for this. |
| SCH-TEXT | No visible text box (RefDes, value, port name, pin name, text of a symbol, sheet note) within the margin of another text, a wire, a pin stub, a documentary line or a symbol of another part. | 0.3 mm margin | house; text size is measured, see below |
| SCH-LABEL-OWNER | Every visible RefDes and value is near its own part's box (symbol and pins) and nearer to it than to any other part's box. | 8 mm | house |
| SCH-POWER-UP | A supply flag's pin points down and a ground symbol's pin up; the flag is not below, and the ground symbol not above, the far end of the wire on its pin. Flags and ground symbols are ports with a `Power` pin; the net is ground when its name is in the file's `GNDTemplate` or looks like `GND`, `AGND`, `VSS`. | pin within 1 degree of vertical | house |
| SCH-LOCAL | A two-pin part with RefDes prefix R, C, L, FB, D or F whose both pins reach only net ports, while a pin of another part on one of those nets is near on the same sheet. Such a part has to be wired, not labelled. | 40 mm between pin tips | house |
| SCH-PAGE | Symbols, pins, wires, texts and sheet shapes are inside the sheet's margins. The page is `SheetWidth` x `SheetHeight` around the origin. | 0 mm outside | file |
| SCH-NATIVE | The folder of a native acceptance run: `result.json` is complete and names this file's SHA-256, `result.json` and `erc.json` say `no_errors_found`, and DipTrace's saved copies (`open-save.dchxml`, `reexport.dchxml`) hold the same pin records (RefDes, section, pin, pad, name, net, NC) and draw the same lines per net and sheet. | lines equal within 0.001 mm | measured. `review_required` fails: the gate cannot read the dialog picture. |

Text size: DipTrace's vector font advances about 0.235 mm per character per point and is
about 0.28 mm high per point, so a 9 pt label of 8 characters is about 17 mm wide and
2.5 mm high (measured). A marking takes the part's font size only with
`CustomMarkingFont="Y"`, otherwise `Schematic/Settings/Markings`, otherwise 8 pt.

## Board gates

| Gate | What it measures | Limit | Source |
|---|---|---|---|
| PCB-UNROUTED | The file holds no ratlines, and the component pads of every net with two or more pads are one piece of copper: traces, vias and pads that touch on a shared layer, plus everything of the net inside a pour of that net when the pour is poured. The number of nets joined only through a pour is reported. | copper nearer than 0.001 mm is joined | house |
| PCB-ANGLES | Every trace segment runs at 0, 45 or 90 degrees. Arcs are counted, not judged. | 0.5 degree; segments under 0.01 mm are coordinate rounding | house |
| PCB-WIDTH | The narrowest segment of every power net. With a rules file the width for the net's current follows IPC-2221, `I = k * dT^0.44 * A^0.725` with `k = 0.048` on an outer layer and `0.024` inside, `A` in square mil, 1.378 mil per oz. Supply-named nets the rules do not cover, and all of them without a rules file, need the default width. A rule that matches no net is a finding. | from the current; default 0.5 mm for `+*`, `VBUS*`, `VCC*`, `VDD*`, `VIN*`, `VBAT*`, `3V3`-like names | IPC-2221; the default is house |
| PCB-VIAS | Where a trace changes layer, or two traces of a net on two layers end on the same point, there is a via or a through-hole pad of that net. A two-layer board with traces on both layers has at least one via. | ends within 0.01 mm are one point | house |
| PCB-POUR | Each outer layer has a pour on a ground net, the pour is poured, and through-hole pads join it by spokes when the board has through-hole ground pads. | `Poured="Y"`, `Spoke` not `Direct` | house; measured: a pour stays `Poured="N"` until DipTrace's "Update All Copper Pours" runs and the file is saved |
| PCB-STITCH | Ground vias per board area, and the farthest point of the board from a ground via or through-hole ground pad, sampled every 1 mm. | one via per 4 cm2; 25 mm | house |
| PCB-SILK | Silk texts: not mirrored on the top side, not turned to read upside down (between 90 and 270 degrees), high enough, not on a pad, via or hole, not on each other, inside the outline. Lines drawn on a silk layer of the board are checked against pads, vias, holes and the outline as well. | 0.8 mm high; the document's `SilkClearance`, else 0 | house; text height from the font model above |
| PCB-DIFFPAIR | Nets that pair by name, `..._DP`/`..._DM` or `...D+`/`...D-`: trace lengths and the set of layers. | 1.5 mm | house |
| PCB-CLEARANCE | Gap between a trace or via and a trace, via or pad of another net on the same layer, and between a trace or via and the board outline. Pad to pad is the footprint's own geometry and is not judged. | the document's `DRC/LayClearances` value for the pair, else `TraceToTrace`, else the net-class clearance; the outline takes `TraceToTrace` | file. NOT_RUN when the file holds no clearance. |
| PCB-NATIVE | The folder of a native board run: `result.json` is complete, names this file's SHA-256, has a pour refill step and `drc_status` `pass`. | | measured |

Rules file for PCB-WIDTH (`--rules`, or a `Width rules:` line in `PCB_BUILD.md`). Net
names may be shell patterns; `copper_oz` defaults to 1 and `temperature_rise_c` to 10:

```json
{"copper_oz": 1, "temperature_rise_c": 10, "nets": {"+5V": 2.0, "VBUS*": 1.5}}
```

## How the files are read

- Schematic: Y points up. A part is flipped in its own frame, then turned
  counter-clockwise by `Angle` radians (checked on wire ends that sit on pin tips of
  turned parts and of flipped parts; none at hand was both, and the gates that use
  symbols report how many are). `Sheet="n"` is the position of the sheet in the list.
- Symbol shapes `Line`, `Polyline`, `Rectangle` and `Polygon` are read as their outline,
  rectangles and polygons as areas. Every other shape (`Arc`, `Obround`, `FillObround`,
  `Arrow`, ...) is read as its bounding box; each gate that uses symbols reports how many.
- Board: a pad is turned counter-clockwise by the component's `Angle` radians. DipTrace's
  own PDF export of the reference board shows all 49 pads of its quarter-turned parts
  there and 34 with the opposite sense. A bottom-side component is mirrored in X first;
  that follows this repository's adapters and no native board with bottom-side parts was
  at hand, so the count of such components is reported with the gates that depend on it.
- A trace point carries the layer and width of the segment that ends in it and the via on
  it. A marking offset is in board axes and does not turn with the component.

## What the gates do not see

A gate never passes what it could not measure in silence; it reports the count or fails.

- A marking whose `Align` is not `Position` is placed by DipTrace; its place is not in the
  file. SCH-TEXT, SCH-LABEL-OWNER and PCB-SILK fail with the count of such markings.
- Pin numbers are not modelled (count reported). Pin names are assumed to start 1 mm
  inside the body from the pin; the distance between the lines of a note is assumed to be
  0.52 mm per point. Texts in a TrueType font use the vector font's size.
- The filled shape of a pour is not in the XML. PCB-UNROUTED trusts a poured pour to join
  what lies inside its outline; islands and clearances of the fill are DipTrace's own
  check, which is what PCB-NATIVE is for.
- Trace arcs are read as chords and reported. No sample of a mirrored board text was at
  hand: the attributes `Mirror`, `Mirrored`, `TextMirror`, `Flip`, `HorzFlip` on a text
  are taken as "mirrored".
- Not gated at all: via-in-pad, courtyard overlap, pour-to-copper clearance, impedance.
