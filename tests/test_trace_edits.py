"""makepcb.edits.v1 trace edits applied to a DipTrace board (apply_trace_edits)."""

from __future__ import annotations

import json
import math
import os
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from diptrace_mcp.adapters import build_snapshot
from diptrace_mcp.config import Settings
from diptrace_mcp.errors import ConnectivityRegressionError, DipTraceMcpError
from diptrace_mcp.operations import ApplyTraceEditsOperation
from diptrace_mcp.semantic_compiler import apply_semantic_operations
from diptrace_mcp.service import DipTraceService
from diptrace_mcp.xml_document import DipTraceDocument

PARTS = {"R1": (4, 4), "R2": (24, 4), "R3": (4, 14), "R4": (24, 14), "R5": (14, 10), "R6": (14, 6)}
BOTTOM = {"R6"}
# net -> (part, pad id) endpoints; pad 1 sits 1 mm left of the part, pad 2 1 mm right
NETS = {
    "A": [("R1", "2"), ("R2", "1")],
    "B": [("R3", "2"), ("R4", "1")],
    "C": [("R1", "1"), ("R3", "1")],
    "D": [("R2", "2"), ("R4", "2")],
    "E": [("R5", "1"), ("R5", "2")],
    "F": [("R6", "1"), ("R6", "2")],
}
# net -> traces: (Connected1 end, Connected2 end, points (x, y[, layer[, via style]]))
TRACES: dict[str, list[tuple[Any, Any, list[tuple[float, ...]]]]] = {
    # a detour to straighten
    "A": [(("R1", "2"), ("R2", "1"), [(5, 4), (8, 4), (8, 5), (10, 5), (10, 4), (23, 4)])],
    # starts in R3's pad, off its centre
    "B": [(("R3", "2"), ("R4", "1"), [(5.3, 14.3), (9, 18), (19, 18), (23, 14)])],
    # a via mark on a point of the run
    "C": [(("R1", "1"), ("R3", "1"), [(3, 4), (2, 5), (2, 8, 0, 0), (2, 13), (3, 14)])],
    "D": [(("R2", "2"), ("R4", "2"), [(25, 4), (27, 6), (27, 12), (25, 14)])],
}
LIBRARY = """
 <Library Type="DipTrace-ComponentLibrary" Units="mm">
  <Library Type="DipTrace-PatternLibrary" Units="mm">
   <PadStyles><PadStyle Name="SMD1" Type="Surface">
    <MainStack Shape="Rectangle" Width="1" Height="1" /></PadStyle></PadStyles>
   <Patterns><Pattern PatternStyle="Chip" Id="0" Mounting="SMD" Width="3" Height="1"
     Orientation="0" Type="Free"><Name>CHIP</Name><DefPad Style="SMD1" /><Pads>
    <Pad Id="1" Style="SMD1" X="-1" Y="0" Angle="0" Locked="N" Side="Top"><Number>1</Number></Pad>
    <Pad Id="2" Style="SMD1" X="1" Y="0" Angle="0" Locked="N" Side="Top"><Number>2</Number></Pad>
   </Pads></Pattern></Patterns>
  </Library>
 </Library>"""
SETTINGS = """
  <BoardOutline Locked="N" Selected="N"><Points><Point X="0" Y="0" /><Point X="30" Y="0" />
   <Point X="30" Y="20" /><Point X="0" Y="20" /></Points></BoardOutline>
  <Settings><Routing TraceWidth="0.25" TraceClearance="0.2" ViaSize="0.6" ViaHole="0.3" />
  </Settings>
  <CopperLayers><Lay Id="0" Type="Signal"><Name>Top</Name></Lay>
   <Lay Id="1" Type="Signal"><Name>Bottom</Name></Lay></CopperLayers>
  <ViaStyles><ViaStyle Id="0" Size="0.6" HoleSize="0.3"><Name>Default</Name></ViaStyle>
  </ViaStyles>
  <DRC CheckClearance="Y"><LayClearances>
   <LayClearance Lay="0" TraceToTrace="0.2" TraceToPad="0.2" />
   <LayClearance Lay="1" TraceToTrace="0.2" TraceToPad="0.2" /></LayClearances>
   <LaySizes><LaySize Lay="0" MinTrace="0.15" /><LaySize Lay="1" MinTrace="0.15" /></LaySizes>
  </DRC>"""


