from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Any, Literal

from pydantic import Field, model_validator

from .domain import StrictModel
from .errors import AmbiguousSelectorError, DocumentError, EditError, ObjectNotFoundError
from .numeric_inputs import xml_integer, xml_number_mm
from .operations import SyncSchematicToPcbOperation
from .pin_mapping import schematic_pin_pad_numbers
from .xml_document import DipTraceDocument

_MM_FIELD_DESCRIPTION = "Distance in millimetres."


class PinPadAssignment(StrictModel):
    part_id: str = Field(min_length=1, max_length=512)
    pin: int = Field(ge=0, le=100_000)
    pad_number: str = Field(min_length=1, max_length=256)


class ComponentSyncMapping(StrictModel):
    refdes: str = Field(min_length=1, max_length=256)
    pattern_style: str | None = Field(default=None, min_length=1, max_length=1_000)
    pad_numbers: list[str] = Field(default_factory=list, max_length=10_000)
    pin_map: list[PinPadAssignment] = Field(default_factory=list, max_length=100_000)
    x: float | None = Field(default=None, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION)
    y: float | None = Field(default=None, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION)
    side: Literal["Top", "Bottom"] = "Top"

    @model_validator(mode="after")
    def validate_mapping(self) -> ComponentSyncMapping:
        numbers = [item.strip() for item in self.pad_numbers]
        if any(not item for item in numbers):
            raise ValueError("pad_numbers cannot contain empty values")
        if len({item.casefold() for item in numbers}) != len(numbers):
            raise ValueError("pad_numbers must be unique")
        keys = [(item.part_id, item.pin) for item in self.pin_map]
        if len(set(keys)) != len(keys):
            raise ValueError("pin_map contains duplicate part/pin assignments")
        return self


class SyncPlacement(StrictModel):
    origin_x: float | None = Field(
        default=None, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION
    )
    origin_y: float | None = Field(
        default=None, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION
    )
    pitch_x: float = Field(
        default=10.0, gt=0.0, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION
    )
    pitch_y: float = Field(
        default=10.0, gt=0.0, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION
    )
    columns: int = Field(default=8, ge=1, le=1_000)


@dataclass(slots=True)
class SyncPlan:
    operation: SyncSchematicToPcbOperation
    warnings: list[str]
    limitations: list[str]


def _text(element: ET.Element, child: str) -> str:
    return (element.findtext(child) or "").strip()


def _additional_fields(element: ET.Element) -> dict[str, str]:
    result: dict[str, str] = {}
    for field in element.findall("./AddFields/AddField"):
        name = _text(field, "Name")
        if name:
            result[name] = _text(field, "Text")
    return result


def _pattern_elements(document: DipTraceDocument) -> list[ET.Element]:
    if document.source_type == "DipTrace-PatternLibrary":
        return document.root.findall("./Patterns/Pattern")
    return document.root.findall(".//Library[@Type='DipTrace-PatternLibrary']/Patterns/Pattern")


def _pad_style_elements(document: DipTraceDocument) -> list[ET.Element]:
    if document.source_type == "DipTrace-PatternLibrary":
        return document.root.findall("./PadStyles/PadStyle")
    return document.root.findall(".//Library[@Type='DipTrace-PatternLibrary']/PadStyles/PadStyle")


def _pattern_style(pattern: ET.Element) -> str:
    return (pattern.get("PatternStyle") or pattern.get("Style") or "").strip()


def _pattern_pad_numbers(pattern: ET.Element) -> list[str]:
    result: list[str] = []
    for index, pad in enumerate(pattern.findall("./Pads/Pad")):
        number = (pad.get("Number") or pad.findtext("./Number") or pad.get("Id") or "").strip()
        result.append(number or str(index + 1))
    return result


def _referenced_pad_styles(pattern: ET.Element) -> set[str]:
    result: set[str] = set()
    default = pattern.find("./DefPad")
    if default is not None and default.get("Style"):
        result.add(str(default.get("Style")))
    for pad in pattern.findall("./Pads/Pad"):
        if pad.get("Style"):
            result.add(str(pad.get("Style")))
    return result


