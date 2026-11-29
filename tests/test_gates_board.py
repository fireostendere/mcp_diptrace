"""Each board gate on a synthetic board that passes and on one that fails for one reason."""

from __future__ import annotations

import json
import math
import re
from pathlib import Path

import pytest
from gates_synthetic import Pcb, base_board, native_board_run

from diptrace_mcp.gates import GateResult, run_gates
from diptrace_mcp.gates.board_gates import Layout, ipc2221_width_mm, neck_rise_c, unrouted
from diptrace_mcp.gates.board_reader import read_board


def failed(path: Path, **options: Path) -> set[str]:
    return {gate.id for gate in run_gates(path, **options)
            if gate.status in ("FAIL", "REMARK")}


def gate(path: Path, gate_id: str, **options: Path) -> GateResult:
    return next(g for g in run_gates(path, **options) if g.id == gate_id)


def messages(result: GateResult) -> str:
    return " | ".join(finding.message for finding in result.findings)


def test_the_base_board_passes_every_gate(tmp_path: Path) -> None:
    path = base_board().write(tmp_path)
    results = run_gates(path, native=native_board_run(tmp_path / "native", path))
    assert [g.id for g in results] == [
        "PCB-UNROUTED", "PCB-ANGLES", "PCB-WIDTH", "PCB-VIAS", "PCB-POUR", "PCB-STITCH",
        "PCB-SILK", "PCB-DIFFPAIR", "PCB-CLEARANCE", "PCB-NATIVE"]
    assert {g.id: g.status for g in results if g.status != "PASS"} == {}


def test_the_reader_places_pads_as_diptrace_draws_them(tmp_path: Path) -> None:
    pcb = Pcb()
    pcb.comp("R1", "Chip", (10, 10), {1: "A", 2: "B"}, angle=math.pi / 2)
    pcb.comp("R2", "Chip", (10, 15), {1: "A", 2: "B"}, side="Bottom")
    pcb.trace("A", [(1, 1), (2, 1, 0, 0.25, "via"), (3, 1, 1, 0.3)])
    board = read_board(pcb.write(tmp_path))
    at = {pad.label: pad for pad in board.pads}
    assert at["R1 pad 1"].at == pytest.approx((10, 9))  # counter-clockwise, Y up
    assert at["R1 pad 2"].at == pytest.approx((10, 11))
    assert at["R2 pad 1"].at == pytest.approx((11, 15))  # mirrored in X on the bottom side
    assert at["R2 pad 1"].layers == frozenset({1}) and at["R1 pad 1"].layers == frozenset({0})
    # A point carries the layer and width of the segment that ends in it, and its via.
    assert [(s.layer, s.width) for s in board.segments] == [(0, 0.25), (1, 0.3)]
    assert [(t.at, t.has_via) for t in board.turns] == [((2.0, 1.0), True)]


# ------------------------------------------------------------------------- PCB-UNROUTED


def test_a_net_without_its_trace_fails_the_unrouted_gate(tmp_path: Path) -> None:
    path = base_board(signal=False).write(tmp_path)
    assert failed(path) == {"PCB-UNROUTED"}
    finding = gate(path, "PCB-UNROUTED").findings[0]
    assert finding.objects[0] == "SIG" and "net is in 2 pieces" in finding.message


def test_ratlines_in_the_file_fail_the_unrouted_gate(tmp_path: Path) -> None:
    pcb = base_board()
    pcb.ratlines = "<Ratline/><Ratline/>"
    path = pcb.write(tmp_path)
    assert failed(path) == {"PCB-UNROUTED"}
    assert gate(path, "PCB-UNROUTED").numbers["ratlines"] == 2


@pytest.mark.parametrize(("poured", "status", "through_pour"), [(True, "PASS", 1),
                                                                (False, "FAIL", 0)])
def test_only_a_poured_pour_joins_pads(tmp_path: Path, poured, status, through_pour) -> None:
    pcb = base_board(poured=poured)
    pcb.nets["GND"] = []
    result = unrouted(Layout(read_board(pcb.write(tmp_path))))
    assert result.status == status
    assert result.numbers["joined_only_through_a_pour"] == through_pour