def _board() -> bytes:
    """A two-layer DipTrace 5.3-style board both this server and makePCB read."""
    part_ids = {name: str(k) for k, name in enumerate(PARTS)}
    net_ids = {name: str(k) for k, name in enumerate(NETS)}
    pad_net = {end: net for net, ends in NETS.items() for end in ends}
    components = "".join(
        f'<Component Id="{part_ids[name]}" PatternStyle="Chip" X="{x}" Y="{y}" '
        f'Side="{"Bottom" if name in BOTTOM else "Top"}" '
        f'Locked="N" Selected="N"><RefDes>{name}</RefDes><Name>R</Name><Pads>'
        + "".join(
            f'<Pad Id="{pad}" NetId="{net_ids[pad_net[(name, pad)]]}" />' for pad in ("1", "2")
        )
        + "</Pads></Component>"
        for name, (x, y) in PARTS.items()
    )
    nets = ""
    for name, ends in NETS.items():
        items = "".join(f'<Item Comp="{part_ids[p]}" Pad="{pad}" />' for p, pad in ends)
        traces = ""
        for k, (start, end, points) in enumerate(TRACES.get(name, [])):
            records = "".join(
                f'Connected{n}="Pad" Object{n}="{part_ids[part]}" SubObject{n}="{pad}" '
                f'Point{n}="-1" '
                for n, (part, pad) in (("1", start), ("2", end))
            )
            rows = ""
            for i, (x, y, *rest) in enumerate(points):
                layer, via = (*rest, 0, -1)[:2]
                tail = (
                    f'Lay="{layer}" Width="0.25" Jumper="0" Arc="N" ViaStyle="{via}" Selected="N" '
                    if i
                    else ""
                )
                rows += f'<Point Id="{i}" X="{x}" Y="{y}" {tail}/>'
            traces += (
                f'<Trace Id="{k}" {records}Group="-1" PairSeparateTrace="-1" Selected="N">'
                f"<Points>{rows}</Points></Trace>"
            )
        nets += (
            f'<Net Id="{net_ids[name]}" NetClass="0" Locked="N"><Name>{name}</Name>'
            f"<Pads>{items}</Pads><Traces>{traces}</Traces></Net>"
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        f'<Source Type="DipTrace-PCB" Version="5.3.0.3" Units="mm">{LIBRARY}<Board>{SETTINGS}'
        f"<Components>{components}</Components><Ratlines /><Nets>{nets}</Nets>"
        "<DifferentialPairs /></Board></Source>"
    ).encode()


def _document() -> DipTraceDocument:
    return DipTraceDocument.from_bytes(Path("board.dipxml"), _board())


def _apply(edits: list[dict[str, Any]]) -> DipTraceDocument:
    operation = ApplyTraceEditsOperation.model_validate({"edits": edits})
    result = apply_semantic_operations(_document(), [operation])
    # what is written reads again with the server's own reader
    reread = DipTraceDocument.from_bytes(Path("board.dipxml"), result.raw_bytes)
    assert build_snapshot(reread).board is not None
    return reread


def _traces(document: DipTraceDocument, net: str) -> list[ET.Element]:
    found = document.container.find(f"./Nets/Net[Name='{net}']/Traces")
    assert found is not None
    return found.findall("./Trace")


def _points(trace: ET.Element) -> list[tuple[float, float]]:
    return [(float(p.get("X", "")), float(p.get("Y", ""))) for p in trace.findall("Points/Point")]


