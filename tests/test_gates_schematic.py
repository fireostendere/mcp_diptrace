"""Each schematic gate on a synthetic file that passes and on one that fails for one reason."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest
from gates_synthetic import (
    LABELS,
    Sch,
    base_schematic,
    complete_schematic,
    contract,
    native_schematic_run,
)

from diptrace_mcp.gates import GateResult, run_gates
from diptrace_mcp.gates.text import text_size

# The netlist gates have their own tests below; the drawing tests bend a toy netlist.
NETLIST = {"SCH-NET", "SCH-DRIVE", "SCH-PADS", "SCH-RULES"}


def failed(path: Path, native: Path | None = None) -> set[str]:
    """Gates with findings, blocking or not, among the gates that look at the drawing."""
    return {gate.id for gate in run_gates(path, native=native)
            if gate.status in ("FAIL", "REMARK") and gate.id not in NETLIST}


def gate(path: Path, gate_id: str, native: Path | None = None) -> GateResult:
    return next(g for g in run_gates(path, native=native) if g.id == gate_id)


def messages(result: GateResult) -> str:
    return " | ".join(finding.message for finding in result.findings)


def test_the_base_schematic_passes_every_gate(tmp_path: Path) -> None:
    path = complete_schematic().write(tmp_path)
    results = run_gates(path, native=native_schematic_run(tmp_path / "native", path),
                        rules=contract(tmp_path))
    assert [(g.id, g.blocks) for g in results] == [
        ("SCH-NET", True), ("SCH-DRIVE", True), ("SCH-PADS", True), ("SCH-RULES", True),
        ("SCH-CONTACT", True), ("SCH-WIRE-FORM", True), ("SCH-NATIVE", True),
        ("SCH-CROSSING", False), ("SCH-CLEARANCE", False), ("SCH-TEXT", False),
        ("SCH-LABEL-OWNER", False), ("SCH-POWER-UP", False), ("SCH-LOCAL", False),
        ("SCH-PAGE", False)]
    assert {g.id: g.status for g in results if g.status != "PASS"} == {}
    assert all(g.numbers["sheets_checked"] == 1 for g in results if "sheets_checked" in g.numbers)


def test_results_are_deterministic_and_json_serialisable(tmp_path: Path) -> None:
    path = base_schematic(r1_marks={"RefDes": (4, 1.2), "Value": (0, -12)}).write(tmp_path)
    first = json.dumps([g.to_dict() for g in run_gates(path)], sort_keys=True)
    assert first == json.dumps([g.to_dict() for g in run_gates(path)], sort_keys=True)
    finding = next(g for g in json.loads(first) if g["id"] == "SCH-TEXT")["findings"][0]
    assert set(finding) == {"where", "objects", "message", "at_mm", "measured", "limit"}
    assert finding["where"] == "sheet 0" and finding["limit"] == 0.3


# ------------------------------------------------------------------------- SCH-WIRE-FORM


def _branch(end: tuple[object, ...], reverse: bool = False) -> Sch:
    """The base plus R3, whose pin 1 joins the MID wire in the middle of its straight run."""
    sch = base_schematic()
    r3 = sch.part("R3", "TwoPin", (10, -10), ["MID", None])
    points = [(4.92, -10.0), (4.92, -4.0), (10.0, -4.0), (10.0, 0.0)]
    if reverse:
        sch.wire("MID", points[::-1], end, ("Pin", r3, 0))
    else:
        sch.wire("MID", points, ("Pin", r3, 0), end)
    return sch


def test_a_joint_in_the_middle_of_a_run_names_the_point_that_ends_its_segment(tmp_path) -> None:
    # MID #0 is (5.08, 0) -> (14.92, 0); the joint at (10, 0) lies on the segment ending in point 1.
    assert failed(_branch(("Wire", 0, 1)).write(tmp_path)) == set()


@pytest.mark.parametrize(("sch", "said"), [
    (_branch(("Wire", 0, 0)), "not on the segment that ends in point 0"),
    (_branch(("Wire", 7, 1)), "which the net does not have"),
    (_branch(("Wire", 0, 1), reverse=True), "starts on Wire, not on a pin"),
    (_branch(("Free",)), "end 2 is free"),
    (base_schematic(r2_at=(10.5, 0)), "wire is too short"),
])
def test_wire_form_fails(tmp_path: Path, sch: Sch, said: str) -> None:
    path = sch.write(tmp_path)
    assert failed(path) == {"SCH-WIRE-FORM"}
    assert said in messages(gate(path, "SCH-WIRE-FORM"))


def test_a_wire_of_half_a_millimetre_survives(tmp_path: Path) -> None:
    assert failed(base_schematic(r2_at=(10.76, 0)).write(tmp_path)) == set()


def test_a_free_end_leaves_a_tree_with_one_pin(tmp_path: Path) -> None:
    result = gate(_branch(("Free",)).write(tmp_path), "SCH-WIRE-FORM")
    assert result.numbers["free_ends"] == 1
    assert "reaches 1 pin(s)" in messages(result)


def test_a_listed_pin_without_a_wire_and_an_end_off_its_pin_fail(tmp_path: Path) -> None:
    sch = base_schematic()
    del sch.nets["GND"]["wires"][0]
    result = gate(sch.write(tmp_path), "SCH-WIRE-FORM")
    assert sorted(f.objects[0] for f in result.findings) == ["GND1 pin 1", "R2 pin 2"]
    assert "has no wire on its tip" in messages(result)

    sch = base_schematic()
    sch.nets["MID"]["wires"][0] = sch.nets["MID"]["wires"][0].replace('X="14.92"', 'X="14.62"')
    result = gate(sch.write(tmp_path, "off.dchxml"), "SCH-WIRE-FORM")
    assert [f.message for f in result.findings] == ["end 2 is off the pin tip"]
    assert result.findings[0].measured == pytest.approx(0.3)


# ------------------------------------------------------------------------- SCH-CROSSING


def _foreign_wire(path: list[tuple[float, float]]) -> Sch:
    """The base plus R3 above and R4 below the row, joined by a wire of net X along `path`."""
    sch = base_schematic()
    r3 = sch.part("R3", "TwoPin", (10, 12), ["X", None])
    r4 = sch.part("R4", "TwoPin", (10, -12), ["X", None])
    sch.wire("X", [(4.92, 12.0), (4.92, 8.0), *path, (4.92, -8.0), (4.92, -12.0)],
             ("Pin", r3, 0), ("Pin", r4, 0))
    return sch


def test_a_wire_across_a_wire_of_another_net_fails_only_the_crossing_gate(tmp_path) -> None:
    path = _foreign_wire([(10, 8), (10, -8)]).write(tmp_path)
    assert failed(path) == {"SCH-CROSSING"}
    result = gate(path, "SCH-CROSSING")
    assert result.numbers["crossings"] == 1
    assert result.findings[0].objects == ("wire MID #0", "wire X #0")
    assert result.findings[0].at == pytest.approx((10.0, 0.0))


@pytest.mark.parametrize(("path", "kinds"), [
    ([(8, 8), (8, 0), (12, 0), (12, -8)], {"overlaps": 1, "touches": 1}),  # 4 mm along MID
    ([(10, 8), (10, 0), (12, -2), (12, -8)], {"touches": 1}),  # a corner on the MID wire
    ([(4, 8), (4, -8)], {"pin_stub": 1}),  # over the stub of R1 pin 2
    ([(0, 8), (0, -8)], {"symbol": 1}),  # through the body of R1
])
def test_crossing_kinds(tmp_path: Path, path: list[tuple[float, float]], kinds) -> None:
    result = gate(_foreign_wire(path).write(tmp_path), "SCH-CROSSING")
    assert result.status == "REMARK"
    assert {kind: n for kind, n in result.numbers["kinds_per_sheet"]["0"].items() if n} == kinds


def test_documentary_lines_may_share_an_end_but_not_cross(tmp_path: Path) -> None:
    sch = base_schematic()
    sch.line((60, 40), (100, 40))
    sch.line((100, 40), (100, 60))
    assert failed(sch.write(tmp_path)) == set()
    sch.line((80, 30), (80, 50))
    path = sch.write(tmp_path, "crossed.dchxml")
    assert failed(path) == {"SCH-CROSSING"}
    assert gate(path, "SCH-CROSSING").numbers["documentary"] == 1


# ------------------------------------------------------------------------- SCH-CLEARANCE


def _loose_flag(gap: float) -> Sch:
    """The base plus a flag on no net whose bar lies `gap` mm under the MID wire."""
    sch = base_schematic()
    sch.part("PWR9", "Flag", (10, -gap), [None])
    return sch


@pytest.mark.parametrize("gap", [0.07, 0.5, 0.99])
def test_a_symbol_beside_a_foreign_wire_fails_the_clearance_gate(tmp_path, gap) -> None:
    # 0.07 mm is the distance the exact-hit review let through.
    path = _loose_flag(gap).write(tmp_path)
    # Under 0.25 mm the flag's pin is on the wire for DipTrace: that also blocks.
    assert failed(path) == {"SCH-CLEARANCE"} | ({"SCH-CONTACT"} if gap < 0.25 else set())
    finding = gate(path, "SCH-CLEARANCE").findings[0]
    assert finding.objects == ("PWR9 symbol", "wire MID #0")
    assert finding.measured == pytest.approx(gap) and finding.limit == 1.0


def test_one_millimetre_is_clear(tmp_path: Path) -> None:
    assert failed(_loose_flag(1.0).write(tmp_path)) == set()


def _two_ports(pitch: float) -> Sch:
    sch = base_schematic()
    for name, y, x in (("A", 30.0, 50.0), ("B", 30.0 + pitch, 40.0)):
        part = sch.part("R" + name, "TwoPin", (x, y), [None, name])
        port = sch.part("NP_" + name, "Arrow", (60, y), [name])
        sch.wire(name, [(x + 5.08, y), (57.46, y)], ("Pin", part, 1), ("Pin", port, 0))
    return sch


def test_ports_of_one_style_may_touch_at_pin_pitch_and_nowhere_else(tmp_path: Path) -> None:
    assert failed(_two_ports(2.54).write(tmp_path)) == set()
    path = _two_ports(2.0).write(tmp_path, "tight.dchxml")
    assert failed(path) == {"SCH-CLEARANCE"}
    assert {f.objects for f in gate(path, "SCH-CLEARANCE").findings} >= {
        ("NP_A symbol", "NP_B symbol")}


# ------------------------------------------------------------------------- SCH-TEXT


def test_the_font_model_is_the_measured_one() -> None:
    width, height = text_size("ABCDEFGH", 9)
    assert (width, height) == pytest.approx((16.92, 2.52))  # not 8 x 3.45 = 27.6 mm


@pytest.mark.parametrize(("marks", "on"), [
    ({"RefDes": (4, 1.2), "Value": (0, -3)}, {"a pin stub", "a wire"}),
    ({"RefDes": (0, 3), "Value": (0, 3)}, {"another text"}),
    ({"RefDes": (20, 1.2), "Value": (0, -3)}, {"a foreign symbol", "another text"}),
])
def test_text_on_something_fails_the_text_gate(tmp_path: Path, marks, on) -> None:
    path = base_schematic(r1_marks=marks).write(tmp_path)
    result = gate(path, "SCH-TEXT")
    assert {f.message.removeprefix("text lies on ") for f in result.findings} == on
    assert all(f.measured is not None and f.measured < 0.3 for f in result.findings)
    if "a foreign symbol" not in on:
        assert failed(path) == {"SCH-TEXT"}


def test_a_note_on_a_wire_fails_and_one_beside_it_passes(tmp_path: Path) -> None:
    sch = base_schematic()
    sch.note("spare", (60, 0.5))
    assert failed(sch.write(tmp_path)) == set()
    sch.note("on the wire", (7, 0.5))
    assert failed(sch.write(tmp_path, "note.dchxml")) == {"SCH-TEXT"}


def test_a_marking_placed_by_diptrace_is_reported_not_guessed(tmp_path: Path) -> None:
    sch = base_schematic()
    sch.part("R9", "TwoPin", (60, 30), [None, None], marks=LABELS, value="1k", align="Auto")
    path = sch.write(tmp_path)
    assert failed(path) == {"SCH-TEXT", "SCH-LABEL-OWNER"}
    for gate_id in ("SCH-TEXT", "SCH-LABEL-OWNER"):
        result = gate(path, gate_id)
        assert result.numbers["markings_without_position"] == 2
        assert "placed by DipTrace" in messages(result)


# ------------------------------------------------------------------------- SCH-LABEL-OWNER


def test_a_label_far_from_its_part_fails_the_owner_gate(tmp_path: Path) -> None:
    path = base_schematic(r1_marks={"RefDes": (0, 3), "Value": (0, -12)}).write(tmp_path)
    assert failed(path) == {"SCH-LABEL-OWNER"}
    finding = gate(path, "SCH-LABEL-OWNER").findings[0]
    assert finding.objects == ('R1 value "10k"',)
    assert finding.measured == pytest.approx(12 - 1.12 - 1.0) and finding.limit == 8.0


def test_a_label_nearer_to_another_part_fails_the_owner_gate(tmp_path: Path) -> None:
    path = base_schematic(r1_marks={"RefDes": (0, 3), "Value": (11, -3)}).write(tmp_path)
    assert failed(path) == {"SCH-LABEL-OWNER"}
    finding = gate(path, "SCH-LABEL-OWNER").findings[0]
    assert finding.objects == ('R1 value "10k"', "R2 symbol")
    assert finding.limit is not None and finding.measured is not None
    assert finding.limit < finding.measured < 8.0


# ------------------------------------------------------------------------- SCH-POWER-UP


@pytest.mark.parametrize(("sch", "said"), [
    (base_schematic(ground_angle=math.pi), "ground symbol is turned"),
    (base_schematic(ground_at=(30, 2)), "ground symbol sits above the point it feeds"),
])
def test_a_ground_symbol_the_wrong_way_fails_the_power_gate(tmp_path, sch, said) -> None:
    path = sch.write(tmp_path)
    assert failed(path) == {"SCH-POWER-UP"}
    assert said in messages(gate(path, "SCH-POWER-UP"))


@pytest.mark.parametrize(("sch", "said"), [
    (base_schematic(flag_angle=math.pi), "supply flag is turned"),
    (base_schematic(flag_at=(-10, -6)), "supply flag sits below the point it feeds"),
])
def test_a_supply_flag_the_wrong_way_fails_the_power_gate(tmp_path, sch, said) -> None:
    result = gate(sch.write(tmp_path), "SCH-POWER-UP")
    assert result.status == "REMARK" and said in messages(result)
    assert result.numbers["supply_flags"] == 1 and result.numbers["ground_symbols"] == 1


# ------------------------------------------------------------------------- SCH-LOCAL


def _labelled(refdes: str, x: float) -> Sch:
    """The base plus a two-pin part at `x` hanging on its own flag and ground symbol."""
    sch = base_schematic()
    part = sch.part(refdes, "TwoPin", (x, 0), ["+5V", "GND"])
    flag = sch.part("PWR2", "Flag", (x - 10, 6), ["+5V"])
    ground = sch.part("GND2", "Ground", (x + 10, -6), ["GND"])
    sch.wire("+5V", [(x - 5.08, 0), (x - 10, 0), (x - 10, 3.46)], ("Pin", part, 0),
             ("Pin", flag, 0))
    sch.wire("GND", [(x + 5.08, 0), (x + 10, 0), (x + 10, -3.46)], ("Pin", part, 1),
             ("Pin", ground, 0))
    return sch


def test_a_passive_on_ports_next_to_its_net_fails_the_local_gate(tmp_path: Path) -> None:
    path = _labelled("C1", -30).write(tmp_path)
    assert failed(path) == {"SCH-LOCAL"}
    finding = gate(path, "SCH-LOCAL").findings[0]
    assert finding.objects == ("C1", "R1 pin 1", "+5V")
    assert finding.measured == pytest.approx(30.0) and finding.limit == 40.0


def test_far_parts_and_parts_that_are_not_passives_may_hang_on_ports(tmp_path: Path) -> None:
    assert failed(_labelled("C1", -60).write(tmp_path)) == set()
    assert failed(_labelled("J9", -30).write(tmp_path, "connector.dchxml")) == set()


# ------------------------------------------------------------------------- SCH-PAGE


def test_a_part_over_the_margin_fails_the_page_gate(tmp_path: Path) -> None:
    path = base_schematic(r2_at=(135, 0), ground_at=(145, -6)).write(tmp_path)
    assert failed(path) == {"SCH-PAGE"}
    outside = {f.objects[0] for f in gate(path, "SCH-PAGE").findings}
    assert {"R2 pin 2", "GND1 symbol", "wire GND #0"} <= outside
    assert "R1 symbol" not in outside


def test_a_file_without_sheet_sizes_is_not_run(tmp_path: Path) -> None:
    sch = base_schematic()
    sch.sheet = (0.0, 0.0, 0.0)
    assert gate(sch.write(tmp_path), "SCH-PAGE").status == "NOT_RUN"


# ------------------------------------------------------------------------- SCH-NATIVE


def test_native_is_not_run_without_a_folder(tmp_path: Path) -> None:
    result = gate(base_schematic().write(tmp_path), "SCH-NATIVE")
    assert result.status == "NOT_RUN" and "--native" in result.note


def test_native_fails_on_erc_errors_and_on_a_run_of_another_file(tmp_path: Path) -> None:
    path = base_schematic().write(tmp_path)
    run = native_schematic_run(tmp_path / "erc", path, erc="review_required")
    result = gate(path, "SCH-NATIVE", run)
    assert result.status == "FAIL" and "required 'no_errors_found'" in messages(result)

    other = base_schematic(r2_at=(25, 0)).write(tmp_path, "other.dchxml")
    run = native_schematic_run(tmp_path / "other", other)
    assert "made on another file" in messages(gate(path, "SCH-NATIVE", run))


def test_native_fails_when_diptrace_redrew_a_wire_or_changed_a_pin(tmp_path: Path) -> None:
    path = base_schematic().write(tmp_path)
    redrawn = base_schematic()
    redrawn.nets["+5V"]["wires"][0] = redrawn.nets["+5V"]["wires"][0].replace(
        '<Point X="-10.0" Y="0"/>', '<Point X="-5.08" Y="3.46"/>')
    run = native_schematic_run(tmp_path / "redrawn", path,
                               copy=redrawn.write(tmp_path, "redrawn.dchxml"))
    result = gate(path, "SCH-NATIVE", run)
    assert {f.message for f in result.findings} == {
        "DipTrace's copy lacks a line of the source",
        "DipTrace's copy draws a line the source does not have"}
    assert {f.objects[1] for f in result.findings} == {"+5V"}

    renamed = base_schematic().xml().replace(b"<Name>MID</Name>", b"<Name>Net 7</Name>")
    (tmp_path / "renamed.dchxml").write_bytes(renamed)
    run = native_schematic_run(tmp_path / "renamed", path, copy=tmp_path / "renamed.dchxml")
    assert "pin record(s) differ" in messages(gate(path, "SCH-NATIVE", run))


def test_native_accepts_a_joint_saved_without_its_point(tmp_path: Path) -> None:
    """DipTrace drops a collinear point; the drawn line is the same."""
    source = base_schematic()
    source.nets["MID"]["wires"][0] = source.nets["MID"]["wires"][0].replace(
        '<Point X="14.92" Y="0.0"/>', '<Point X="10" Y="0"/><Point X="14.92" Y="0.0"/>')
    path = source.write(tmp_path)
    run = native_schematic_run(tmp_path / "native", path,
                               copy=base_schematic().write(tmp_path, "saved.dchxml"))
    assert gate(path, "SCH-NATIVE", run).status == "PASS"