def _poured(fill_top: tuple[list[tuple[float, ...]], list[tuple[float, ...]]],
            ratlines: str = "") -> Pcb:
    """The base board with GND carried by the pours alone, the top one with its fill in the
    file. The bottom fill covers the through-hole J1.2 at (4.27, 5)."""
    pcb = base_board()
    pcb.nets["GND"] = []
    pcb.pours.clear()
    pcb.pour(0, fill=fill_top)
    pcb.pour(1, fill=([(1.0, 1.0, 19.0, 19.0, 0)], []))
    pcb.ratlines = ratlines
    return pcb


def test_a_pad_the_poured_copper_does_not_reach_is_not_joined(tmp_path: Path) -> None:
    # R2.2 (GND) lies at (15, 10), its land from 14.5 to 15.5; J1.2 is a through-hole pad
    whole = ([(1.0, 1.0, 19.0, 19.0, 0)], [])
    assert gate(_poured(whole).write(tmp_path), "PCB-UNROUTED").status == "PASS"
    short = ([(1.0, 1.0, 13.0, 19.0, 0)], [])  # the copper stops 1.5 mm from the land
    result = gate(_poured(short).write(tmp_path), "PCB-UNROUTED")
    assert result.status == "FAIL" and "net is in 2 pieces" in messages(result)
    assert result.findings[0].objects == ("GND", "R2 pad 2")
    spoke = ([(1.0, 1.0, 13.0, 19.0, 0)], [(13.0, 10.0, 15.0, 10.0, 0.3, 0)])
    assert gate(_poured(spoke).write(tmp_path), "PCB-UNROUTED").status == "PASS"
    island = ([(1.0, 1.0, 13.0, 19.0, 0), (14.0, 9.0, 16.0, 11.0, 1)], [])  # copper of its own
    assert gate(_poured(island).write(tmp_path), "PCB-UNROUTED").status == "FAIL"


def test_a_via_the_poured_copper_does_not_reach_is_a_piece_of_its_own(tmp_path: Path) -> None:
    # DipTrace's connectivity check counts a stitching via in a pocket the fill left out as an
    # area of the net; every pad is still joined, so only the via is reported
    pcb = base_board()
    pcb.nets["GND"] = []
    pcb.pours.clear()
    for layer in (0, 1):
        pcb.pour(layer, fill=([(1.0, 1.0, 19.0, 16.0, 0)], []))
    assert gate(pcb.write(tmp_path), "PCB-UNROUTED").status == "PASS"
    pcb.via("GND", (10.0, 18.0))
    result = gate(pcb.write(tmp_path), "PCB-UNROUTED")
    assert result.status == "FAIL" and result.numbers["loose_copper"] == 1
    assert result.findings[0].objects == ("GND", "via GND (10.00, 18.00)")
    assert "joins none of the net's pads" in messages(result)


def test_a_ratline_over_poured_copper_is_not_an_open(tmp_path: Path) -> None:
    line = '<Ratline X1="15" Y1="10" X2="4.27" Y2="5"/>'
    whole = ([(1.0, 1.0, 19.0, 19.0, 0)], [])
    result = gate(_poured(whole, line).write(tmp_path), "PCB-UNROUTED")
    assert result.status == "PASS"  # DipTrace leaves the ratline in the file after pouring
    assert (result.numbers["ratlines"], result.numbers["ratlines_between_joined_pads"]) == (1, 1)
    short = ([(1.0, 1.0, 13.0, 19.0, 0)], [])
    result = gate(_poured(short, line).write(tmp_path), "PCB-UNROUTED")
    assert result.status == "FAIL" and "the file holds ratlines" in messages(result)
    assert result.numbers["ratlines_between_joined_pads"] == 0
    pcb = base_board()  # pours without their fill: every ratline counts
    pcb.ratlines = line
    result = gate(pcb.write(tmp_path), "PCB-UNROUTED")
    assert result.status == "FAIL" and result.numbers["pours_without_their_fill_in_the_file"] == 2