STRAIGHTEN = {"net": "A", "layer": "Top", "width": 0.25,
              "old": [[8, 4], [8, 5], [10, 5], [10, 4]], "new": [[8, 4], [10, 4]]}  # fmt: skip


def test_replace_straightens_a_run_and_keeps_the_rest_of_the_trace() -> None:
    document = _apply([STRAIGHTEN])
    (trace,) = _traces(document, "A")
    assert _points(trace) == [(5, 4), (8, 4), (10, 4), (23, 4)]
    assert [p.get("Id") for p in trace.findall("Points/Point")] == ["0", "1", "2", "3"]
    first = trace.find("Points/Point")
    assert first is not None and first.get("Lay") is None  # the start point is untouched
    assert trace.get("Connected1") == "Pad" and trace.get("Object1") == "0"
    assert trace.get("SubObject2") == "1" and trace.get("Object2") == "1"


def test_a_run_given_the_other_way_round_is_the_same_edit() -> None:
    reverse = {**STRAIGHTEN, "old": STRAIGHTEN["old"][::-1], "new": STRAIGHTEN["new"][::-1]}
    assert _points(_traces(_apply([reverse]), "A")[0]) == [(5, 4), (8, 4), (10, 4), (23, 4)]


def test_an_end_in_a_pad_moves_onto_its_centre() -> None:
    edit = {"net": "B", "layer": "Top", "width": 0.25,
            "old": [[5.3, 14.3], [9, 18]], "new": [[5, 14], [5, 15], [8, 18], [9, 18]]}  # fmt: skip
    (trace,) = _traces(_apply([edit]), "B")
    assert _points(trace) == [(5, 14), (5, 15), (8, 18), (9, 18), (19, 18), (23, 14)]
    assert trace.get("Connected1") == "Pad" and trace.get("SubObject1") == "2"


def test_a_refused_edit_names_itself_and_refuses_the_whole_file() -> None:
    missing = {"net": "A", "layer": "Bottom", "width": 0.25,
               "old": [[8, 4], [8, 5]], "new": [[8, 4], [8, 5]]}  # fmt: skip
    with pytest.raises(DipTraceMcpError, match=r"Trace edit 1 \(replace A on Bottom") as caught:
        _apply([STRAIGHTEN, missing])
    assert caught.value.details["edit"] == 1
    off_pad = {"net": "B", "layer": "Top", "width": 0.25,
               "old": [[5.3, 14.3], [9, 18]], "new": [[6, 14], [9, 17], [9, 18]]}  # fmt: skip
    with pytest.raises(DipTraceMcpError, match="not onto the centre of the pad"):
        _apply([off_pad])
    via = {"net": "C", "layer": "Top", "width": 0.25,
           "old": [[2, 5], [2, 8], [2, 13]], "new": [[2, 5], [2, 13]]}  # fmt: skip
    with pytest.raises(DipTraceMcpError, match="passes a via"):
        _apply([via])


def test_remove_deletes_a_whole_trace() -> None:
    edit = {"op": "remove", "net": "D", "layer": "Top",
            "points": [[25, 14], [27, 12], [27, 6], [25, 4]]}  # fmt: skip
    document = _apply([edit])
    assert _traces(document, "D") == []
    ratline = document.container.find("./Ratlines/Ratline")
    assert ratline is not None and {ratline.get("Comp1"), ratline.get("Comp2")} == {"1", "3"}


def test_remove_of_a_middle_run_leaves_two_traces() -> None:
    edit = {"op": "remove", "net": "D", "layer": "Top", "points": [[27, 6], [27, 12]]}
    first, rest = _traces(_apply([edit]), "D")
    assert _points(first) == [(25, 4), (27, 6)] and _points(rest) == [(27, 12), (25, 14)]
    assert (first.get("Connected1"), first.get("Connected2")) == ("Pad", "Free")
    assert (rest.get("Connected1"), rest.get("Connected2")) == ("Free", "Pad")
    assert rest.get("Object2") == "3" and rest.get("Id") == "1"
    start = rest.find("Points/Point")
    assert start is not None and start.get("Width") == "0" and start.get("Id") == "0"


