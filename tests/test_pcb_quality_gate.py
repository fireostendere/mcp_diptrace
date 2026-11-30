import hashlib
import json
import re
import shutil
from pathlib import Path

from makepcb import run_gates
from makepcb.synthetic import (
    base_board,
    board_schematic,
    complete_schematic,
    contract,
    native_board_run,
    native_schematic_run,
)

from diptrace_mcp import quality_gate
from scripts.pcb_quality_gate import check_order, parse_handoff

REFERENCE_BOARD = (Path(__file__).parents[1]
                   / "attiny85-arduino-clone/attiny85-arduino-clone-pcb.dipxml")
REFERENCE_SCHEMATIC = REFERENCE_BOARD.with_name("attiny85-arduino-clone.dchxml")


def test_parses_gates_and_shas():
    text = "\n".join(
        [
            "# PCB build handoff",
            "Current board SHA-256: `" + "a" * 64 + "`",
            "| Gate | Status | Evidence |",
            "|---|---|---|",
            "| 1. ERC | PASS | ok |",
            "| 2. Evidence | PENDING | todo |",
        ]
    )
    gates, shas = parse_handoff(text)
    assert gates == {1: ("ERC", "PASS"), 2: ("Evidence", "PENDING")}
    assert shas == {"current board": "a" * 64}


def test_pass_above_pending_is_violation():
    gates = {1: ("ERC", "PENDING"), 2: ("Routing", "PASS")}
    violations = check_order(gates)
    assert any("gate 2 (Routing) is PASS" in item for item in violations)


def test_monotonic_handoff_has_no_violations(tmp_path: Path):
    gates = {1: ("ERC", "PASS"), 2: ("Native DRC", "PENDING"), 3: ("Media", "PENDING")}
    assert check_order(gates) == []


def test_unknown_status_fails_closed():
    assert check_order({1: ("ERC", "probably fine")}) != []


