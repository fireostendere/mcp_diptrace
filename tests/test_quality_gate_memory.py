from pathlib import Path

from scripts.record_quality_gate_memory import append_event, event_id, render_event


def test_memory_event_is_idempotent_and_rag_readable(tmp_path: Path):
    report = {
        "captured_at": "2026-08-26T00:00:00+00:00",
        "project": "/work/dut-controller",
        "handoff": "/work/dut-controller/PCB_BUILD.md",
        "status": "BLOCKED",
        "gates": [{"number": 7, "status": "PARTIAL"}],
        "artifacts": {"board": {"path": "board.dipxml", "sha256": "abc"}},
        "design_gates": [
            {"id": "PCB-UNROUTED", "status": "FAIL",
             "findings": [{"message": "net is in 2 pieces"}]},
            {"id": "PCB-ANGLES", "status": "PASS", "findings": []},
        ],
        "blocked": ["PCB-UNROUTED FAIL: 1 finding(s), first: board: SIG: net is in 2 pieces"],
        "pending": ["gate 8 (Pours)"],
    }
    path = tmp_path / "memory.md"
    assert event_id(report)
    assert append_event(path, report)
    assert not append_event(path, report)
    text = path.read_text(encoding="utf-8")
    assert "PARTIAL" in text
    assert "- Design gates: PCB-UNROUTED=FAIL, PCB-ANGLES=PASS" in text
    assert "- `PCB-UNROUTED`: 1 finding(s), first: net is in 2 pieces" in text
    assert render_event(report).startswith("<!-- quality-gate-event:")