def test_remove_of_a_run_at_either_end_frees_that_end() -> None:
    head = {"op": "remove", "net": "D", "layer": "Top", "points": [[25, 4], [27, 6]]}
    (trace,) = _traces(_apply([head]), "D")
    assert _points(trace) == [(27, 6), (27, 12), (25, 14)]
    assert (trace.get("Connected1"), trace.get("Object1"), trace.get("Connected2")) == (
        "Free",
        "-1",
        "Pad",
    )
    start = trace.find("Points/Point")
    assert start is not None and start.get("Width") == "0"
    tail = {"op": "remove", "net": "D", "layer": "Top", "points": [[25, 14], [27, 12]]}
    (trace,) = _traces(_apply([tail]), "D")
    assert _points(trace) == [(25, 4), (27, 6), (27, 12)]
    assert (trace.get("Connected1"), trace.get("Connected2")) == ("Pad", "Free")


def _branched(end: tuple[float, float], point_index: int) -> DipTraceDocument:
    """Net A with a second trace from R2's pad 1 ending on trace 0 (DipTrace's T)."""
    root = ET.fromstring(_board())
    traces = root.find("./Board/Nets/Net[Name='A']/Traces")
    assert traces is not None
    branch = ET.SubElement(
        traces,
        "Trace",
        {"Id": "1", "Connected1": "Pad", "Object1": "1", "SubObject1": "1", "Point1": "-1",
         "Connected2": "Trace", "Object2": "0", "SubObject2": str(point_index),
         "Point2": str(point_index), "Group": "-1", "PairSeparateTrace": "-1"},
    )  # fmt: skip
    points = ET.SubElement(branch, "Points")
    ET.SubElement(points, "Point", {"Id": "0", "X": "23", "Y": "4"})
    ET.SubElement(
        points,
        "Point",
        {"Id": "1", "X": str(end[0]), "Y": str(end[1]), "Lay": "0", "Width": "0.25",
         "ViaStyle": "-1"},
    )  # fmt: skip
    return DipTraceDocument.from_bytes(Path("board.dipxml"), ET.tostring(root))


def _apply_to(document: DipTraceDocument, edits: list[dict[str, Any]]) -> DipTraceDocument:
    operation = ApplyTraceEditsOperation.model_validate({"edits": edits})
    result = apply_semantic_operations(document, [operation])
    return DipTraceDocument.from_bytes(Path("board.dipxml"), result.raw_bytes)


def test_a_trace_attached_by_point_index_is_kept_right_or_refused() -> None:
    # the T sits on a point the run passes: that run cannot be laid again
    with pytest.raises(DipTraceMcpError, match="meets the run at \\(8, 5\\)"):
        _apply_to(_branched((8, 5), 2), [STRAIGHTEN])
    # the T sits past the run, but the run's point count changes: its index would move
    with pytest.raises(DipTraceMcpError, match="attached to this trace by point index"):
        _apply_to(_branched((23, 4), 5), [STRAIGHTEN])
    # the same point count, but the T is on the run's end
    lower = {**STRAIGHTEN, "new": [[8, 4], [8, 4.5], [10, 4.5], [10, 4]]}
    with pytest.raises(DipTraceMcpError, match="attached to this trace by point index"):
        _apply_to(_branched((10, 4), 4), [lower])
    assert _points(_traces(_apply_to(_branched((23, 4), 5), [lower]), "A")[0])[3] == (10, 4.5)
    # the trace goes as a whole: the branch's end is left free
    whole = {"op": "remove", "net": "A", "layer": "Top",
             "points": [[5, 4], [8, 4], [8, 5], [10, 5], [10, 4], [23, 4]]}  # fmt: skip
    (branch,) = _traces(_apply_to(_branched((23, 4), 5), [whole]), "A")
    assert (branch.get("Connected2"), branch.get("Object2"), branch.get("Point2")) == (
        "Free",
        "-1",
        "-1",
    )