def test_a_rounded_land_is_read_with_its_corners_cut() -> None:
    from collections import Counter
    from xml.etree import ElementTree as ET

    from diptrace_mcp.gates.board_reader import _pad_shape

    style = ET.fromstring('<PadStyle><MainStack Shape="Rectangle" Width="2" Height="1" '
                          'Corner="25"/></PadStyle>')
    ring = _pad_shape(style, Counter())
    assert isinstance(ring, list) and len(ring) == 20
    # the radius is 25 % of the shorter side: the sharp corner (1, 0.5) lies 0.104 mm outside
    nearest = min(math.dist(p, (1.0, 0.5)) for p in ring)
    assert nearest == pytest.approx(0.25 * (2 ** 0.5 - 1), abs=0.005)
    assert max(x for x, _ in ring) == pytest.approx(1.0)
    assert max(y for _, y in ring) == pytest.approx(0.5)


# ------------------------------------------------------------------------- PCB-ANGLES


def test_a_trace_off_the_45_degree_directions_fails_the_angle_gate(tmp_path: Path) -> None:
    path = base_board(supply_bend=(4, 10)).write(tmp_path)
    assert failed(path) == {"PCB-ANGLES"}
    result = gate(path, "PCB-ANGLES")
    assert [f.objects for f in result.findings] == [("trace +5V #0",)]
    assert result.findings[0].measured == pytest.approx(20.58, abs=0.01)
    assert result.numbers["off_grid_mm"] == pytest.approx(5.5, abs=0.05)


def test_a_45_degree_segment_passes(tmp_path: Path) -> None:
    assert failed(base_board(supply_bend=(6.73, 10)).write(tmp_path)) == set()


# ------------------------------------------------------------------------- PCB-WIDTH


def test_a_narrow_supply_trace_fails_the_width_gate(tmp_path: Path) -> None:
    path = base_board(supply_width=0.25).write(tmp_path)
    assert failed(path) == {"PCB-WIDTH"}
    result = gate(path, "PCB-WIDTH")
    assert result.numbers["narrowest_mm"] == {"+5V": 0.25}
    assert (result.findings[0].measured, result.findings[0].limit) == (0.25, 0.5)
    assert "house default" in result.findings[0].message


def test_ipc_2221_gives_the_known_widths() -> None:
    assert ipc2221_width_mm(1.0, 1.0, 10.0) == pytest.approx(0.300, abs=0.003)
    assert ipc2221_width_mm(2.0, 1.0, 10.0) == pytest.approx(0.781, abs=0.005)
    assert ipc2221_width_mm(1.0, 2.0, 10.0) == pytest.approx(0.150, abs=0.002)
    assert ipc2221_width_mm(1.0, 1.0, 10.0, outer=False) > 2 * ipc2221_width_mm(1.0, 1.0, 10.0)


def _rules(folder: Path, content: object) -> Path:
    path = folder / "rules.json"
    path.write_text(content if isinstance(content, str) else json.dumps(content))
    return path


def test_a_rules_file_sets_the_width_by_current(tmp_path: Path) -> None:
    path = base_board().write(tmp_path)  # +5V is 0.5 mm wide
    assert failed(path, rules=_rules(tmp_path, {"nets": {"+5V": 1.0}})) == set()
    rules = _rules(tmp_path, {"nets": {"+5*": 2.0}, "copper_oz": 1, "temperature_rise_c": 10})
    assert failed(path, rules=rules) == {"PCB-WIDTH"}
    result = gate(path, "PCB-WIDTH", rules=rules)
    assert result.findings[0].limit == pytest.approx(0.781, abs=0.005)
    assert "IPC-2221 for 2 A" in result.findings[0].message
    assert result.limits["source"] == "IPC-2221"


@pytest.mark.parametrize(("content", "said"), [
    ({"nets": {"+5V": -1}}, "must be a finite number above zero"),
    ('{"nets": {"+5V": NaN}}', "must be a finite number above zero"),
    ({"copper_oz": 1}, "it needs"),
    ({"nets": {"+5V": {"amps": 2.0, "from": ["J1.1"]}}}, '"to"'),
    ({"nets": {"+5V": {"from": ["J1.1"], "to": {"R1.1": 0}}}},
     "must be a finite number above zero"),
    ("not json", "rules file cannot be used"),
    ({"nets": {"+5V": 1.0, "VMOTOR": 3.0}}, "rule matches no net of the board"),
])
def test_a_rules_file_that_cannot_be_trusted_fails_the_width_gate(tmp_path, content, said) -> None:
    path = base_board().write(tmp_path)
    result = gate(path, "PCB-WIDTH", rules=_rules(tmp_path, content))
    assert result.status == "FAIL" and said in messages(result)


