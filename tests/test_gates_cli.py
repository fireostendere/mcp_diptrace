"""The command: one line per gate, the findings, and an exit code that cannot be misread."""

from __future__ import annotations

import json
from pathlib import Path

from gates_synthetic import base_board, base_schematic, native_schematic_run

from diptrace_mcp.gates import Finding, GateResult, blocking, main, run_gates


def test_not_run_blocks_unless_offline_and_offline_says_so(tmp_path: Path, capsys) -> None:
    path = base_schematic().write(tmp_path)
    assert main([str(path)]) == 1
    out = capsys.readouterr().out
    assert "NOT_RUN SCH-NATIVE" in out and "FAIL: 9 gates, 0 failed, 1 not run" in out
    assert "OFFLINE" not in out

    assert main([str(path), "--offline"]) == 0
    out = capsys.readouterr().out
    assert "PASS: 9 gates, 0 failed, 1 not run" in out
    assert "OFFLINE: SCH-NATIVE not run and let through; this is not an acceptance" in out


def test_a_complete_run_passes_without_the_offline_note(tmp_path: Path, capsys) -> None:
    path = base_schematic().write(tmp_path)
    native = native_schematic_run(tmp_path / "native", path)
    assert main([str(path), "--native", str(native), "--offline"]) == 0
    out = capsys.readouterr().out
    assert out.count("PASS    SCH-") == 9 and "PASS: 9 gates, 0 failed, 0 not run" in out
    assert "OFFLINE" not in out


def test_a_failing_gate_fails_offline_too_and_prints_its_findings(tmp_path: Path, capsys) -> None:
    path = base_board(supply_width=0.25).write(tmp_path)
    assert main([str(path), "--offline"]) == 1
    lines = capsys.readouterr().out.splitlines()
    assert lines[2].startswith("FAIL    PCB-WIDTH")
    assert "PCB-WIDTH: Top: +5V, trace +5V #0: 2 segment(s), 10.3 mm, are narrower than " \
        "0.50 mm (house default for a supply net) at (1.73, 7.50) [0.250, limit 0.5]" in lines
    assert lines[-2] == "FAIL: 10 gates, 1 failed, 1 not run"


def test_json_output_and_the_rules_option(tmp_path: Path, capsys) -> None:
    path = base_board().write(tmp_path)
    rules = tmp_path / "rules.json"
    rules.write_text(json.dumps({"nets": {"+5V": 2.0}}))
    assert main([str(path), "--rules", str(rules), "--json", "--offline"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert (report["verdict"], report["offline"], report["not_run"]) == (
        "FAIL", True, ["PCB-NATIVE"])
    width = next(g for g in report["gates"] if g["id"] == "PCB-WIDTH")
    assert width["status"] == "FAIL" and width["limits"]["source"] == "IPC-2221"
    assert width["findings"][0]["objects"] == ["+5V", "trace +5V #0"]


def test_a_file_that_is_no_schematic_or_board_is_an_error_not_a_pass(tmp_path, capsys) -> None:
    library = tmp_path / "library.xml"
    library.write_text('<Source Type="DipTrace-ComponentLibrary" Version="5.3" Units="mm"/>')
    assert main([str(library), "--offline"]) == 2
    assert main([str(tmp_path / "missing.dchxml")]) == 2
    assert capsys.readouterr().err.count("ERROR:") == 2


def test_the_kind_comes_from_the_content_not_from_the_name(tmp_path: Path) -> None:
    path = base_board().write(tmp_path, "export.xml")
    assert run_gates(path)[0].id == "PCB-UNROUTED"


def test_blocking_and_finding_order() -> None:
    gate = GateResult("X", "x")
    gate.add(Finding("sheet 2", ("b",), "m"))
    gate.add(Finding("sheet 1", ("z",), "m"))
    gate.add(Finding("sheet 1", ("a",), "m", at=(1.0, 2.0), measured=0.07, limit=1.0))
    assert [f.objects for f in gate.close().findings] == [("a",), ("z",), ("b",)]
    assert gate.findings[0].line() == "sheet 1: a: m at (1.00, 2.00) [0.070, limit 1]"
    idle = GateResult("Y", "y", status="NOT_RUN").close()
    assert (gate.status, idle.status) == ("FAIL", "NOT_RUN")
    assert blocking([gate, idle]) == [gate, idle] and blocking([gate, idle], offline=True) == [gate]
