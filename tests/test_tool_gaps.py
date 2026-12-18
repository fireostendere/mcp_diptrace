"""Tools added for the gaps the skills used to work around (review G1-G12)."""

from __future__ import annotations

import asyncio
import shutil
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import pytest

from diptrace_mcp.adapters import build_snapshot
from diptrace_mcp.config import Settings
from diptrace_mcp.external_adapters import ExternalJobManager
from diptrace_mcp.server import create_server
from diptrace_mcp.services.context import DocumentGateway, DocumentTarget
from diptrace_mcp.xml_document import DipTraceDocument

ROOT = Path(__file__).parents[1]
FIXTURES = Path(__file__).parent / "fixtures"
BOARD = ROOT / "attiny85-arduino-clone/attiny85-arduino-clone-pcb.dipxml"


class _Client:
    def __init__(self, tmp_path: Path, **settings: Any) -> None:
        self.workspace = tmp_path / "ws"
        self.workspace.mkdir(parents=True)
        shutil.copyfile(BOARD, self.workspace / "board.dipxml")
        shutil.copyfile(FIXTURES / "schematic.xml", self.workspace / "schematic.xml")
        self.server = create_server(
            Settings(
                workspace=self.workspace,
                allowed_roots=(self.workspace,),
                state_dir=tmp_path / "state",
                **settings,
            )
        )

    def call(self, tool: str, **arguments: Any) -> dict[str, Any]:
        result = asyncio.run(self.server.call_tool(tool, arguments))
        return result[1] if isinstance(result, tuple) else result.structuredContent

    def commit(self, tool: str, path: str, **arguments: Any) -> dict[str, Any]:
        sha = self.call("get_document_info", path=path)["document"]["sha256"]
        return self.call(tool, path=path, dry_run=False, expected_sha256=sha, **arguments)

    def board(self) -> Any:
        document = DipTraceDocument.load(self.workspace / "board.dipxml", 1 << 27)
        return build_snapshot(document).board


def test_copper_pours_are_deleted_and_recreated_with_stitching(tmp_path: Path) -> None:
    client = _Client(tmp_path)
    assert len(client.board().copper_pours) == 2
    stitched = len(client.board().vias)

    assert client.commit("delete_copper_pours", "board.dipxml", net="GND")["written"] is True
    assert client.board().copper_pours == []
    unstitched = len(client.board().vias)
    assert unstitched < stitched  # the net's free stitching vias went with it

    added = client.commit("add_copper_pours", "board.dipxml", net="GND", stitch_pitch_mm=2.0)
    assert added["written"] is True
    assert any("native" in item for item in added["limitations"])
    board = client.board()
    assert {pour.attributes["Spoke"] for pour in board.copper_pours} == {"4 spoke"}
    assert len(board.copper_pours) == 2
    assert len(board.vias) > unstitched


def test_delete_copper_pours_reports_a_missing_pour(tmp_path: Path) -> None:
    result = _Client(tmp_path).call("delete_copper_pours", path="board.dipxml", net="VBUS")
    assert result["error"]["code"] == "OBJECT_NOT_FOUND"


def test_delete_parts_removes_an_unwired_part_and_its_net_membership(tmp_path: Path) -> None:
    client = _Client(tmp_path)
    parts = client.call(
        "query_objects", path="schematic.xml", selector={"refdes": ["R1"]}, offset=0, limit=5
    )["result"]["items"]
    selector = {"ids": [item["stable_id"] for item in parts if item["kind"] == "part"]}

    assert client.commit("delete_parts", "schematic.xml", selector=selector)["written"] is True

    text = (client.workspace / "schematic.xml").read_text(encoding="utf-8")
    assert "<RefDes>R1</RefDes>" not in text
    assert 'Item Part="0"' not in text


def test_delete_net_labels_removes_only_the_annotation(tmp_path: Path) -> None:
    client = _Client(tmp_path)
    assert client.commit("add_net_label", "schematic.xml", net="VCC", x=10, y=10)["written"]
    assert client.commit("delete_net_labels", "schematic.xml", net="VCC")["written"] is True
    again = client.call("delete_net_labels", path="schematic.xml", net="VCC")
    assert again["error"]["code"] == "OBJECT_NOT_FOUND"
    nets = client.call("list_nets", path="schematic.xml")
    assert "VCC" in str(nets)