ADD = {"op": "add", "net": "E", "width": 0.2, "via": {"pad": 0.45, "drill": 0.2},
       "points": [[13, 10], [13, 12], [15, 12]], "layers": ["Top", "Bottom"]}  # fmt: skip


def test_add_draws_a_trace_with_a_via_where_the_layer_changes() -> None:
    document = _apply([ADD])
    (trace,) = _traces(document, "E")
    assert (trace.get("Connected1"), trace.get("Object1"), trace.get("SubObject1")) == (
        "Pad",
        "4",
        "1",
    )
    assert trace.get("Connected2") == "Free"
    points = trace.findall("Points/Point")
    assert [p.get("ViaStyle") for p in points[1:]] == ["1", "-1"]
    assert [p.get("Lay") for p in points[1:]] == ["0", "1"]
    style = document.container.find("./ViaStyles/ViaStyle[@Id='1']")
    assert style is not None and (style.get("Size"), style.get("HoleSize")) == ("0.45", "0.2")
    board = build_snapshot(document).board
    assert board is not None and len([v for v in board.vias if v.net_name == "E"]) == 1


def test_add_writes_an_end_via_as_a_static_via() -> None:
    tap = {**ADD, "points": [[15, 10], [16, 11]], "layers": ["Top"], "vias": [[16, 11]]}
    document = _apply([ADD, tap])
    assert len(document.container.findall("./ViaStyles/ViaStyle")) == 2  # one style, reused
    via = document.container.find("./Components/Component[@Type='Via']")
    assert via is not None and (via.get("X"), via.get("Y"), via.get("ViaStyle")) == (
        "16",
        "11",
        "1",
    )
    pad = via.find("Pads/Pad")
    assert pad is not None and pad.get("NetId") == "4"
    end = _traces(document, "E")[1].findall("Points/Point")[-1]
    assert end.get("ViaStyle") == "-1"


def test_remove_takes_the_vias_it_names() -> None:
    tap = {**ADD, "points": [[15, 10], [16, 11]], "layers": ["Top"], "vias": [[16, 11]]}
    gone = {"op": "remove", "net": "E", "vias": [[16, 11]]}
    document = _apply([ADD, tap, gone])
    assert document.container.find("./Components/Component[@Type='Via']") is None
    with pytest.raises(DipTraceMcpError, match=r"edit 1 .*no via at \(16, 12\)"):
        _apply([ADD, {**gone, "vias": [[16, 12]]}])
    with pytest.raises(DipTraceMcpError, match="trace point that stays"):
        _apply([ADD, {**gone, "vias": [[13, 12]]}])