def _fed_board(neck_mm: float, tap_width: float = 0.2) -> Pcb:
    """+5V from J1.1 to R1.1 in a 1 mm trace with a 0.2 mm run in it at its end, and a thin
    tap from J1.1 to R3.1 that carries nothing to speak of."""
    pcb = base_board()
    pcb.nets["+5V"] = []
    pcb.trace("+5V", [(1.73, 5), (1.73, 10, 0, 1.0), (7 - neck_mm, 10, 0, 1.0), (7, 10, 0, 0.2)])
    pcb.comp("R3", "Chip", (8, 16), {1: "+5V", 2: "GND"})
    pcb.trace("+5V", [(1.73, 5), (1.73, 16, 0, tap_width), (7, 16, 0, tap_width)])
    pcb.trace("GND", [(9, 16), (11, 16, 0, 0.25), (11, 18, 0, 0.25)])
    return pcb


FEED = {"nets": {"+5V": {"amps": 2.0, "from": ["J1.1"], "to": {"R1.1": 2.0}}}}


def test_the_current_is_followed_from_its_source_to_its_loads(tmp_path: Path) -> None:
    path = _fed_board(neck_mm=2.0).write(tmp_path)
    assert "PCB-WIDTH" in failed(path, rules=_rules(tmp_path, {"nets": {"+5V": 2.0}}))  # the tap
    result = gate(path, "PCB-WIDTH", rules=_rules(tmp_path, FEED))
    assert result.status == "PASS"  # the thin tap to R3 carries none of the 2 A
    assert result.numbers["narrowest_on_the_path_mm"] == {"+5V": {"R1.1": 0.2}}


def test_a_short_narrow_run_passes_and_a_long_one_fails(tmp_path: Path) -> None:
    # 2 A in 0.2 mm of 1 oz copper cooled from one end: 10 K at 2.2 mm
    assert neck_rise_c(2.0, 0.2, 2.2, 1.0, 1) == pytest.approx(10.3, abs=0.2)
    assert neck_rise_c(2.0, 0.2, 2.2, 1.0, 2) == pytest.approx(10.3 / 4, abs=0.1)
    rules = _rules(tmp_path, FEED)
    assert gate(_fed_board(neck_mm=2.0).write(tmp_path), "PCB-WIDTH", rules=rules).status == "PASS"
    result = gate(_fed_board(neck_mm=4.0).write(tmp_path), "PCB-WIDTH", rules=rules)
    assert result.status == "FAIL"
    assert "K hotter than the wider copper at 1 end(s)" in messages(result)
    assert result.findings[0].measured == 0.2
    assert result.findings[0].limit == pytest.approx(0.781, abs=0.005)


def test_a_load_must_be_a_pad_of_the_net_and_joined_to_the_source(tmp_path: Path) -> None:
    pcb = _fed_board(neck_mm=2.0)
    rules = {"nets": {"+5V": {"amps": 2.0, "from": "J1.1", "to": {"R1.1": 1.0, "R9.1": 1.0}}}}
    assert "rule names no pad of this net" in messages(
        gate(pcb.write(tmp_path), "PCB-WIDTH", rules=_rules(tmp_path, rules)))
    pcb.nets["+5V"].pop()  # R3 loses its tap
    rules["nets"]["+5V"]["to"] = {"R3.1": 0.1}
    assert "no copper joins this load" in messages(
        gate(pcb.write(tmp_path), "PCB-WIDTH", rules=_rules(tmp_path, rules)))


# ------------------------------------------------------------------------- PCB-VIAS


def test_a_layer_change_without_a_via_fails_the_via_gate(tmp_path: Path) -> None:
    path = base_board(ground_via=False).write(tmp_path)
    # Nothing stitches the planes any more; the poured Top plane still joins the GND pads.
    assert failed(path) == {"PCB-VIAS", "PCB-STITCH"}
    assert gate(path, "PCB-UNROUTED").numbers["joined_only_through_a_pour"] == 1
    said = messages(gate(path, "PCB-VIAS"))
    assert "trace changes layer where there is no via" in said
    assert "traces run on both layers and the board has no via" in said