def _existing_components(pcb: DipTraceDocument) -> dict[str, ET.Element]:
    result: dict[str, ET.Element] = {}
    for component in pcb.container.findall("./Components/Component"):
        refdes = _text(component, "RefDes")
        key = refdes.casefold()
        if not key:
            continue
        if key in result:
            raise AmbiguousSelectorError(f"PCB contains duplicate RefDes: {refdes}")
        result[key] = component
    return result


def _board_origin(pcb: DipTraceDocument, placement: SyncPlacement) -> tuple[float, float]:
    points = pcb.container.findall("./BoardOutline/Points/Point")
    xs = [xml_number_mm(pcb, item, "X") for item in points]
    ys = [xml_number_mm(pcb, item, "Y") for item in points]
    default_x = min(xs) + 5.0 if xs else 5.0
    default_y = min(ys) + 5.0 if ys else 5.0
    return (
        placement.origin_x if placement.origin_x is not None else default_x,
        placement.origin_y if placement.origin_y is not None else default_y,
    )


def _board_bounds(pcb: DipTraceDocument) -> tuple[float, float, float, float] | None:
    points = pcb.container.findall("./BoardOutline/Points/Point")
    if not points:
        return None
    xs = [xml_number_mm(pcb, item, "X") for item in points]
    ys = [xml_number_mm(pcb, item, "Y") for item in points]
    return min(xs), min(ys), max(xs), max(ys)


def _library_part_types(schematic: DipTraceDocument) -> dict[tuple[str, str], ET.Element]:
    return {
        (component.get("ComponentStyle", ""), part.get("Id", "")): part
        for component in schematic.root.findall("./Library/Components/Component")
        for part in component.findall("./Part")
    }


def _part_ids_of_type(schematic: DipTraceDocument, types: set[str]) -> set[str]:
    library = _library_part_types(schematic)
    found: set[str] = set()
    for part in schematic.container.findall("./Components/Part"):
        lib = library.get((part.get("ComponentStyle", ""), part.get("ComponentPart", "")))
        if lib is not None and lib.get("PartType") in types:
            found.add(part.get("Id", ""))
    return found


def _net_port_part_ids(schematic: DipTraceDocument) -> set[str]:
    """Ids of schematic parts whose embedded library part is a native Net Port."""
    return _part_ids_of_type(schematic, {"Net Port", "2"})


def _hierarchy_part_ids(schematic: DipTraceDocument) -> set[str]:
    """Ids of hierarchy blocks and of their connectors: drawing objects, never footprints."""
    return _part_ids_of_type(schematic, {"Hierarchy Block", "Hierarchy Connector"})


def _hierarchy_net_roots(schematic: DipTraceDocument) -> dict[str, str]:
    """Net id -> the id of the net it is one circuit with through hierarchy blocks.

    A block's pin and its connector in the block's sheet are one net, whatever each side
    calls it. DipTrace links them by the library pin's PadId, the connector part's Id;
    without that, by the connector's name in the block's sheet (the library part's Int1).
    The net outside the block gives the joined net its name.
    """
    library = _library_part_types(schematic)
    parts = schematic.container.findall("./Components/Part")

    def lib_of(part: ET.Element) -> ET.Element | None:
        return library.get((part.get("ComponentStyle", ""), part.get("ComponentPart", "")))

    def first_net(part: ET.Element) -> str:
        pin = part.find("./Pins/Pin")
        return (pin.get("NetId") or "") if pin is not None else ""

    connector_by_id: dict[str, ET.Element] = {}
    connectors_by_name: dict[tuple[str, str], list[ET.Element]] = {}
    for part in parts:
        lib = lib_of(part)
        if lib is not None and lib.get("PartType") == "Hierarchy Connector":
            connector_by_id[part.get("Id", "")] = part
            connectors_by_name.setdefault(
                (part.get("Sheet") or "0", _text(part, "Name")), []
            ).append(part)

    same: dict[str, str] = {}

    def root(net: str) -> str:
        while same.get(net, net) != net:
            net = same[net]
        return net

    for part in parts:
        lib = lib_of(part)
        if lib is None or lib.get("PartType") != "Hierarchy Block":
            continue
        lib_pins = lib.findall("./Pins/Pin")
        for index, pin in enumerate(part.findall("./Pins/Pin")):
            outer = pin.get("NetId") or ""
            if not outer or index >= len(lib_pins):
                continue
            linked = connector_by_id.get(lib_pins[index].get("PadId") or "")
            inner_parts = (
                [linked]
                if linked is not None
                else connectors_by_name.get(
                    (lib.get("Int1") or "", _text(lib_pins[index], "Name")), []
                )
            )
            for inner_part in inner_parts:
                inner = first_net(inner_part)
                if inner and root(inner) != root(outer):
                    same[root(inner)] = root(outer)
    return {net: root(net) for net in list(same)}