def test_partial_gate_is_open_and_blocks_later_pass():
    assert check_order({1: ("Placement", "PARTIAL"), 2: ("Routing", "PASS")})


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _schematic_project(tmp_path: Path, *, native: bool = True) -> Path:
    """A project whose schematic passes every schematic gate, native run included."""
    schematic = complete_schematic().write(tmp_path, "board.dchxml")
    lines = [f"Design rules: `{contract(tmp_path).name}`",
             f"Input schematic SHA-256: `{_digest(schematic)}`",
             "| 1. Electrical checks | PENDING | todo |"]
    if native:
        native_schematic_run(tmp_path / "native-01", schematic)
        lines.insert(0, "Native evidence: `native-01`")
    (tmp_path / "PCB_BUILD.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    return tmp_path


def test_schematic_stage_needs_no_board_and_blocks_a_gate_that_did_not_run(tmp_path, capsys):
    project = _schematic_project(tmp_path, native=False)
    assert quality_gate.main([str(project), "--stage", "schematic"]) == 1
    out = capsys.readouterr().out
    blocked = out.split("BLOCKED:")[1]
    assert "board" not in blocked.split("All findings:")[0]
    assert "SCH-NATIVE NOT_RUN: no native acceptance folder given" in blocked
    assert "FAIL" not in out.split("BLOCKED:")[0]

    # --offline lets the gate that did not run through, and says what that is worth.
    assert quality_gate.main([str(project), "--stage", "schematic", "--offline"]) == 0
    out = capsys.readouterr().out
    assert "OFFLINE: SCH-NATIVE NOT_RUN" in out and "not an acceptance" in out


def test_schematic_stage_passes_a_schematic_that_passes_every_gate(tmp_path, capsys):
    project = _schematic_project(tmp_path)
    assert quality_gate.main([str(project), "--stage", "schematic"]) == 0
    out = capsys.readouterr().out
    assert out.count("PASS    SCH-") == 14
    assert "PASS: handoff consistent, schematic gates passed" in out and "OFFLINE" not in out
    # The default board stage still refuses a project without a board.
    assert quality_gate.main([str(project)]) == 1


def test_schematic_stage_blocks_a_failing_gate_and_names_its_first_finding(tmp_path, capsys):
    project = _schematic_project(tmp_path)
    schematic = complete_schematic(r1_marks={"RefDes": (0, 3), "Value": (0, -12)}).write(
        project, "board.dchxml")
    handoff = project / "PCB_BUILD.md"
    handoff.write_text(re.sub(r"`[0-9a-f]{64}`", f"`{_digest(schematic)}`", handoff.read_text()))
    assert quality_gate.main([str(project), "--stage", "schematic", "--offline"]) == 1
    out = capsys.readouterr().out
    # The native run was made on the earlier bytes, so it no longer vouches for this file.
    assert "SCH-NATIVE FAIL: 1 finding(s), first: " in out and "made on another file" in out
    # The label far from its part is a remark on the drawing: shown, not a reason to block.
    assert "REMARK  SCH-LABEL-OWNER" in out and "SCH-LABEL-OWNER FAIL" not in out


def test_a_remark_does_not_block_the_stage_and_is_listed(tmp_path, capsys):
    project = _schematic_project(tmp_path, native=False)
    schematic = complete_schematic(r1_marks={"RefDes": (0, 3), "Value": (0, -12)}).write(
        project, "board.dchxml")
    native_schematic_run(project / "native-01", schematic)
    handoff = project / "PCB_BUILD.md"
    handoff.write_text("Native evidence: `native-01`\n" + re.sub(
        r"`[0-9a-f]{64}`", f"`{_digest(schematic)}`", handoff.read_text()))
    assert quality_gate.main([str(project), "--stage", "schematic", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "CONSISTENT" and report["blocked"] == []
    assert [item.split(":")[0] for item in report["remarks"]] == ["SCH-LABEL-OWNER REMARK"]


def test_handoff_declares_stage_and_files(tmp_path, capsys):
    project = _schematic_project(tmp_path)
    (project / "candidates").mkdir()
    shutil.move(project / "board.dchxml", project / "candidates" / "board.dchxml")
    (project / "historical.dchxml").write_text("<protected/>", encoding="utf-8")
    handoff = project / "PCB_BUILD.md"
    handoff.write_text(
        "Gate stage: schematic\nInput schematic: `candidates/board.dchxml`\n"
        "Current board: <path>\nDesign rules: none\n" + handoff.read_text(encoding="utf-8"),
        encoding="utf-8",
    )
    assert quality_gate.parse_fields(handoff.read_text(encoding="utf-8")) == {
        "gate stage": "schematic",
        "input schematic": "candidates/board.dchxml",
        "native evidence": "native-01",
        "design rules": "rules.json",
    }

    # No flags: the declared candidate is gated, not the ambiguous root glob or a board.
    assert quality_gate.main([str(project)]) == 0
    assert "schematic gates passed" in capsys.readouterr().out
    text = handoff.read_text(encoding="utf-8")
    text = text.replace("Gate stage: schematic", "Gate stage: layout")
    handoff.write_text(text, encoding="utf-8")
    assert quality_gate.main([str(project)]) == 1
    assert "unknown Gate stage" in capsys.readouterr().out


def test_annotated_status_cells_block_instead_of_vanishing() -> None:
    text = (
        "| 6. Stackup | PASS | ok |\n"
        "| 7. Routing | FAIL (10 chains) | see notes |\n"
        "| 8. Pours | PASS* | *pending |\n"
        "| 9. Silk | **PASS** | ok |\n"
    )
    gates, _ = parse_handoff(text)
    assert sorted(gates) == [6, 7, 8, 9]
    assert gates[9][1] == "PASS"
    violations = check_order(gates)
    assert any("gate 7" in item for item in violations)
    assert any("gate 8" in item for item in violations)


def test_unrouted_gate_fails_when_one_trace_of_a_routed_net_is_removed(tmp_path) -> None:
    def unrouted(path: Path):
        return next(gate for gate in run_gates(path) if gate.id == "PCB-UNROUTED")

    assert unrouted(REFERENCE_BOARD).status == "PASS"

    text = REFERENCE_BOARD.read_text(encoding="utf-8")
    net = re.search(r"<Net [^>]*>(?:(?!</Net>).)*?<Name>VBUS</Name>.*?</Net>", text, flags=re.S)
    assert net is not None
    broken_net = re.sub(r"<Trace .*?</Trace>", "", net.group(0), count=1, flags=re.S)
    broken = tmp_path / "broken.dipxml"
    broken.write_text(text.replace(net.group(0), broken_net), encoding="utf-8")

    result = unrouted(broken)
    assert result.status == "FAIL"
    assert [finding.objects[0] for finding in result.findings] == ["VBUS"]
    assert "net is in 2 pieces" in result.findings[0].message


def _board_project(tmp_path: Path, board_source: Path | None = None) -> Path:
    board = tmp_path / "board-pcb.dipxml"
    if board_source is None:
        base_board().write(tmp_path, board.name)
        native_board_run(tmp_path / "native-pcb", board)
        schematic = board_schematic().write(tmp_path, "board.dchxml")
    else:
        shutil.copy(board_source, board)
        schematic = tmp_path / "board.dchxml"
        shutil.copy(REFERENCE_SCHEMATIC, schematic)
    (tmp_path / "PCB_BUILD.md").write_text(
        f"Current board SHA-256: `{_digest(board)}`\n"
        f"Input schematic SHA-256: `{_digest(schematic)}`\n"
        "Native evidence: native-pcb\n"
        "| 1. Electrical checks | PENDING | todo |\n"
    )
    return tmp_path


def test_board_stage_passes_a_board_that_passes_every_gate(tmp_path, capsys) -> None:
    assert quality_gate.main([str(_board_project(tmp_path))]) == 0
    out = capsys.readouterr().out
    assert out.count("PASS    PCB-") == 12 and "board gates passed" in out
    assert "Pending: gate 1 (Electrical checks)" in out


def test_board_stage_reports_every_gate_of_the_reference_board(tmp_path, capsys) -> None:
    project = _board_project(tmp_path, REFERENCE_BOARD)
    assert quality_gate.main([str(project), "--json"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "BLOCKED" and report["stage"] == "board"
    assert {gate["id"]: gate["status"] for gate in report["design_gates"]} == {
        "PCB-UNROUTED": "PASS", "PCB-ANGLES": "REMARK", "PCB-WIDTH": "FAIL", "PCB-VIAS": "PASS",
        "PCB-POUR": "PASS", "PCB-STITCH": "PASS", "PCB-SILK": "REMARK", "PCB-DIFFPAIR": "FAIL",
        "PCB-CLEARANCE": "PASS", "PCB-FAB": "PASS", "PCB-NETLIST": "PASS", "PCB-NATIVE": "FAIL",
    }
    counts = {gate["id"]: gate["numbers"]["findings"] for gate in report["design_gates"]}
    assert (counts["PCB-ANGLES"], counts["PCB-WIDTH"], counts["PCB-SILK"],
            counts["PCB-DIFFPAIR"]) == (10, 2, 18, 1)
    assert any(item.startswith("PCB-ANGLES REMARK: 10 finding(s), first: ")
               for item in report["remarks"])
    assert any(item.startswith("PCB-WIDTH FAIL: 2 finding(s), first: ")
               for item in report["blocked"])
    # The handoff names a native folder that does not exist: that is a failure, not a skip.
    assert any(item.startswith("PCB-NATIVE FAIL") and "cannot be read" in item
               for item in report["blocked"])