@pytest.mark.parametrize(("via_x", "expected"), [(17.0, set()), (17.4, {"PCB-VIAS"})])
def test_two_traces_on_two_layers_must_meet_on_a_via(tmp_path: Path, via_x, expected) -> None:
    pcb = base_board()
    pcb.nets["GND"] = []
    pcb.trace("GND", [(15, 10), (17, 10, 0, 0.25)])
    pcb.trace("GND", [(17, 10), (17, 5, 1, 0.25), (4.27, 5, 1, 0.25)])
    pcb.via("GND", (via_x, 10))
    path = pcb.write(tmp_path)
    assert failed(path) == expected
    if expected:
        assert "meet where there is no via" in messages(gate(path, "PCB-VIAS"))


def test_a_corner_of_a_trace_under_the_end_of_another_is_no_layer_change(tmp_path: Path) -> None:
    pcb = base_board()
    # a Bottom GND trace turns a corner right under R2.2 (15, 10), where the Top trace ends
    pcb.trace("GND", [(17, 5), (15, 5, 1, 0.25), (15, 10, 1, 0.25), (16, 12, 1, 0.25)])
    result = gate(pcb.write(tmp_path), "PCB-VIAS")
    assert result.status == "PASS"


# ------------------------------------------------------------------------- PCB-POUR


@pytest.mark.parametrize(("options", "said"), [
    ({"poured": False}, "Update All Copper Pours"),
    ({"spoke": "Direct"}, "not by thermal spokes"),
])
def test_an_unpoured_or_solid_pour_fails_the_pour_gate(tmp_path: Path, options, said) -> None:
    path = base_board(**options).write(tmp_path)
    assert failed(path) == {"PCB-POUR"}
    result = gate(path, "PCB-POUR")
    assert sorted(f.where for f in result.findings) == ["Bottom", "Top"]
    assert said in messages(result)


def test_a_missing_plane_fails_the_pour_gate(tmp_path: Path) -> None:
    pcb = base_board()
    del pcb.pours[1]
    path = pcb.write(tmp_path)
    assert failed(path) == {"PCB-POUR"}
    finding = gate(path, "PCB-POUR").findings[0]
    assert (finding.where, finding.message) == ("Bottom", "no GND pour on this outer layer")


# ------------------------------------------------------------------------- PCB-STITCH


def test_one_via_on_a_large_board_fails_the_stitch_gate(tmp_path: Path) -> None:
    path = base_board(size=(60, 60)).write(tmp_path)
    assert failed(path) == {"PCB-STITCH"}
    result = gate(path, "PCB-STITCH")
    assert (result.numbers["gnd_vias"], result.numbers["required_vias"]) == (1, 9)
    assert result.numbers["farthest_mm"] == pytest.approx(65.4, abs=0.5)
    count, reach = sorted(result.findings, key=lambda f: f.limit or 0)
    assert (count.measured, count.limit) == (1.0, 9.0)
    assert reach.limit == 25.0 and "farther from a GND via" in reach.message


# ------------------------------------------------------------------------- PCB-SILK


@pytest.mark.parametrize(("options", "said"), [
    ({"font": 2.0}, "text is too small to read"),
    ({"r1_silk": (0.0, 0.0)}, "silk lies on a pad, via or hole"),
    ({"r1_silk": (-30.0, 0.0)}, "silk is not inside the board outline"),
    ({"r1_silk": (6.0, 2.0)}, "two silk texts overlap"),
    ({"r1_mark": f'Align="Position" Angle="{math.pi}"'}, "text reads upside down"),
    ({"r1_mark": 'Align="Position" Angle="0" Mirror="Y"'}, "text is mirrored on the top side"),
    ({"r1_mark": 'Align="Auto" Angle="0"'}, "placed by DipTrace"),
])
def test_bad_silk_fails_the_silk_gate(tmp_path: Path, options, said) -> None:
    path = base_board(**options).write(tmp_path)
    assert failed(path) == {"PCB-SILK"}
    assert said in messages(gate(path, "PCB-SILK"))