def test_the_service_previews_and_commits_an_edits_file(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    board = workspace / "board.dipxml"
    board.write_bytes(_board())
    edits = workspace / "edits.json"
    edits.write_text(json.dumps({"schema": "makepcb.edits.v1", "edits": [STRAIGHTEN]}))
    service = DipTraceService(
        Settings(workspace=workspace, allowed_roots=(workspace,), state_dir=tmp_path / "state")
    )
    preview = service.apply_trace_edits(str(edits), path=str(board))
    transaction = preview["transaction"]
    assert transaction["status"] == "validated"
    committed = service.apply_trace_edits(
        str(edits),
        path=str(board),
        dry_run=False,
        expected_sha256=transaction["source_sha256"],
        txid=transaction["txid"],
    )
    assert committed["transaction"]["status"] == "committed"
    written = DipTraceDocument.load(board, 10_000_000)
    assert _points(_traces(written, "A")[0]) == [(5, 4), (8, 4), (10, 4), (23, 4)]

    remove = {"op": "remove", "net": "D", "layer": "Top",
              "points": [[25, 4], [27, 6], [27, 12], [25, 14]]}  # fmt: skip
    edits.write_text(json.dumps({"schema": "makepcb.edits.v1", "edits": [remove]}))
    with pytest.raises(ConnectivityRegressionError):  # the preview's review still guards
        service.apply_trace_edits(str(edits), path=str(board))
    edits.write_text(json.dumps({"schema": "other", "edits": []}))
    with pytest.raises(DipTraceMcpError, match="makepcb.edits.v1"):
        service.apply_trace_edits(str(edits), path=str(board))


MOVES = [
    {"op": "move", "ref": "R5", "dx": 1, "dy": 0, "rotate": 90, "about": [14, 10]},
    {"op": "move", "ref": "R6", "dx": 0, "dy": 0, "rotate": 90, "about": [13, 6]},
]


def test_move_turns_a_part_about_a_point_on_either_side() -> None:
    document = _apply(MOVES)
    part = document.container.find("./Components/Component[RefDes='R5']")
    assert part is not None and (part.get("X"), part.get("Y")) == ("15", "10")
    assert float(part.get("Angle", "")) == pytest.approx(math.pi / 2)
    board = build_snapshot(document).board
    assert board is not None
    refdes = {item.stable_id: item.refdes for item in board.components}
    pads = {(refdes[p.parent_id or ""], p.xml_id): p.position for p in board.pads}
    centre = {key: (round(at["x"], 4), round(at["y"], 4)) for key, at in pads.items() if at}
    assert centre[("R5", "1")] == (15, 9) and centre[("R5", "2")] == (15, 11)
    # a bottom part is mirrored in its own frame, then turned: Angle adds the same way
    assert centre[("R6", "1")] == (13, 8) and centre[("R6", "2")] == (13, 6)
    with pytest.raises(DipTraceMcpError, match=r"Trace edit 0 \(move R9\): no part R9"):
        _apply([{**MOVES[0], "ref": "R9"}])


# makePCB is a separate tool; the server never imports it. With MAKEPCB_SRC pointing at
# its src/ folder, these check that both sides make the same copper of the same edits.
if os.environ.get("MAKEPCB_SRC"):
    sys.path.insert(0, os.environ["MAKEPCB_SRC"])


def _copper(board: Any) -> tuple[Counter[tuple[Any, ...]], ...]:
    def key(p: tuple[float, float]) -> tuple[float, float]:
        return round(p[0], 4), round(p[1], 4)

    segments = Counter(
        (s.net, s.layer, round(s.width, 4), *sorted((key(s.a), key(s.b))))
        for s in board.segments
        if s.a != s.b
    )
    vias = Counter((p.net, key(p.at), round(p.hole, 4)) for p in board.pads if p.via and p.drilled)
    pads = Counter((p.owner, p.net, key(p.at)) for p in board.pads if not p.via)
    return segments, vias, pads


@pytest.mark.parametrize(
    "edits",
    [
        [STRAIGHTEN],
        [{**STRAIGHTEN, "old": STRAIGHTEN["old"][::-1], "new": STRAIGHTEN["new"][::-1]}],
        [{"net": "B", "layer": "Top", "width": 0.25,
          "old": [[5.3, 14.3], [9, 18]], "new": [[5, 14], [5, 15], [8, 18], [9, 18]]}],
        [ADD],
        [ADD, {**ADD, "points": [[15, 10], [16, 11]], "layers": ["Top"], "vias": [[16, 11]]}],
        [{"op": "remove", "net": "D", "layer": "Top", "points": [[27, 6], [27, 12]]}],
        MOVES,
    ],
)  # fmt: skip
def test_makepcb_applies_the_same_edits_to_the_same_copper(
    tmp_path: Path, edits: list[dict[str, Any]]
) -> None:
    cleanup = pytest.importorskip("makepcb.cleanup")
    reader = pytest.importorskip("makepcb.board_reader")
    source = tmp_path / "board.dipxml"
    source.write_bytes(_board())
    try:
        expected = cleanup.apply(reader.read_board(source), edits)
    except KeyError as missing:
        pytest.skip(f"this makePCB's apply has no {missing} edit")
    written = tmp_path / "written.dipxml"
    written.write_bytes(_apply(edits).raw_bytes)
    assert _copper(reader.read_board(written)) == _copper(expected)


def _apply_board(
    raw: bytes, edits: list[dict[str, Any]], *, allow: bool = False
) -> DipTraceDocument:
    operation = ApplyTraceEditsOperation.model_validate(
        {"edits": edits, "allow_connectivity_regression": allow}
    )
    result = apply_semantic_operations(
        DipTraceDocument.from_bytes(Path("board.dipxml"), raw), [operation]
    )
    return DipTraceDocument.from_bytes(Path("board.dipxml"), result.raw_bytes)


def test_pair_membership_is_the_boards_differential_pairs_not_pair_points() -> None:
    # DipTrace writes PairPoint on points of ordinary traces too (the KVM board: 1018 such points,
    # no pair)
    raw = _board().replace(b'Selected="N" />', b'Selected="N" PairPoint="1" PairSubPoint="0" />')
    (trace,) = _traces(_apply_board(raw, [STRAIGHTEN]), "A")
    assert _points(trace) == [(5, 4), (8, 4), (10, 4), (23, 4)]
    paired = _board().replace(
        b"<DifferentialPairs />",
        b'<DifferentialPairs><DifferentialPair Id="0" PosNet="0" NegNet="1" /></DifferentialPairs>',
    )
    with pytest.raises(DipTraceMcpError, match="differential pair"):
        _apply_board(paired, [STRAIGHTEN])


def test_a_remove_may_pass_a_via_mark_and_name_a_via_an_earlier_edit_took() -> None:
    # the run of C through its via mark at (2, 8): a replace may not move it, a remove takes it with
    # the run
    through = {"op": "remove", "net": "C", "layer": "Top", "points": [[2, 5], [2, 8], [2, 13]]}
    again = {"op": "remove", "net": "C", "vias": [[2, 8]]}
    document = _apply_board(_board(), [through, again], allow=True)
    assert all((2.0, 8.0) not in _points(t) for t in _traces(document, "C"))


def test_a_remove_that_cuts_a_net_needs_leave(tmp_path: Path) -> None:
    """A file split into writes under the per-write limit removes in one write what a later one
    routes again."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    board = workspace / "board.dipxml"
    board.write_bytes(_board())
    cut = {
        "op": "remove",
        "net": "D",
        "layer": "Top",
        "points": [[25, 4], [27, 6], [27, 12], [25, 14]],
    }
    edits = workspace / "edits.json"
    edits.write_text(json.dumps({"schema": "makepcb.edits.v1", "edits": [cut]}))
    service = DipTraceService(
        Settings(workspace=workspace, allowed_roots=(workspace,), state_dir=tmp_path / "state")
    )
    with pytest.raises(ConnectivityRegressionError):
        service.apply_trace_edits(str(edits), path=str(board))
    preview = service.apply_trace_edits(
        str(edits), path=str(board), allow_connectivity_regression=True
    )
    assert preview["transaction"]["status"] == "validated"


def test_an_edit_on_four_layers_names_its_through_vias_span() -> None:
    four = (
        _board()
        .replace(
            b'<Lay Id="1" Type="Signal"><Name>Bottom</Name></Lay>',
            b'<Lay Id="1" Type="Signal"><Name>Inner 1</Name></Lay>'
            b'<Lay Id="2" Type="Signal"><Name>Inner 2</Name></Lay>'
            b'<Lay Id="3" Type="Signal"><Name>Bottom</Name></Lay>',
        )
        .replace(b'Lay="1" Width', b'Lay="3" Width')
    )
    edit = {**ADD, "layers": ["Top", "Bottom"]}
    document = _apply_board(four, [edit], allow=True)
    style = next(
        s
        for s in document.container.findall("./ViaStyles/ViaStyle")
        if (s.get("Size"), s.get("HoleSize")) == ("0.45", "0.2")
    )
    assert (style.get("Lay1"), style.get("Lay2")) == ("0", "3")