def test_native_check_obeys_policy_and_document_kind(tmp_path: Path) -> None:
    arguments = {"check": "pcb_acceptance", "diptrace_root": str(tmp_path)}
    denied = _Client(tmp_path / "a", active_policy="read_only").call(
        "run_native_check", path="board.dipxml", **arguments
    )
    assert denied["error"]["code"] == "SAFETY_GATE"
    wrong = _Client(tmp_path / "b").call("run_native_check", path="schematic.xml", **arguments)
    assert wrong["ok"] is False


@pytest.mark.parametrize('suffix', ['.dch', '.dip'])
def test_native_binary_export_guarded_without_xml_parse(tmp_path, monkeypatch, suffix):
    monkeypatch.setattr(ExternalJobManager, '_launch_worker', lambda self, record, **kwargs: record)
    client = _Client(tmp_path)
    (client.workspace / ('binary' + suffix)).write_bytes(b'\x00binary, not XML')
    result = client.call('run_native_check', check='xml_export', path='binary' + suffix,
                         diptrace_root=str(tmp_path))
    assert result['ok'] is True
    assert result['document']['source_type'].startswith('native-')
    assert result['document']['version'] == 'unknown'
    command = result['job']['command']
    assert Path(command[command.index('--project') + 1]).read_bytes() == b'\x00binary, not XML'
    outside = tmp_path / ('outside' + suffix)
    outside.write_bytes(b'\x00binary')
    denied = client.call('run_native_check', check='xml_export', path=str(outside),
                         diptrace_root=str(tmp_path))
    assert denied['ok'] is False
    xml = client.call('run_native_check', check='xml_export', path='board.dipxml',
                      diptrace_root=str(tmp_path))
    assert xml['ok'] is False


def test_native_check_rejects_live_target_before_parsing(tmp_path, monkeypatch):
    client = _Client(tmp_path)
    monkeypatch.setattr(DocumentGateway, 'resolve_target',
                        lambda *args: DocumentTarget(client.workspace / 'missing.dip', 'live'))
    result = client.call('run_native_check', check='xml_export', path='missing.dip',
                         diptrace_root=str(tmp_path))
    assert result['ok'] is False
    assert 'live session' in result['error']['message']


@pytest.mark.parametrize(('check', 'path', 'hashes'), [
    ('schematic_acceptance', 'schematic.xml', ['a' * 64, 'b' * 64]),
    ('schematic_erc', 'schematic.xml', ['a' * 64]),
    ('xml_export', 'native.dch', ['a' * 64]),
])
def test_public_native_check_forwards_only_explicit_approvals(
    tmp_path, monkeypatch, check, path, hashes,
):
    monkeypatch.setattr(ExternalJobManager, '_launch_worker', lambda self, record, **kw: record)
    client = _Client(tmp_path)
    (client.workspace / 'native.dch').write_bytes(b'not XML')
    result = client.call('run_native_check', check=check, path=path,
                         diptrace_root=str(tmp_path), startup_dialog_sha256=hashes)
    assert result['ok'] is True
    command = result['job']['command']
    assert command[-len(hashes) * 2:] == [
        arg for digest in hashes for arg in ('--startup-dialog-sha256', digest)]
    omitted = client.call('run_native_check', check=check, path=path, diptrace_root=str(tmp_path))
    assert '--startup-dialog-sha256' not in omitted['job']['command']


@pytest.mark.parametrize(('check', 'path', 'hashes'), [
    ('schematic_erc', 'schematic.xml', ['A' * 64]),
    ('schematic_erc', 'schematic.xml', [123]),
    ('schematic_erc', 'schematic.xml', ['a' * 64] * 9),
    ('schematic_erc', 'schematic.xml', 'a' * 64),
    ('pcb_acceptance', 'board.dipxml', ['a' * 64]),
    ('xml_export', 'native.dch', ['a' * 64, 'b' * 64]),
])
def test_public_native_check_rejects_invalid_or_unsupported_approvals(
    tmp_path, monkeypatch, check, path, hashes,
):
    monkeypatch.setattr(ExternalJobManager, '_launch_worker',
                        lambda *args, **kw: pytest.fail('must not launch'))
    client = _Client(tmp_path)
    (client.workspace / 'native.dch').write_bytes(b'not XML')
    result = client.call('run_native_check', check=check, path=path,
                         diptrace_root=str(tmp_path), startup_dialog_sha256=hashes)
    assert result['ok'] is False


