"""The gates on the netlist: each on a complete synthetic schematic with one thing wrong."""

from __future__ import annotations

import json
from pathlib import Path

import gates_synthetic
import pytest
from gates_synthetic import SCHEMATIC_LIBRARY, Sch, base_schematic, complete_schematic

from diptrace_mcp.gates import GateResult, run_gates


def gate(path: Path, gate_id: str, rules: Path | None = None) -> GateResult:
    return next(g for g in run_gates(path, rules=rules) if g.id == gate_id)


def said(result: GateResult) -> str:
    return " | ".join(f"{', '.join(f.objects)}: {f.message}" for f in result.findings)


def _rules(folder: Path, *entries: dict[str, object]) -> Path:
    path = folder / "rules.json"
    path.write_text(json.dumps({"schematic": list(entries)}))
    return path


# ------------------------------------------------------------------------------- SCH-NET


def test_a_net_that_ends_on_one_pin_stops_the_file(tmp_path: Path) -> None:
    # The base has a flag on +5V and a ground symbol, but only R1 and R2 as parts.
    result = gate(base_schematic().write(tmp_path), "SCH-NET")
    assert result.status == "FAIL" and result.blocks
    assert said(result) == ("+5V, R1 pin 1: net reaches one pin only: nothing is connected "
                            "to it | GND, R2 pin 2: net reaches one pin only: nothing is "
                            "connected to it")


def test_a_pin_on_no_net_must_be_marked_not_connected(tmp_path: Path) -> None:
    sch = complete_schematic()
    sch.part("R9", "TwoPin", (60, 40), ["+5V", None])
    result = gate(sch.write(tmp_path), "SCH-NET")
    assert said(result) == "R9 pin 2, 2: pin is on no net and is not marked not connected"
    marked = sch.xml().replace(b'<Pin NetId="-1"/>', b'<Pin NetId="-1" NotConnected="Y"/>')
    (tmp_path / "marked.dchxml").write_bytes(marked)
    assert gate(tmp_path / "marked.dchxml", "SCH-NET").status == "PASS"


def test_a_port_without_any_part_pin_is_a_net_that_goes_nowhere(tmp_path: Path) -> None:
    sch = complete_schematic()
    sch.part("NP1", "Arrow", (60, 40), ["LOST"], value="LOST")
    assert "LOST, NP1: net has ports but no pin of any part" in said(
        gate(sch.write(tmp_path), "SCH-NET"))


# ----------------------------------------------------------------------------- SCH-DRIVE


def _typed(monkeypatch: pytest.MonkeyPatch, first: str, second: str) -> Sch:
    """The complete schematic with the two pins of every two-pin part typed as given."""
    library = SCHEMATIC_LIBRARY.replace(
        'Length="2.54" ElectricType="Passive" ShowName="N"\n    PadId="1"',
        f'Length="2.54" ElectricType="{first}" ShowName="N"\n    PadId="1"').replace(
        'Length="2.54" ElectricType="Passive" ShowName="N"\n    PadId="2"',
        f'Length="2.54" ElectricType="{second}" ShowName="N"\n    PadId="2"')
    assert library != SCHEMATIC_LIBRARY
    monkeypatch.setattr(gates_synthetic, "SCHEMATIC_LIBRARY", library)
    return complete_schematic()


def test_a_net_of_inputs_only_has_no_source(tmp_path: Path, monkeypatch) -> None:
    assert gate(complete_schematic().write(tmp_path), "SCH-DRIVE").status == "PASS"
    # Pin 2 an input: MID still has the passive R2 pin 1, GND has R2 pin 2 and C1 pin 2 only.
    result = gate(_typed(monkeypatch, "Passive", "Input").write(tmp_path), "SCH-DRIVE")
    assert said(result) == ("GND, C1 pin 2, R2 pin 2: only inputs on this net: nothing sets "
                            "its level")


def test_two_push_pull_outputs_on_one_net_fight(tmp_path: Path, monkeypatch) -> None:
    result = gate(_typed(monkeypatch, "Output", "Output").write(tmp_path), "SCH-DRIVE")
    assert "MID, R1 pin 2, R2 pin 1: more than one push-pull output on this net" in said(result)


# ------------------------------------------------------------------------------ SCH-PADS


