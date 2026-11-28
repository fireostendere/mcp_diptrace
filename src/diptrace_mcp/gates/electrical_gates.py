"""Gates on what the schematic says electrically. A finding here can stop the circuit.

They read the netlist, the pin types and the footprints the file carries, never the
drawing. SCH-RULES checks the project's own contract: what the data sheets demand of
this design, written down once and then held on every run.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from .model import Finding, GateResult, not_run
from .schematic_reader import Part, Pin, Schematic

# SCH-DRIVE: pin types that cannot put a level on a net by themselves.
LISTENERS = frozenset({"Input"})
# Two of these on one net drive against each other.
PUSH_PULL = frozenset({"Output"})
# SCH-PADS: a pad ring is judged only when the polygon through its numbered pads covers this
# share of their bounding box; a single row or a zigzag header encloses nothing.
MIN_RING_SHARE = 0.2


def _where(pin: Pin) -> str:
    return f"sheet {pin.part.sheet}"


def _real_pins(sch: Schematic) -> dict[str, list[Pin]]:
    """Net name -> pins of real parts on it; a net port is a name, not a load."""
    pins: dict[str, list[Pin]] = defaultdict(list)
    for part in sch.parts.values():
        if part.port:
            continue
        for pin in part.pins:
            if pin.net:
                pins[pin.net].append(pin)
    return pins


def net(sch: Schematic) -> GateResult:
    gate = GateResult("SCH-NET", "every pin is on a net that goes somewhere, or is marked "
                      "not connected")
    on_net = _real_pins(sch)
    listed = {(part, index): item.name for item in sch.nets for part, index in item.pins}
    checked = 0
    for part in sch.parts.values():
        for pin in part.pins:
            checked += 1
            if listed.get((part.id, pin.index)) != pin.net:
                gate.add(Finding(_where(pin), (pin.label,),
                                 f"the part says net {pin.net!r}, the net list says "
                                 f"{listed.get((part.id, pin.index))!r}", at=pin.tip))
            if part.port:
                continue
            if pin.net is None and not pin.not_connected:
                gate.add(Finding(_where(pin), (pin.label, pin.name),
                                 "pin is on no net and is not marked not connected",
                                 at=pin.tip))
            if pin.net is not None and pin.not_connected:
                gate.add(Finding(_where(pin), (pin.label, pin.net),
                                 "pin is marked not connected but is on a net", at=pin.tip))
    for item in sch.nets:
        pins = on_net.get(item.name, [])
        ports = [sch.parts[p] for p, _ in item.pins if p in sch.parts and sch.parts[p].port]
        if len(pins) == 1:
            gate.add(Finding(_where(pins[0]), (item.name, pins[0].label),
                             "net reaches one pin only: nothing is connected to it",
                             at=pins[0].tip))
        elif not pins and ports:
            gate.add(Finding(f"sheet {ports[0].sheet}", (item.name, ports[0].refdes),
                             "net has ports but no pin of any part", at=ports[0].at))
    gate.numbers.update(pins=checked, nets=len(sch.nets),
                        not_connected_pins=sum(p.not_connected for part in sch.parts.values()
                                               for p in part.pins))
    return gate.close()


def drive(sch: Schematic) -> GateResult:
    gate = GateResult("SCH-DRIVE", "inputs have a source and outputs do not drive each other",
                      limits={"listeners": sorted(LISTENERS), "push_pull": sorted(PUSH_PULL)})
    typed = 0
    for name, pins in sorted(_real_pins(sch).items()):
        kinds = [pin.kind for pin in pins]
        typed += sum(bool(kind) for kind in kinds)
        if len(pins) > 1 and all(kind in LISTENERS for kind in kinds):
            gate.add(Finding(_where(pins[0]), (name, *sorted(p.label for p in pins)[:6]),
                             "only inputs on this net: nothing sets its level",
                             at=pins[0].tip, measured=float(len(pins))))
        outputs = sorted(pin.label for pin in pins if pin.kind in PUSH_PULL)
        if len(outputs) > 1:
            gate.add(Finding(_where(pins[0]), (name, *outputs[:6]),
                             "more than one push-pull output on this net",
                             at=pins[0].tip, measured=float(len(outputs))))
    gate.numbers.update(typed_pins=typed)
    return gate.close()


def _rules_data(path: Path | None) -> dict[str, Any]:
    """The rules file as a dict; {} when there is none or it cannot be read (SCH-RULES says so)."""
    try:
        data = json.loads(path.read_text(encoding="utf-8")) if path is not None else {}
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _clockwise(places: dict[str, tuple[float, float]]) -> bool | None:
    """Do the pads run clockwise in number order, Y up? None when they enclose no area.

    DipTrace's own footprints run counter-clockwise (17 of 17 with three or more pads in
    its exported "IC Logic Comparators" library, 5.3.0.3). A clockwise one is the mirror
    image of its package: drawn with Y down, as most other tools have it.
    """
    ring = [point for _, point in sorted((int(number), point) for number, point in places.items()
                                         if number.isdigit())]
    if len(ring) < 3:
        return None
    turned = ring[1:] + ring[:1]
    area = sum(a[0] * b[1] - b[0] * a[1] for a, b in zip(ring, turned, strict=True)) / 2
    xs, ys = [p[0] for p in ring], [p[1] for p in ring]
    box = (max(xs) - min(xs)) * (max(ys) - min(ys))
    return None if box <= 0 or abs(area) < MIN_RING_SHARE * box else area < 0


def pads(sch: Schematic, rules_file: Path | None = None) -> GateResult:
    """``no_footprint`` in the rules file names the parts kept on the schematic only,
    ``clockwise_footprints`` the footprints whose data sheet numbers the pads clockwise."""
    gate = GateResult("SCH-PADS", "every part has a footprint, every pin its own pad, and no "
                      "footprint is a mirror image", limits={"min_ring_share": MIN_RING_SHARE})
    data = _rules_data(rules_file)
    drawn_only = {str(name) for name in data.get("no_footprint") or []}
    by_design = {str(name) for name in data.get("clockwise_footprints") or []}
    mirrored: dict[str, list[str]] = defaultdict(list)
    for name in sorted(drawn_only - {part.refdes for part in sch.parts.values()}):
        gate.add(Finding("rules", (name,), "no_footprint names a part the schematic does not have"))
    by_refdes: dict[str, list[Part]] = defaultdict(list)
    for part in sch.parts.values():
        if not part.port and part.pins:
            by_refdes[part.refdes].append(part)
    for refdes, sections in sorted(by_refdes.items()):
        first = sections[0]
        where = f"sheet {first.sheet}"
        # DipTrace names the footprint on one section of a multi-section component.
        pattern = next((sch.patterns[part.pattern] for part in sections
                        if part.pattern in sch.patterns), None)
        if (pattern is None or not pattern[1]) and refdes in drawn_only:
            continue
        if pattern is None or not pattern[1]:
            gate.add(Finding(where, (refdes, pattern[0] if pattern else "no footprint"),
                             "part has no footprint with pads: it cannot go on a board",
                             at=first.at))
            continue
        name, pad_numbers = pattern
        style = next(part.pattern for part in sections if part.pattern in sch.patterns)
        if name not in by_design and _clockwise(sch.pad_places.get(style, {})):
            mirrored[name].append(refdes)
        on_pad: dict[str, list[Pin]] = defaultdict(list)
        for part in sections:
            for pin in part.pins:
                if pin.pad not in pad_numbers:
                    gate.add(Finding(_where(pin), (pin.label, pin.name, name),
                                     f"pin points at pad Id {pin.pad!r}, which the footprint "
                                     "does not have", at=pin.tip))
                else:
                    on_pad[pin.pad].append(pin)
        for pad, pins in sorted(on_pad.items()):
            nets = {pin.net for pin in pins}
            if len(nets) > 1:
                gate.add(Finding(_where(pins[0]),
                                 (refdes, f"pad {pad_numbers[pad]}", *sorted(str(n) for n in nets)),
                                 "one pad carries pins of different nets: a short on the board",
                                 at=pins[0].tip))
        placed = sum(len(part.pins) for part in sections)
        loose = sorted((number for pad, number in pad_numbers.items() if pad not in on_pad),
                       key=lambda n: (len(n), n))
        if loose and placed >= first.library_pin_count:
            gate.add(Finding(where, (refdes, name, *(f"pad {n}" for n in loose[:8])),
                             f"{len(loose)} pad(s) of the footprint have no pin: they can "
                             "never be connected", at=first.at, measured=float(len(loose))))
        elif placed < first.library_pin_count:
            gate.add(Finding(where, (refdes,),
                             f"{first.library_pin_count - placed} pin(s) of the component "
                             "are in sections that are not placed", at=first.at,
                             measured=float(first.library_pin_count - placed)))
    for name, users in sorted(mirrored.items()):
        gate.add(Finding("library", (name, *users[:8]),
                         "pads are numbered clockwise: the footprint is the mirror image of "
                         "the package, every part on it would be soldered with its two "
                         "sides exchanged", measured=float(len(users))))
    judged = sum(_clockwise(places) is not None for places in sch.pad_places.values())
    gate.numbers.update(parts=len(by_refdes), footprints=len(sch.patterns),
                        footprints_judged_for_handedness=judged,
                        schematic_only_by_decision=sorted(drawn_only),
                        clockwise_by_data_sheet=sorted(by_design))
    return gate.close()


def _norm(value: str) -> str:
    """'5.1 kΩ', '5k1', '5.1K' and '5.1k' are the same value; so are '100n' and '100nF'."""
    text = value.strip().lower().replace(" ", "").replace("ω", "").replace("ohm", "")
    text = re.sub(r"^(\d+)([rkmunp])(\d+)$", r"\1.\3\2", text)  # 5k1 -> 5.1k
    return re.sub(r"(f|h|r)$", "", text) if re.search(r"\d", text) else text


def _same_value(wanted: str, value: str) -> bool:
    """A rule names a value whole ("10uF / 10V") or by its first word ("10uF", of "18pF C0G")."""
    return _norm(wanted) in (_norm(value), _norm(re.split(r"[/,;\s]", value.strip())[0]))


def _find_pin(sch: Schematic, name: str) -> list[Pin]:
    refdes, _, wanted = name.partition(".")
    return [pin for part in sch.parts.values() if part.refdes == refdes
            for pin in part.pins if wanted in (pin.number, pin.name)]


def rules(sch: Schematic, path: Path | None) -> GateResult:
    """The project's contract, the ``schematic`` list of the rules file. Each entry is one of

    {"pin": "U8.15", "net": "GND", "why": "..."}          pin by pad number or pin name
    {"pin": "U1.4", "net": null, "why": "..."}            must be marked not connected
    {"between": ["CC1", "GND"], "value": "5.1k", "min": 1, "max": 1, "why": "..."}
                                                          two-pin parts joining two nets
    {"part": "U15", "value": "TLV803EA29DBZR", "why": "..."}   the part that has to be fitted
    """
    title = "the project's electrical contract holds"
    if path is None:
        return not_run("SCH-RULES", title, "no rules file: the contract of this design "
                       "(pins on their nets, parts between nets) was not checked")
    gate = GateResult("SCH-RULES", title)
    try:
        entries = json.loads(path.read_text(encoding="utf-8")).get("schematic")
    except (OSError, ValueError, AttributeError) as error:
        gate.add(Finding("rules", (str(path),), f"rules file cannot be used: {error}"))
        return gate.close()
    if not isinstance(entries, list) or not entries:
        return not_run("SCH-RULES", title, f"{path.name} has no 'schematic' list")
    on_net = _real_pins(sch)
    for number, entry in enumerate(entries):
        why = str(entry.get("why") or "")
        if "pin" in entry:
            found = _find_pin(sch, str(entry["pin"]))
            if not found:
                gate.add(Finding("rules", (str(entry["pin"]),),
                                 f"rule {number}: no such pin in the schematic. {why}"))
            for pin in found:
                wanted = entry.get("net")
                good = pin.not_connected and pin.net is None if wanted is None \
                    else pin.net == wanted
                if not good:
                    gate.add(Finding(_where(pin), (pin.label, pin.name),
                                     f"is on {pin.net or 'no net'}, the contract says "
                                     f"{wanted or 'not connected'}. {why}", at=pin.tip))
        elif "between" in entry:
            a, b = entry["between"]
            for name in (a, b):
                if name not in on_net:
                    gate.add(Finding("rules", (name,), f"rule {number}: no such net. {why}"))
            value = entry.get("value")
            other = {id(pin.part): pin for pin in on_net.get(b, [])}
            parts = sorted({pin.part.refdes for pin in on_net.get(a, [])
                            if id(pin.part) in other and len(pin.part.pins) == 2
                            and (value is None or _same_value(str(value), pin.part.value))})
            low, high = entry.get("min", 1), entry.get("max")
            if len(parts) < low or (high is not None and len(parts) > high):
                span: Any = f"at least {low}" if high is None else f"{low} to {high}"
                gate.add(Finding("rules", (a, b, *parts[:6]),
                                 f"{len(parts)} part(s) {value or ''} between these nets, the "
                                 f"contract says {span}. {why}".replace("  ", " "),
                                 measured=float(len(parts)), limit=float(low)))
        elif "part" in entry:
            found_parts = [p for p in sch.parts.values() if p.refdes == entry["part"]]
            if not found_parts:
                gate.add(Finding("rules", (str(entry["part"]),),
                                 f"rule {number}: no such part in the schematic. {why}"))
            for part in found_parts[:1]:
                if not _same_value(str(entry.get("value", "")), part.value):
                    gate.add(Finding(f"sheet {part.sheet}", (part.refdes, part.value),
                                     f"the contract says {entry.get('value')}. {why}",
                                     at=part.at))
        else:
            gate.add(Finding("rules", (f"rule {number}",),
                             "neither 'pin' nor 'between' nor 'part'"))
    gate.numbers.update(rules=len(entries), rules_file=str(path))
    return gate.close()


def run_electrical_gates(sch: Schematic, rules_file: Path | None = None) -> list[GateResult]:
    return [net(sch), drive(sch), pads(sch, rules_file), rules(sch, rules_file)]
