# Review Engine

`run_review` combines two kinds of checks:

- **The makePCB design gates** ([makePCB](https://github.com/fireostendere/makePCB),
  [gate list](https://github.com/fireostendere/makePCB/blob/main/docs/QUALITY_GATES.md)).
  `makepcb_checks.py` runs them on the document's current bytes and turns each finding into
  a `Finding` with `check_id` `makepcb.<GATE>`. A finding of a gate on what can stop the
  circuit or the board (FAIL) is an `error`; a finding of a gate on how the drawing reads
  (REMARK) is a `warning`. Gates that need inputs an offline review does not have (native
  ERC/DRC run, the project's contract, the board's schematic) are left to
  `run_quality_gate`. A file makePCB cannot read (a non-finite DRC rule, say) fails the
  review with `DocumentError` instead of reading as clean.
- **Registered checks** in `CheckRegistry` for what makePCB does not judge: placement
  boxes, metadata, BOM identity, assembly, testability, stackup and thermal metadata, and
  the advanced checks. Each returns deterministic `Finding` objects and metrics; a wholly
  unavailable check returns a structured skip reason.

`FindingStore` persists a report keyed by document SHA.

Every write preview runs the registered checks and three makePCB gates before and after
the write, and refuses a write that adds errors: an open net (`PCB-UNROUTED`), a short or a
clearance between different nets (`PCB-CLEARANCE`), or two schematic nets in contact
(`SCH-CONTACT`). The other gates judge a finished stage, not a single step: a first thin
trace or a first wire drawn before its pins is not refused.

## NetClass clearance resolution

The shared resolver reads per-layer `DRC/LayClearances/LayClearance.TraceToTrace`
board defaults and the `Clearance` value under each affected
`NetClasses/NetClass/LayProperties/LayProperty`. For every route, it applies the
monotonic precedence:

```text
required = max(board default, every affected NetClass rule)
effective = max(required, explicit requested clearance)
```

An explicit value can increase the effective clearance but cannot lower a
mandatory rule. A missing NetClass assignment falls back to the board default.
An unknown class reference fails closed for routing with `unknown_net_class`. A
missing rule with no explicit value also fails closed rather than guessing.

This resolver is used by `route_connection`, `route_net`, `route_connections`,
differential-pair routing, congestion ordering and route plans. Affected results
contain `requested_clearance_mm`, `required_clearance_mm`, `effective_clearance_mm`,
`clearance_sources`, `netclass_rules_applied`, `netclass_rules_ignored`, and
`clearance_rule_status`. The review's clearance verdict is makePCB's `PCB-CLEARANCE`,
measured against the document's own DRC values.

## Coverage Status

The table below is a representative release-review matrix, not a fabrication-house
capability table.

- **Implemented** means the named check covers the stated, narrow scope using
  exported XML and, where applicable, the document's own DRC rule. It does not mean that
  a fabrication process has accepted the result.
- **Partial** means the code uses a narrower structural check, an approximation, or only
  the geometry present in the export. The limitation in the last column is part of the
  result contract.
- **Missing** means there is no check. A report with no finding must not be
  interpreted as a pass for that category.

| Release-review category | Status | Check | Exact boundary and disclosure |
| --- | --- | --- | --- |
| Minimum trace width, drill and annular ring | Implemented | `makepcb.PCB-FAB`, `pcb.min_trace_width`, `pcb.via_drill_annular_ring` | Against the document's `DRC/LaySizes`; no fabrication-house limit is substituted. |
| Current-carrying trace width | Implemented | `makepcb.PCB-WIDTH` | IPC-2221 against the currents of the project's rules file, else a house default for supply nets. |
| Copper clearance between nets | Implemented | `makepcb.PCB-CLEARANCE` | Traces and vias against traces, vias and pads of other nets and the outline, with the document's per-pair DRC values. Pad to pad is the footprint's own geometry. |
| Trace-to-board clearance | Partial | `makepcb.PCB-CLEARANCE`, `pcb.trace_board_edge` | Straight trace segments against the exported polygon outline. |
| Component crossing the board outline | Partial | `pcb.component_edge` | Conservative component/test-point bounding-box containment. |
| Same-side component overlap | Partial | `pcb.component_overlap` | Conservative bounding boxes, not body, courtyard, height or keepout geometry. |
| Routed connectivity and opens | Implemented | `makepcb.PCB-UNROUTED`, `pcb.degenerate_trace_path` | Pads joined by traces, vias and the poured copper the file holds; ratlines left over pads a pour joins are not counted. |
| Layer changes | Implemented | `makepcb.PCB-VIAS` | A trace changes layer only at a via. |
| GND pours and stitching | Implemented | `makepcb.PCB-POUR`, `makepcb.PCB-STITCH` | Poured GND on both outer layers, thermals on through-hole pads, stitching density and reach. |
| Pour refill, cutouts and islands | Partial | `makepcb.PCB-UNROUTED` | Reads the fill the file holds; DipTrace's own refill and DRC are judged by `run_quality_gate` with a native run. |
| Silkscreen | Implemented | `makepcb.PCB-SILK` (REMARK) | Texts and strokes against pads, vias, holes, each other and the outline; mirrored or upside-down text. |
| Differential-pair geometry | Partial | `makepcb.PCB-DIFFPAIR`, `pcb.differential_pair_rules` | Lengths, layers and parallel projections of exported straight segments; not a field solution. |
| Non-via holes, slots, NPTH, solder mask, paste | Missing | none | Not evaluated. |
| Physical stackup completeness | Partial | `pcb.stackup_completeness` | Missing exported physical fields; not a fabricator stackup. |
| Test-point presence | Partial | `pcb.testpoint_coverage` | Explicit standalone test points on eligible nets. |
| BOM identity | Partial | `pcb.bom_identity` | Manufacturer/MPN metadata, honouring explicit DNP. |
| Embedded footprint availability | Partial | `pcb.assembly_geometry` | A referenced pattern is present in the embedded cache. |
| Thermal implementation | Partial | `pcb.thermal_metadata` | Explicit power/thermal metadata only. |
| Board against its schematic | Implemented in `run_quality_gate` | makePCB `PCB-NETLIST` | Needs the schematic; not part of an offline review of one file. |

## Schematic Coverage

The makePCB schematic gates judge nets and pins that go nowhere and duplicate RefDes
(`SCH-NET`), inputs without a source and outputs against each other (`SCH-DRIVE`),
footprints and pin-to-pad maps (`SCH-PADS`), wires as DipTrace keeps them
(`SCH-WIRE-FORM`) and conductors of different nets in contact (`SCH-CONTACT`); these are
errors. Crossings, clearance to foreign nets, text collisions, label ownership, power
symbol direction, local wiring and the page are REMARK gates and become warnings. The
registry adds empty part values (`schematic.missing_value`), metadata, BOM identity and
electrical pin-type conflicts where the export carries pin types.

`run_review(profile=...)` aggregates checks by category: `drc_basic`, `erc_basic`,
`board_review`, `schematic_review`, and manufacturing, assembly, testability, BOM, and
thermal profiles. `schematic_readability` runs makePCB's gates on how the drawing reads,
on every sheet; `sheets=[0, 2]` (1–256 unique zero-based sheet indices) keeps the
findings of the named sheets only, and the report says the coverage is scoped. This is
not native ERC and not a visual PASS: native page-fit inspection is still required.

## Finding Contract

A finding contains ID, check, category, severity, confidence, explanation, object and net
references, layer, location, bounding box, measured and required values, delta, rule
source, structured rule sources, requested/required/effective clearance values where
applicable, suggested actions, and suppression state. A makePCB finding names its objects
by RefDes and net name in the explanation, its sheet or layer in `layer`, and carries the
measured value and the limit. A report contains metrics, assumptions, skipped checks,
report-level `skipped_reasons`, completeness, and a resource URI. `completeness` is the
fraction of selected checks that did not return a whole-check skip; it is not
manufacturing completeness.

## Heuristic Analyses

- Return-path analysis uses adjacent stackup layers, pour boundaries, and return-via proximity.
- Plane continuity does not treat a pour boundary as authoritative refilled copper.
- BOM and design comparison documents assumptions about pin indices and pad identity.
- Thermal checks are skipped when explicit power metadata is unavailable.

Every consumer must inspect `skipped_checks`, per-check metrics, and the missing rows
above; finding count alone is not a completeness signal. Offline review does not replace
DipTrace DRC/ERC, manufacturing-output review, or fabrication/assembly-house checks.