def test_a_part_without_a_footprint_cannot_go_on_a_board(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(gates_synthetic, "SCHEMATIC_LIBRARY",
                        SCHEMATIC_LIBRARY.replace('<Pattern Style="Chip"/>', ""))
    result = gate(complete_schematic().write(tmp_path), "SCH-PADS")
    assert result.status == "FAIL" and result.numbers["findings"] == 3
    assert "C1, no footprint: part has no footprint with pads" in said(result)
    # A part that is on the schematic only by decision is named in the rules file.
    waived = tmp_path / "rules.json"
    waived.write_text(json.dumps({"no_footprint": ["C1", "R1", "J99"]}))
    result = gate(tmp_path / "design.dchxml", "SCH-PADS", waived)
    assert said(result) == ("J99: no_footprint names a part the schematic does not have | "
                            "R2, no footprint: part has no footprint with pads: it cannot go "
                            "on a board")


def test_two_pins_of_different_nets_on_one_pad_are_a_short(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(gates_synthetic, "SCHEMATIC_LIBRARY",
                        SCHEMATIC_LIBRARY.replace('PadId="2"', 'PadId="1"'))
    result = gate(complete_schematic().write(tmp_path), "SCH-PADS")
    assert "R1, pad 1, +5V, MID: one pad carries pins of different nets: a short on the " \
        "board" in said(result)
    assert "R1, R_0603, pad 2: 1 pad(s) of the footprint have no pin" in said(result)


def _three_pads(monkeypatch: pytest.MonkeyPatch, third_y: float) -> None:
    """The two-pad footprint gets a third pad, so that its pads enclose an area."""
    library = SCHEMATIC_LIBRARY.replace(
        '<Pad Id="2" X="0.8" Y="0"><Number>2</Number></Pad>',
        f'<Pad Id="2" X="0.8" Y="0"><Number>2</Number></Pad><Pad Id="3" X="0" Y="{third_y}">'
        "<Number>3</Number></Pad>")
    assert library != SCHEMATIC_LIBRARY
    monkeypatch.setattr(gates_synthetic, "SCHEMATIC_LIBRARY", library)


def test_a_footprint_numbered_clockwise_is_a_mirror_image(tmp_path: Path, monkeypatch) -> None:
    # Pads 1 and 2 left to right along the bottom, pad 3 above: counter-clockwise.
    _three_pads(monkeypatch, 1.9)
    good = gate(complete_schematic().write(tmp_path, "good.dchxml"), "SCH-PADS")
    assert "clockwise" not in said(good) and good.numbers["footprints_judged_for_handedness"] == 1
    # The same pads with the third one below: drawn with Y down, a mirror image in DipTrace.
    _three_pads(monkeypatch, -1.9)
    path = complete_schematic().write(tmp_path, "mirrored.dchxml")
    result = gate(path, "SCH-PADS")
    assert "R_0603, C1, R1, R2: pads are numbered clockwise: the footprint is the mirror " \
        "image of the package" in said(result)
    # A package whose data sheet numbers clockwise is named in the rules file.
    waived = tmp_path / "rules.json"
    waived.write_text(json.dumps({"clockwise_footprints": ["R_0603"]}))
    assert "clockwise" not in said(gate(path, "SCH-PADS", waived))


def test_a_row_of_pads_has_no_handedness(tmp_path: Path) -> None:
    result = gate(complete_schematic().write(tmp_path), "SCH-PADS")
    assert result.numbers["footprints_judged_for_handedness"] == 0


def test_a_pin_that_points_at_no_pad_is_found(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(gates_synthetic, "SCHEMATIC_LIBRARY",
                        SCHEMATIC_LIBRARY.replace('PadId="2"', 'PadId="7"'))
    assert "which the footprint does not have" in said(
        gate(complete_schematic().write(tmp_path), "SCH-PADS"))


# ----------------------------------------------------------------------------- SCH-RULES


def test_without_a_contract_the_gate_did_not_run(tmp_path: Path) -> None:
    result = gate(complete_schematic().write(tmp_path), "SCH-RULES")
    assert result.status == "NOT_RUN" and "no rules file" in result.note
    empty = tmp_path / "rules.json"
    empty.write_text(json.dumps({"nets": {"+5V": 1.0}}))
    assert gate(tmp_path / "design.dchxml", "SCH-RULES", empty).status == "NOT_RUN"


def test_a_pin_rule_names_the_pin_by_pad_number_or_by_name(tmp_path: Path) -> None:
    path = complete_schematic().write(tmp_path)
    good = _rules(tmp_path, {"pin": "R1.1", "net": "+5V", "why": "feed"},
                  {"pin": "R2.2", "net": "GND", "why": "return"})
    assert gate(path, "SCH-RULES", good).status == "PASS"
    bad = _rules(tmp_path, {"pin": "R1.1", "net": "GND", "why": "strap low, DS 4.2"},
                 {"pin": "R1.2", "net": None, "why": "leave open"},
                 {"pin": "U7.3", "net": "GND", "why": "absent part"})
    result = gate(path, "SCH-RULES", bad)
    assert said(result) == (
        "U7.3: rule 2: no such pin in the schematic. absent part | "
        "R1 pin 1, 1: is on +5V, the contract says GND. strap low, DS 4.2 | "
        "R1 pin 2, 2: is on MID, the contract says not connected. leave open")


@pytest.mark.parametrize("value", ["100nF", "100 nF", "100n", "0.1uF"])
def test_a_between_rule_counts_two_pin_parts_of_a_value(tmp_path: Path, value: str) -> None:
    path = complete_schematic().write(tmp_path)
    rule = {"between": ["+5V", "GND"], "value": value, "min": 1, "why": "decoupling"}
    result = gate(path, "SCH-RULES", _rules(tmp_path, rule))
    assert result.status == ("FAIL" if value == "0.1uF" else "PASS")  # values are not converted


def test_a_between_rule_fails_on_too_few_too_many_and_unknown_nets(tmp_path: Path) -> None:
    path = complete_schematic().write(tmp_path)
    result = gate(path, "SCH-RULES", _rules(
        tmp_path,
        {"between": ["+5V", "GND"], "value": "100n", "min": 2, "why": "one per supply pin"},
        {"between": ["+5V", "GND"], "max": 0, "min": 0, "why": "nothing across the rail"},
        {"between": ["+5V", "VBAT"], "why": "backup"},
        {"fuse": "F1"}))
    text = said(result)
    assert "1 part(s) 100n between these nets, the contract says at least 2" in text
    assert "1 part(s) between these nets, the contract says 0 to 0" in text
    assert "VBAT: rule 2: no such net. backup" in text
    assert "neither 'pin' nor 'between' nor 'part'" in text
    assert result.numbers["findings"] == 5


def test_a_value_may_be_named_whole_or_without_its_rating(tmp_path: Path) -> None:
    sch = complete_schematic()
    sch.part("R7", "TwoPin", (60, 40), ["+5V", "MID"], value="12.0k / 1%")
    sch.part("C7", "TwoPin", (60, 60), ["MID", "GND"], value="18pF C0G")
    path = sch.write(tmp_path)
    ok = _rules(tmp_path,
                {"between": ["MID", "GND"], "value": "18pF", "min": 1, "max": 1, "why": "load"},
                {"between": ["+5V", "MID"], "value": "12.0k", "min": 1, "max": 1, "why": "divider"},
                {"between": ["+5V", "MID"], "value": "12.0k / 1%", "min": 1, "why": "divider"},
                {"part": "R7", "value": "12.0K", "why": "the fitted value"})
    assert gate(path, "SCH-RULES", ok).status == "PASS"
    bad = _rules(tmp_path, {"between": ["+5V", "MID"], "value": "12.0k / 5%", "why": "tolerance"},
                 {"part": "R7", "value": "10k", "why": "threshold, DS 6.5"},
                 {"part": "U99", "value": "x", "why": "absent"})
    assert said(gate(path, "SCH-RULES", bad)) == (
        "+5V, MID: 0 part(s) 12.0k / 5% between these nets, the contract says at least 1. "
        "tolerance | U99: rule 2: no such part in the schematic. absent | "
        "R7, 12.0k / 1%: the contract says 10k. threshold, DS 6.5")


def test_a_rules_file_that_cannot_be_read_fails(tmp_path: Path) -> None:
    path = complete_schematic().write(tmp_path)
    broken = tmp_path / "rules.json"
    broken.write_text("{not json")
    assert "rules file cannot be used" in said(gate(path, "SCH-RULES", broken))


# --------------------------------------------------------------------------- SCH-CONTACT


def test_a_wire_end_on_a_foreign_wire_is_a_contact_and_a_crossing_is_not(tmp_path) -> None:
    crossing = complete_schematic()
    touching = complete_schematic()
    # a stub of net GND from R3 pin 2: once across the MID wire, once ending on it
    for sch, end_y in ((crossing, -5.0), (touching, 0.1)):
        r3 = sch.part("R3", "TwoPin", (60, 40), ["+5V", "GND"])
        sch.wire("GND", [(65.08, 40.0), (65.08, 45.0), (10.0, 45.0), (10.0, end_y)],
                 ("Pin", r3, 1), ("Free",))
    assert gate(crossing.write(tmp_path, "a.dchxml"), "SCH-CONTACT").status == "PASS"
    result = gate(touching.write(tmp_path, "b.dchxml"), "SCH-CONTACT")
    assert result.status == "FAIL" and result.blocks
    assert sorted(result.findings[0].objects) == ["wire GND #2", "wire MID #0"]
    assert result.findings[0].measured == pytest.approx(0.1)