@pytest.mark.skipif(sys.platform == "win32", reason="would start the real helper on Windows")
def test_native_check_job_records_the_helper_verdict(tmp_path: Path) -> None:
    client = _Client(tmp_path)
    (client.workspace / "native.dip").write_bytes(b"not a real native board")
    started = client.call(
        "run_native_check",
        check="xml_export",
        path="native.dip",
        diptrace_root=str(tmp_path / "no-diptrace-here"),
        timeout_seconds=30,
    )
    jobid = started["job"]["jobid"]
    for _ in range(300):
        status = client.call("get_job_status", jobid=jobid)["result"]["job"]
        if status["status"] in {"completed", "failed", "cancelled"}:
            break
        time.sleep(0.2)
    assert status["status"] == "completed"
    assert status["result"]["helper_passed"] is False  # there is no DipTrace to drive
    assert status['result']['execution_status'] == 'finished'
    assert status['result']['acceptance_decision'] == 'not_evaluated'
    assert 'log.txt' in status['result']['output_files']
    log = Path(status['result']['output_directory']) / 'log.txt'
    assert 'native XML export requires Windows' in log.read_text()


def test_board_outline_is_replaced_only_when_everything_stays_inside(tmp_path: Path) -> None:
    client = _Client(tmp_path)
    too_small = [{"x": 0, "y": 0}, {"x": 5, "y": 0}, {"x": 5, "y": 5}, {"x": 0, "y": 5}]
    refused = client.call("set_board_outline", path="board.dipxml", points=too_small)
    assert refused["ok"] is False

    assert client.commit("delete_copper_pours", "board.dipxml", net="GND")["written"] is True
    larger = [{"x": -1, "y": -1}, {"x": 44, "y": -1}, {"x": 44, "y": 15}, {"x": -1, "y": 15}]
    assert client.commit("set_board_outline", "board.dipxml", points=larger)["written"] is True
    assert client.board().outline["bbox"] == {
        "min_x": -1.0,
        "min_y": -1.0,
        "max_x": 44.0,
        "max_y": 15.0,
    }


def _wires(client: _Client, net: str) -> list[dict[str, Any]]:
    found = client.call(
        "query_objects", path="schematic.xml", selector={"kinds": ["wire"], "nets": [net]}
    )
    return found["result"]["items"]


def test_merge_nets_moves_schematic_pins_and_wires(tmp_path: Path) -> None:
    client = _Client(tmp_path)
    free = {"type": "Free"}
    for net, pin, y in (("VCC", 0, 20), ("SIGNAL", 1, 40)):
        start = {"type": "Pin", "refdes": "R1", "pin": pin}
        line = [{"x": 10, "y": y}, {"x": 40, "y": y}]
        added = client.commit(
            "add_wire", "schematic.xml", net=net, points=line, start=start, end=free
        )
        assert added["written"] is True
    main = _wires(client, "SIGNAL")[0]["stable_id"]
    stub = [{"x": 25, "y": 50}, {"x": 25, "y": 40}]
    on_main = {"type": "Wire", "wire_id": main}
    assert client.commit(
        "add_wire", "schematic.xml", net="SIGNAL", points=stub, start=free, end=on_main
    )["written"]

    merged = client.commit("merge_nets", "schematic.xml", target="VCC", sources=["SIGNAL"])

    assert merged["written"] is True
    root = ET.parse(client.workspace / "schematic.xml").getroot()
    (net,) = root.iter("Net")
    assert net.findtext("Name") == "VCC"
    assert len(net.findall("Pins/Item")) == 4
    assert {pin.get("NetId") for pin in root.iter("Pin")} == {"0", "-1"}
    wires = {wire.get("Id"): wire for wire in net.findall("Wires/Wire")}
    assert sorted(wires) == ["0", "1", "2"]
    # the stub follows the wire it hangs on to that wire's new Id, in the net it is now in
    assert (wires["2"].get("Connected2"), wires["2"].get("Object2")) == ("Wire", "1")
    assert wires["2"].get("Bus2") == "0"


_PAIRS = """<DifferentialPairs>
<DifferentialPair Id="0" NetClass="0" PosNet="5" NegNet="6"><Name>TPS_L</Name></DifferentialPair>
<DifferentialPair Id="1" NetClass="0" PosNet="2" NegNet="1"><Name>USB_D</Name>
<PadPoints><PadPoint Id="0" PosComp="18" PosPad="1" NegComp="18" NegPad="1" />
<PadPoint Id="1" PosComp="6" PosPad="3" NegComp="6" NegPad="2" /></PadPoints>
<Segments><Segment PosTrace="0" NegTrace="0" StartPoint="0" EndPoint="1" /></Segments>
</DifferentialPair></DifferentialPairs>"""