def _inferred_pattern(part: ET.Element) -> str | None:
    attached_pattern = part.find("./Pattern")
    candidates = [
        part.get("PatternStyle"),
        attached_pattern.get("Style") if attached_pattern is not None else None,
    ]
    fields = {key.casefold(): value for key, value in _additional_fields(part).items()}
    candidates.extend(
        fields.get(key) for key in ("patternstyle", "pattern", "footprint", "package")
    )
    for candidate in candidates:
        if candidate and candidate.strip():
            return candidate.strip()
    return None


def _name_nets_by_board_pads(
    pcb: DipTraceDocument,
    nets: list[dict[str, Any]],
    patterns: dict[str, tuple[DipTraceDocument, ET.Element]],
    drawn: set[tuple[str, str]],
) -> None:
    """Give each schematic net the name of the board net it shares the most pads with.

    A pad the symbol has no pin for (the far pad of a flow-through protection array, which
    the part joins to the near one inside itself) stays on the net when the same part has a
    drawn pin there: the trace through it is the net's copper.

    The board's net names come from an older schematic revision: a net that was renamed,
    or took an automatic "Net N", is still the same copper. Matching is one to one, the
    largest overlap first. A schematic net left without a board net must not land on a
    foreign board net by name, so a taken name gets a suffix.
    """
    number_by_style: dict[str, dict[str, str]] = {}
    pad_of: dict[tuple[str, str], tuple[str, str]] = {}
    spelled: dict[tuple[str, str], tuple[str, str]] = {}
    # DipTrace lists a pad joined inside the part (InternalConnection) on the pad only
    by_net_id: dict[str, set[tuple[str, str]]] = {}
    for component in pcb.container.findall("./Components/Component"):
        refdes = _text(component, "RefDes").casefold()
        style = (component.get("PatternStyle") or "").casefold()
        if style not in number_by_style:
            entry = patterns.get(style)
            number_by_style[style] = (
                {
                    (pad.get("Id") or ""): (pad.findtext("./Number") or "").strip()
                    for pad in entry[1].findall("./Pads/Pad")
                }
                if entry is not None and entry[0] is pcb
                else {}
            )
        for pad in component.findall("./Pads/Pad"):
            pad_id = pad.get("Id") or ""
            number = pad.get("Number") or number_by_style[style].get(pad_id) or pad_id
            key = (refdes, number.rstrip("@").casefold())
            pad_of[(component.get("Id", ""), pad_id)] = key
            spelled[key] = (_text(component, "RefDes"), number)
            if pad.get("NetId"):
                by_net_id.setdefault(pad.get("NetId", ""), set()).add(key)
    board: dict[str, set[tuple[str, str]]] = {}
    for net in pcb.container.findall("./Nets/Net"):
        name = _text(net, "Name")
        if name:
            board[name] = {
                pad_of[key]
                for item in net.findall("./Pads/Item")
                if (key := (item.get("Comp", ""), item.get("Pad", ""))) in pad_of
            } | by_net_id.get(net.get("Id", ""), set())
    wanted = [
        {(item["refdes"].casefold(), item["pad_number"].casefold()) for item in net["endpoints"]}
        for net in nets
    ]
    pairs = sorted(
        (
            (len(pads & wanted[index]), -len(pads ^ wanted[index]), name, index)
            for name, pads in board.items()
            for index in range(len(nets))
            if pads & wanted[index]
        ),
        reverse=True,
    )
    taken: dict[str, int] = {}
    named: dict[int, str] = {}
    for _shared, _odd, name, index in pairs:
        if name not in taken and index not in named:
            taken[name] = index
            named[index] = name
    board_names = {name.casefold() for name in board}
    used = {name.casefold() for name in named.values()}
    for index, spec in enumerate(nets):
        if index in named:
            spec["name"] = named[index]
            parts_here = {refdes for refdes, _ in wanted[index]}
            spec["endpoints"].extend(
                {"refdes": spelled[pad][0], "pad_number": spelled[pad][1]}
                for pad in sorted(board[named[index]] - wanted[index])
                if pad not in drawn and pad[0] in parts_here
            )
            continue
        name = spec["name"]
        while name.casefold() in board_names or name.casefold() in used:
            name += "_S"
        spec["name"] = name
        used.add(name.casefold())