def test_silk_height_follows_the_font_model_and_vertical_text_is_readable(tmp_path) -> None:
    result = gate(base_board(font=2.0).write(tmp_path), "PCB-SILK")
    assert [f.measured for f in result.findings] == [pytest.approx(0.56)] * 3  # 0.28 mm/pt
    sideways = base_board(r1_mark=f'Align="Position" Angle="{math.pi / 2}"')
    assert failed(sideways.write(tmp_path, "sideways.dipxml")) == set()


def test_a_silk_line_drawn_over_a_pad_fails_the_silk_gate(tmp_path: Path) -> None:
    pcb = base_board()
    pcb.shapes.append('<Shape Id="0" Type="Line" Layer="Top Silk" LineWidth="0.15"><Points>'
                      '<Point X="7" Y="10"/><Point X="9" Y="10"/></Points></Shape>')
    path = pcb.write(tmp_path)
    assert failed(path) == {"PCB-SILK"}
    assert {f.objects[1] for f in gate(path, "PCB-SILK").findings} == {"R1 pad 1", "R1 pad 2"}


# ------------------------------------------------------------------------- PCB-DIFFPAIR


def _pair(minus: list[tuple[object, ...]], names: tuple[str, str] = ("USB_DP", "USB_DM")) -> Pcb:
    """The base plus two nets between pads at x = 9 and x = 13; the plus net runs straight."""
    pcb = base_board()
    for refdes, at, pad, net in (("R3", (8, 15), 2, names[0]), ("R4", (14, 15), 1, names[0]),
                                 ("R5", (8, 17.5), 2, names[1]), ("R6", (14, 17.5), 1, names[1])):
        pcb.comp(refdes, "Chip", at, {pad: net}, silk=None)
    pcb.trace(names[0], [(9, 15), (13, 15, 0, 0.25)])
    pcb.trace(names[1], minus)
    return pcb


STRAIGHT = [(9, 17.5), (13, 17.5, 0, 0.25)]


@pytest.mark.parametrize("names", [("USB_DP", "USB_DM"), ("USBD+", "USBD-")])
def test_a_matched_pair_passes(tmp_path: Path, names: tuple[str, str]) -> None:
    path = _pair(STRAIGHT, names).write(tmp_path)
    assert failed(path) == set()
    assert gate(path, "PCB-DIFFPAIR").numbers["lengths_mm"] == {" / ".join(names): [4.0, 4.0]}


def test_a_pair_that_differs_in_length_fails_the_pair_gate(tmp_path: Path) -> None:
    detour = [(9, 17.5), (9, 18.7, 0, 0.25), (13, 18.7, 0, 0.25), (13, 17.5, 0, 0.25)]
    path = _pair(detour).write(tmp_path)
    assert failed(path) == {"PCB-DIFFPAIR"}
    finding = gate(path, "PCB-DIFFPAIR").findings[0]
    assert finding.objects == ("USB_DP", "USB_DM")
    assert (finding.measured, finding.limit) == (pytest.approx(2.4), 1.5)


def test_a_pair_on_different_layers_fails_the_pair_gate(tmp_path: Path) -> None:
    under = [(9, 17.5), (10, 17.5, 0, 0.25, "via"), (12, 17.5, 1, 0.25, "via"),
             (13, 17.5, 0, 0.25)]
    path = _pair(under).write(tmp_path)
    assert failed(path) == {"PCB-DIFFPAIR"}
    assert messages(gate(path, "PCB-DIFFPAIR")) == "layers differ: Top against Top+Bottom"


# ------------------------------------------------------------------------- PCB-CLEARANCE


@pytest.mark.parametrize(("net", "points", "said", "measured"), [
    ("+5V", [(7, 10), (7, 10.8, 0, 0.5), (11, 10.8, 0, 0.5)],
     "copper of two nets is closer than the DRC clearance", 0.05),
    ("+5V", [(7, 10), (7, 12, 0, 0.5), (11, 12, 0, 0.5), (11, 9, 0, 0.5)],
     "copper of two nets touches", 0.0),
    ("SIG", [(13, 10), (13, 19.8, 0, 0.25)],
     "copper is closer to the board edge than the trace clearance", 0.075),
    ("SIG", [(13, 10), (13, 21, 0, 0.25)], "copper is off the board", 0.0),
])
def test_copper_too_close_fails_the_clearance_gate(tmp_path, net, points, said, measured) -> None:
    pcb = base_board()
    pcb.trace(net, points)
    path = pcb.write(tmp_path)
    assert failed(path) == {"PCB-CLEARANCE"}
    result = gate(path, "PCB-CLEARANCE")
    assert said in messages(result)
    assert min(f.measured for f in result.findings if f.measured is not None) == \
        pytest.approx(measured, abs=1e-6)
    assert all(f.limit == 0.2 for f in result.findings)