def _paired_board(tmp_path: Path) -> tuple[_Client, Path]:
    client = _Client(tmp_path)
    path = client.workspace / "board.dipxml"
    text = path.read_text(encoding="utf-8")
    assert "<DifferentialPairs />" in text
    path.write_text(text.replace("<DifferentialPairs />", _PAIRS), encoding="utf-8")
    return client, path


def test_merge_nets_moves_board_copper_and_removes_the_pair_of_a_net_that_went(
    tmp_path: Path,
) -> None:
    client, path = _paired_board(tmp_path)

    merged = client.commit("merge_nets", "board.dipxml", target="USB_D+", sources=["TPS_L1"])

    assert merged["written"] is True
    root = ET.parse(path).getroot()
    nets = {net.findtext("Name"): net for net in root.iter("Net")}
    assert "TPS_L1" not in nets
    assert len(nets["USB_D+"].findall("Pads/Item")) == 4
    assert [trace.get("Id") for trace in nets["USB_D+"].findall("Traces/Trace")] == ["0", "1"]
    assert not [pad for pad in root.iter("Pad") if pad.get("NetId") == "5"]
    (pair,) = root.iter("DifferentialPair")
    assert (pair.findtext("Name"), pair.get("Id")) == ("USB_D", "0")
    assert pair.find("Segments") is None  # a trace came that its Segments do not know
    traces = [trace for trace in client.board().traces if trace.net_name == "USB_D+"]
    assert len(traces) == 2


def test_merge_nets_accepts_a_named_review_check_and_no_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from diptrace_mcp.findings import Finding
    from diptrace_mcp.services import semantic_engine

    client, _path = _paired_board(tmp_path)
    real = semantic_engine.run_checks

    def longer_pair(snapshot: Any, **kwargs: Any) -> Any:
        findings, *rest = real(snapshot, **kwargs)
        assert snapshot.board is not None
        if "TPS_L1" not in {net.label for net in snapshot.board.nets}:  # the merged board
            findings = [
                *findings,
                *(  # two: the merge takes the pair of TPS_L1 and its own error away
                    Finding(
                        finding_id=f"finding_0123456789abcde{number}",
                        check_id="diff_pair.max_uncoupled_length",
                        category="signal_integrity",
                        severity="error",
                        confidence=1.0,
                        title="pair",
                        explanation="USB_D: measured 12 mm; required 10.",
                    )
                    for number in range(2)
                ),
            ]
        return (findings, *rest)

    monkeypatch.setattr(semantic_engine, "run_checks", longer_pair)
    merge = {"target": "USB_D+", "sources": ["TPS_L1"]}

    refused = client.call("merge_nets", path="board.dipxml", **merge)
    assert "signal_integrity" in refused["error"]["details"]["regressions"]
    other = client.call("merge_nets", path="board.dipxml", accept_checks=["pcb.x"], **merge)
    assert "regressions" in other["error"]["details"]
    merged = client.commit(
        "merge_nets", "board.dipxml", accept_checks=["diff_pair.max_uncoupled_length"], **merge
    )
    assert merged["written"] is True


def test_delete_parts_on_a_board_wants_the_copper_gone_and_takes_pad_points(
    tmp_path: Path,
) -> None:
    client, path = _paired_board(tmp_path)

    held = client.call("delete_parts", path="board.dipxml", selector={"refdes": ["U2"]})
    assert held["error"]["code"] == "VALIDATION_ERROR"
    assert "remove that copper first" in held["error"]["message"]

    gone = client.commit("delete_parts", "board.dipxml", selector={"refdes": ["GNDV1"]})

    assert gone["written"] is True
    root = ET.parse(path).getroot()
    assert "GNDV1" not in [item.findtext("RefDes") for item in root.iter("Component")]
    assert not [item for item in root.iter("Item") if item.get("Comp") == "18"]
    pair = next(item for item in root.iter("DifferentialPair") if item.findtext("Name") == "USB_D")
    assert [(point.get("Id"), point.get("PosComp")) for point in pair.iter("PadPoint")] == [
        ("0", "6")
    ]
    assert pair.find("Segments") is None