def build_sync_plan(
    schematic: DipTraceDocument,
    pcb: DipTraceDocument,
    *,
    mappings: list[ComponentSyncMapping] | None = None,
    placement: SyncPlacement | None = None,
    pattern_documents: list[DipTraceDocument] | None = None,
    update_existing_properties: bool = True,
    create_ratlines: bool = True,
    allow_reconnect: bool = False,
    reconciliation_mode: Literal["additive", "exact"] = "additive",
    allow_locked_reconciliation: bool = False,
    keep_routing: bool = False,
) -> SyncPlan:
    if schematic.kind != "schematic" or pcb.kind != "pcb":
        raise DocumentError("sync_schematic_to_pcb requires schematic and PCB documents")
    placement = placement or SyncPlacement()
    mapping_by_refdes: dict[str, ComponentSyncMapping] = {}
    for provided_mapping in mappings or []:
        key = provided_mapping.refdes.casefold()
        if key in mapping_by_refdes:
            raise AmbiguousSelectorError(f"Duplicate component mapping: {provided_mapping.refdes}")
        mapping_by_refdes[key] = provided_mapping

    hierarchy_ids = _hierarchy_part_ids(schematic)
    net_roots = _hierarchy_net_roots(schematic)
    # Blocks and their connectors carry connectivity like Net Ports and get no footprint.
    net_port_ids = _net_port_part_ids(schematic) | hierarchy_ids
    net_port_refdes: set[str] = set()
    parts_by_refdes: dict[str, list[ET.Element]] = {}
    parts_by_id: dict[str, ET.Element] = {}
    for part in schematic.container.findall("./Components/Part"):
        part_id = part.get("Id", "")
        if not part_id or part_id in parts_by_id:
            raise EditError(f"Schematic part has missing or duplicate Id: {part_id!r}")
        parts_by_id[part_id] = part
        refdes = _text(part, "RefDes")
        if part_id in net_port_ids:
            # Net Ports carry connectivity on the sheet and never get a footprint.
            net_port_refdes.add(refdes.casefold())
            continue
        if not refdes:
            raise EditError("Every synchronized schematic part requires a RefDes")
        parts_by_refdes.setdefault(refdes.casefold(), []).append(part)
    if not parts_by_refdes:
        raise ObjectNotFoundError("Schematic contains no parts to synchronize")
    mapped_net_ports = sorted(set(mapping_by_refdes) & net_port_refdes)
    if mapped_net_ports:
        raise EditError(
            "Net Port parts are not physical components and cannot be mapped to a pattern",
            details={"refdes": mapped_net_ports},
        )
    unknown_mappings = sorted(set(mapping_by_refdes) - set(parts_by_refdes))
    if unknown_mappings:
        raise ObjectNotFoundError(
            "Mappings reference schematic RefDes values that do not exist",
            details={"refdes": unknown_mappings},
        )

    existing = _existing_components(pcb)
    source_documents = [pcb, *(pattern_documents or [])]
    patterns: dict[str, tuple[DipTraceDocument, ET.Element]] = {}
    pad_styles: dict[str, tuple[DipTraceDocument, ET.Element]] = {}
    for document in source_documents:
        if document is not pcb and document.units != pcb.units:
            raise EditError(
                "Pattern-library units must match PCB units for lossless subtree copying",
                details={"pcb_units": pcb.units, "library_units": document.units},
            )
        for pattern in _pattern_elements(document):
            style = _pattern_style(pattern)
            if style:
                key = style.casefold()
                existing_pattern_entry = patterns.get(key)
                if (
                    existing_pattern_entry is not None
                    and existing_pattern_entry[0] is not pcb
                    and document is not pcb
                    and ET.tostring(existing_pattern_entry[1]) != ET.tostring(pattern)
                ):
                    raise AmbiguousSelectorError(
                        f"Conflicting pattern definitions found for {style}"
                    )
                patterns.setdefault(key, (document, pattern))
        for style_element in _pad_style_elements(document):
            name = (style_element.get("Name") or "").strip()
            if name:
                key = name.casefold()
                existing_pad_style_entry = pad_styles.get(key)
                if (
                    existing_pad_style_entry is not None
                    and existing_pad_style_entry[0] is not pcb
                    and document is not pcb
                    and ET.tostring(existing_pad_style_entry[1]) != ET.tostring(style_element)
                ):
                    raise AmbiguousSelectorError(
                        f"Conflicting pad-style definitions found for {name}"
                    )
                pad_styles.setdefault(key, (document, style_element))

    origin_x, origin_y = _board_origin(pcb, placement)
    board_bounds = _board_bounds(pcb)
    row_index = 0
    row_count = 0
    row_right = float("-inf")
    row_bottom = float("-inf")
    row_min_y = float("-inf")
    component_specs: list[dict[str, Any]] = []
    pin_to_pad: dict[tuple[str, int], tuple[str, str]] = {}
    cached_pin_map = schematic_pin_pad_numbers(schematic)
    library_parts = _library_part_types(schematic)
    copied_patterns: dict[str, str] = {}
    copied_pad_styles: dict[str, str] = {}
    warnings: list[str] = []

    for key in sorted(parts_by_refdes):
        parts = sorted(
            parts_by_refdes[key],
            key=lambda item: (
                xml_integer(schematic, item, "PartNumber"),
                item.get("Id", ""),
            ),
        )
        refdes = _text(parts[0], "RefDes")
        mapping = mapping_by_refdes.get(key)
        target = existing.get(key)
        pattern_style = (
            mapping.pattern_style
            if mapping is not None and mapping.pattern_style is not None
            else target.get("PatternStyle")
            if target is not None
            else _inferred_pattern(parts[0])
        )
        if not pattern_style:
            raise EditError(
                f"Pattern mapping is required for new PCB component {refdes}",
                details={"refdes": refdes, "hint": "supply component_mappings.pattern_style"},
            )
        pattern_entry = patterns.get(pattern_style.casefold())
        pattern_document, pattern_element = pattern_entry or (None, None)
        width = max(
            0.0,
            (
                xml_number_mm(pattern_document, pattern_element, "Width")
                if pattern_document is not None and pattern_element is not None
                else 0.0
            ),
        )
        height = max(
            0.0,
            (
                xml_number_mm(pattern_document, pattern_element, "Height")
                if pattern_document is not None and pattern_element is not None
                else 0.0
            ),
        )
        if not width or not height:
            warnings.append(
                f"{refdes}: pattern size is incomplete; initial placement uses a "
                "point-sized fallback for the missing dimension"
            )
        half_width = width / 2.0
        half_height = height / 2.0
        auto_x = (
            origin_x
            if row_count == 0
            else max(
                origin_x + row_count * placement.pitch_x,
                row_right + half_width,
            )
        )
        # An existing PCB component keeps its position and takes no auto-placement slot.
        has_explicit_position = target is not None or (
            mapping is not None and mapping.x is not None and mapping.y is not None
        )
        if board_bounds is not None and not has_explicit_position:
            min_x, min_y, max_x, max_y = board_bounds
            auto_x = max(auto_x, min_x + half_width)
            if row_count >= placement.columns or auto_x + half_width > max_x:
                row_index += 1
                row_count = 0
                auto_x = max(origin_x, min_x + half_width)
                row_min_y = row_bottom
            elif row_count == 0:
                row_min_y = min_y
            auto_y = max(
                origin_y + row_index * placement.pitch_y,
                row_min_y + half_height,
            )
            if auto_x + half_width > max_x or auto_y + half_height > max_y:
                raise EditError(
                    f"PCB outline has no room for component {refdes}",
                    details={"refdes": refdes, "board_bounds_mm": board_bounds},
                )
        else:
            auto_y = origin_y + row_index * placement.pitch_y
            if row_count >= placement.columns:
                row_index += 1
                row_count = 0
                auto_x = origin_x
                auto_y = origin_y + row_index * placement.pitch_y
        # ponytail: shelf packing uses the outline bounding box; run the existing
        # placement legalizer when polygonal-board containment matters.
        if target is None:
            row_right = auto_x + half_width
            row_bottom = max(row_bottom, auto_y + half_height)
            row_count += 1
        if mapping is not None and mapping.pad_numbers:
            pad_numbers = list(mapping.pad_numbers)
        elif target is not None:
            # A placed pad carries its Id; its number lives in the board's embedded pattern.
            number_by_id = (
                {
                    (pad.get("Id") or ""): (pad.findtext("./Number") or "").strip()
                    for pad in pattern_entry[1].findall("./Pads/Pad")
                }
                if pattern_entry is not None and pattern_entry[0] is pcb
                else {}
            )
            # Pads numbered "N@" are one terminal with one number: it is listed once.
            pad_numbers = list(
                dict.fromkeys(
                    (
                        pad.get("Number")
                        or number_by_id.get(pad.get("Id") or "")
                        or pad.get("Id")
                        or ""
                    )
                    .strip()
                    .rstrip("@")
                    for pad in target.findall("./Pads/Pad")
                )
            )
        elif pattern_entry is not None:
            pad_numbers = _pattern_pad_numbers(pattern_entry[1])
        else:
            raise EditError(
                f"Explicit pad numbers or an embedded pattern are required for {refdes}",
                details={"refdes": refdes},
            )
        if not pad_numbers:
            raise EditError(f"PCB component {refdes} has no pads")
        if len({item.casefold() for item in pad_numbers}) != len(pad_numbers):
            raise EditError(f"PCB component {refdes} has duplicate pad numbers")

        explicit_pin_map = {
            (item.part_id, item.pin): item.pad_number
            for item in (mapping.pin_map if mapping is not None else [])
        }
        if explicit_pin_map:
            for (part_id, pin_index), pad_number in explicit_pin_map.items():
                if part_id not in {part.get("Id", "") for part in parts}:
                    raise EditError(f"Pin map for {refdes} references foreign part {part_id}")
                pins = parts_by_id[part_id].findall("./Pins/Pin")
                if pin_index >= len(pins):
                    raise EditError(f"Pin map for {refdes} references missing pin {pin_index}")
                if pad_number.casefold() not in {item.casefold() for item in pad_numbers}:
                    raise EditError(f"Pin map for {refdes} references missing pad {pad_number}")
                pin_to_pad[(part_id, pin_index)] = (refdes, pad_number)
        else:
            # Pin indices are local to symbol sections. Never guess that pin N
            # corresponds to the Nth footprint pad, even for a single-part IC.
            for part in parts:
                section = library_parts.get(
                    (part.get("ComponentStyle", ""), part.get("ComponentPart", ""))
                )
                declared = section.findall("./Pins/Pin") if section is not None else []
                part_pins = part.findall("./Pins/Pin")
                for pin_index, _ in enumerate(part_pins):
                    pin_key = (part.get("Id", ""), pin_index)
                    number = cached_pin_map.get(pin_key)
                    if number is None and len(declared) == len(part_pins):
                        # No pattern is attached in the schematic: the symbol pin still
                        # declares its pad (<PadNumber>). It is taken only when the
                        # footprint has a pad of exactly that number (checked below).
                        number = (declared[pin_index].findtext("./PadNumber") or "").strip() or None
                    if number is not None and number in pad_numbers:
                        pin_to_pad[pin_key] = (refdes, number)

        fields: dict[str, str] = {}
        for part in parts:
            for field_name, field_value in _additional_fields(part).items():
                field_previous = fields.setdefault(field_name, field_value)
                if field_previous != field_value:
                    warnings.append(
                        f"{refdes}: field {field_name!r} differs between units; first value kept"
                    )
        if target is not None:
            x = xml_number_mm(pcb, target, "X")
            y = xml_number_mm(pcb, target, "Y")
            side = target.get("Side", "Top")
        else:
            x = mapping.x if mapping is not None and mapping.x is not None else auto_x
            y = mapping.y if mapping is not None and mapping.y is not None else auto_y
            side = mapping.side if mapping is not None else "Top"
        component_specs.append(
            {
                "refdes": refdes,
                "name": _text(parts[0], "Name"),
                "value": _text(parts[0], "Value"),
                "pattern_style": pattern_style,
                "x": x,
                "y": y,
                "side": side,
                "pad_numbers": pad_numbers,
                "fields": fields,
            }
        )

        target_has_pattern = patterns.get(pattern_style.casefold(), (None, None))[0] is pcb
        if target is None and not target_has_pattern and pattern_entry is not None:
            _, pattern = pattern_entry
            copied_patterns.setdefault(
                pattern_style.casefold(), ET.tostring(pattern, encoding="unicode")
            )
            for style_name in _referenced_pad_styles(pattern):
                style_entry = pad_styles.get(style_name.casefold())
                if style_entry is None:
                    raise EditError(
                        f"Pattern {pattern_style} references missing pad style {style_name}"
                    )
                if style_entry[0] is not pcb:
                    copied_pad_styles.setdefault(
                        style_name.casefold(),
                        ET.tostring(style_entry[1], encoding="unicode"),
                    )

    nets: list[dict[str, Any]] = []
    net_elements = schematic.container.findall("./Nets/Net")
    name_by_id = {net.get("Id", ""): _text(net, "Name") for net in net_elements}
    joined: dict[str, dict[str, Any]] = {}  # the joined net's name -> its entry in nets
    endpoint_owner: dict[tuple[str, str], str] = {}
    net_names: set[str] = set()
    net_ids: set[str] = set()
    for net in net_elements:
        name = _text(net, "Name")
        if not name:
            raise EditError("Every synchronized schematic net requires a name")
        net_id = net.get("Id", "")
        if name.casefold() in net_names or not net_id or net_id in net_ids:
            raise EditError("Synchronized nets require unique names and nonempty unique IDs")
        net_names.add(name.casefold())
        net_ids.add(net_id)
        # A net inside a hierarchy block goes out under the name of the net at the block's pin.
        name = name_by_id.get(net_roots.get(net_id, net_id)) or name
        endpoints: list[dict[str, str]] = []
        for item in net.findall("./Pins/Item"):
            part_id = item.get("Part", "")
            if part_id in net_port_ids:
                continue
            pin_text = item.get("Pin", "")
            if not pin_text.isascii() or not pin_text.isdecimal():
                raise EditError(f"Net {name} has an invalid pin index: {pin_text!r}")
            pin_key = (part_id, int(pin_text))
            endpoint = pin_to_pad.get(pin_key)
            if endpoint is None:
                endpoint_part = parts_by_id.get(part_id)
                refdes = _text(endpoint_part, "RefDes") if endpoint_part is not None else "?"
                raise EditError(
                    f"Pin-to-pad mapping is required for {refdes} part {part_id} pin {pin_text}",
                    details={"net": name, "part_id": part_id, "pin": int(pin_text)},
                )
            pin_element = parts_by_id[part_id].findall("./Pins/Pin")[int(pin_text)]
            if (
                pin_element.get("NetId", net_id) != net_id
                or pin_element.get("NotConnected") == "Y"
            ):
                raise EditError(
                    f"Schematic pin {part_id}:{pin_text} contradicts net membership or no-connect"
                )
            endpoint_key = (endpoint[0].casefold(), endpoint[1].casefold())
            previous_net = endpoint_owner.setdefault(endpoint_key, name)
            if previous_net.casefold() != name.casefold():
                raise EditError(
                    f"PCB endpoint {endpoint[0]}:{endpoint[1]} maps to multiple nets",
                    details={"nets": [previous_net, name]},
                )
            endpoints.append({"refdes": endpoint[0], "pad_number": endpoint[1]})
        if endpoints:
            unique = {
                (item["refdes"].casefold(), item["pad_number"].casefold()) for item in endpoints
            }
            if len(unique) != len(endpoints):
                raise EditError(f"Net {name} contains duplicate mapped PCB endpoints")
            entry = joined.get(name.casefold())
            if entry is None:
                entry = joined[name.casefold()] = {"name": name, "endpoints": []}
                nets.append(entry)
            entry["endpoints"].extend(endpoints)

    if keep_routing:
        _name_nets_by_board_pads(
            pcb,
            nets,
            patterns,
            {(refdes.casefold(), number.casefold()) for refdes, number in pin_to_pad.values()},
        )

    operation = SyncSchematicToPcbOperation.model_validate(
        {
            "schematic_sha256": schematic.sha256,
            "components": component_specs,
            "nets": nets,
            "pattern_xml": list(copied_patterns.values()),
            "pad_style_xml": list(copied_pad_styles.values()),
            "update_existing_properties": update_existing_properties,
            "create_ratlines": create_ratlines,
            "allow_reconnect": allow_reconnect,
            "reconciliation_mode": reconciliation_mode,
            "allow_locked_reconciliation": allow_locked_reconciliation,
            "keep_routing": keep_routing,
        }
    )
    if net_port_ids - hierarchy_ids:
        warnings.append(
            f"{len(net_port_ids - hierarchy_ids)} Net Port part(s) are not physical components "
            "and were not synchronized"
        )
    if hierarchy_ids:
        warnings.append(
            f"{len(hierarchy_ids)} hierarchy block/connector part(s) are not physical "
            "components; the nets they link were joined"
        )
    if reconciliation_mode == "exact":
        warnings.append(
            "Exact reconciliation may delete unmatched PCB components, nets, ratlines, "
            "and traces on nets whose endpoint sets change."
        )
    return SyncPlan(
        operation=operation,
        warnings=warnings,
        limitations=[
            "Connected pins require verified embedded bindings or explicit part-id/pin mappings.",
            (
                "Exact reconciliation covers components, net endpoint sets, and traces on "
                "changed nets; derived ratline cache is invalidated when connectivity changes. "
                "Unrelated board geometry remains outside its scope."
                if reconciliation_mode == "exact"
                else "Synchronization is additive; extra PCB components, nets and traces "
                "are preserved."
            ),
            "New components use deterministic footprint-aware shelf placement inside "
            "the board bounding box and should be legalized before routing on polygonal "
            "boards.",
            (
                "Ratline geometry is derived by DipTrace from pad NetId membership; "
                "create_ratlines=false hides the derived guides on synchronized nets."
            ),
        ],
    )