@pytest.mark.parametrize(("y", "clear"), [(10.94997, True), (10.94, False)])
def test_a_gap_within_file_rounding_of_the_clearance_is_no_finding(tmp_path, y, clear) -> None:
    # DipTrace's own router leaves 0.19997 mm against a 0.2 mm rule: four decimals in the file.
    pcb = base_board()
    pcb.trace("+5V", [(7, 10), (7, y, 0, 0.5), (11, y, 0, 0.5)])
    assert ("PCB-CLEARANCE" not in failed(pcb.write(tmp_path))) is clear


def test_clearance_is_not_run_without_a_value_in_the_file(tmp_path: Path) -> None:
    path = tmp_path / "board.dipxml"
    path.write_bytes(re.sub(rb"<DRC>.*</DRC>", b"", base_board().xml()))
    result = gate(path, "PCB-CLEARANCE")
    assert result.status == "NOT_RUN" and "no DRC" in result.note


# ------------------------------------------------------------------------- PCB-NATIVE


def test_native_is_not_run_without_a_folder(tmp_path: Path) -> None:
    result = gate(base_board().write(tmp_path), "PCB-NATIVE")
    assert result.status == "NOT_RUN" and "--native" in result.note


@pytest.mark.parametrize(("options", "said"), [
    ({"drc": "fail"}, "DipTrace DRC is 'fail', required 'pass'"),
    ({"drc": "review_required"}, "required 'pass'"),
    ({"steps": ("drc",)}, "the run has no copper pour refill step"),
])
def test_native_fails_on_drc_findings_or_a_run_without_refill(tmp_path, options, said) -> None:
    path = base_board().write(tmp_path)
    result = gate(path, "PCB-NATIVE", native=native_board_run(tmp_path / "run", path, **options))
    assert result.status == "FAIL" and said in messages(result)


@pytest.mark.parametrize(("name", "saved"), [
    ("result.json", False), ("evidence.json", True), ("board.native-evidence.json", True),
])
def test_native_reads_the_tool_s_evidence_for_the_opened_or_the_saved_file(
        tmp_path: Path, name: str, saved: bool) -> None:
    path = base_board().write(tmp_path)
    run = native_board_run(tmp_path / "run", path, name=name, saved=saved)
    result = gate(path, "PCB-NATIVE", native=run)
    assert result.status == "PASS"
    assert (result.numbers["steps"], result.numbers["evidence"]) == (4, name)


@pytest.mark.parametrize(("errors", "saved", "status"), [
    (0, True, "PASS"),  # DipTrace's message could not be read; the saved board lists no error
    (3, True, "FAIL"),
    (0, False, "FAIL"),  # the board judged is the one the run opened: it carries no result
    (None, True, "FAIL"),  # saved without a DRC
])
def test_native_takes_the_drc_result_from_the_board_diptrace_saved(
        tmp_path: Path, errors: int | None, saved: bool, status: str) -> None:
    pcb = base_board()
    pcb.design_errors = errors
    path = pcb.write(tmp_path)
    run = native_board_run(tmp_path / "run", path, drc="review_required", saved=saved)
    result = gate(path, "PCB-NATIVE", native=run)
    assert result.status == status
    if errors:
        assert "left 3 error(s) in the board it saved" in messages(result)


def test_native_fails_on_a_run_of_another_file(tmp_path: Path) -> None:
    path = base_board().write(tmp_path)
    other = base_board(signal=False).write(tmp_path, "other.dipxml")
    result = gate(path, "PCB-NATIVE", native=native_board_run(tmp_path / "run", other))
    assert "made on another file" in messages(result)
    assert "cannot be read" in messages(gate(path, "PCB-NATIVE", native=tmp_path / "missing"))