def test_delete_parts_frees_a_trace_end_that_another_trace_goes_on_from(tmp_path: Path) -> None:
    from diptrace_mcp.operations import parse_semantic_operations
    from diptrace_mcp.semantic_compiler import apply_semantic_operations

    def deleted(traces: str) -> ET.Element:
        client, path = _paired_board(tmp_path / str(len(traces)))
        root = ET.parse(path).getroot()
        # GNDV1 (component 18) has no copper of its own: the traces go into any routed net
        holder = next(item for item in root.iter("Traces") if len(item))
        first = len(holder)
        for number, trace in enumerate(ET.fromstring(f"<T>{traces}</T>")):
            trace.set("Id", str(first + number))
            holder.append(trace)
        ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)
        document = DipTraceDocument.load(path, 1 << 27)
        operations = parse_semantic_operations(
            [{"kind": "delete_parts", "selector": {"kinds": ["component"], "refdes": ["GNDV1"]}}]
        )
        return ET.fromstring(apply_semantic_operations(document, operations).raw_bytes)

    to_pad = (
        '<Trace Connected1="Free" Object1="-1" SubObject1="-1" Point1="-1" Connected2="Pad"'
        ' Object2="18" SubObject2="1" Point2="-1"><Points><Point Id="0" X="1" Y="1" />'
        '<Point Id="1" X="2" Y="1" Lay="0" Width="0.25" /></Points></Trace>'
    )
    onward = (
        '<Trace Connected1="Free" Object1="-1" SubObject1="-1" Point1="-1" Connected2="Free"'
        ' Object2="-1" SubObject2="-1" Point2="-1"><Points><Point Id="0" X="3" Y="1" />'
        '<Point Id="1" X="2" Y="1" Lay="0" Width="0.25" /></Points></Trace>'
    )
    with pytest.raises(Exception, match="remove that copper first"):
        deleted(to_pad)
    root = deleted(to_pad + onward)
    assert "GNDV1" not in [item.findtext("RefDes") for item in root.iter("Component")]
    assert not [
        trace
        for trace in root.iter("Trace")
        for end in ("1", "2")
        if (trace.get(f"Connected{end}"), trace.get(f"Object{end}")) == ("Pad", "18")
    ]


def test_a_copper_pour_takes_a_new_boundary_and_a_wrong_box_is_refused(tmp_path: Path) -> None:
    from diptrace_mcp.errors import ObjectNotFoundError
    from diptrace_mcp.operations import SetCopperPourBoundaryOperation
    from diptrace_mcp.semantic_compiler import apply_semantic_operations

    client = _Client(tmp_path)
    document = DipTraceDocument.load(client.workspace / "board.dipxml", 1 << 27)
    pour = client.board().copper_pours[0]
    box = [pour.bbox["min_x"], pour.bbox["min_y"], pour.bbox["max_x"], pour.bbox["max_y"]]
    layer = next(
        item.findtext("./Name") or ""
        for item in document.container.findall("./CopperLayers/Lay")
        if item.get("Id") == pour.layer
    )
    points = [{"x": 1.0, "y": 1.0}, {"x": 3.0, "y": 1.0}, {"x": 3.0, "y": 2.5}]

    result = apply_semantic_operations(
        document,
        [SetCopperPourBoundaryOperation(net="GND", layer=layer, box=box, points=points)],
    )
    document = DipTraceDocument.from_bytes(document.path, result.raw_bytes)
    moved = [
        item
        for item in build_snapshot(document).board.copper_pours
        if item.layer == pour.layer
    ]
    assert [(item.bbox["min_x"], item.bbox["max_y"]) for item in moved] == [(1.0, 2.5)]

    with pytest.raises(ObjectNotFoundError):  # that box is gone now
        apply_semantic_operations(
            document,
            [SetCopperPourBoundaryOperation(net="GND", layer=layer, box=box, points=points)],
        )


def test_a_nets_trace_ids_follow_their_order_and_the_ends_that_name_them_follow() -> None:
    import xml.etree.ElementTree as ET
    from types import SimpleNamespace

    from diptrace_mcp.trace_edits import _number_traces

    root = ET.fromstring(
        '<Board><Nets><Net Id="7"><Traces>'
        '<Trace Id="0" Connected1="Pad" Connected2="Pad"/>'
        '<Trace Id="2" Connected1="Pad" Connected2="Trace" Object2="7" SubObject2="3" Point2="1"/>'
        '<Trace Id="3" Connected1="Pad" Connected2="Trace" Object2="7" SubObject2="1" Point2="0"/>'
        "</Traces></Net></Nets></Board>"
    )
    assert _number_traces(SimpleNamespace(container=root)) == 1  # type: ignore[arg-type]
    traces = root.findall("./Nets/Net/Traces/Trace")
    assert [item.get("Id") for item in traces] == ["0", "1", "2"]
    assert traces[1].get("SubObject2") == "2"  # it named trace 3, which is now trace 2
    assert traces[2].get("Connected2") == "Free"  # it named a trace that is gone
    assert _number_traces(SimpleNamespace(container=root)) == 0  # type: ignore[arg-type]
