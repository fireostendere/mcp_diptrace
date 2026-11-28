"""Run every gate of a file's kind and print or return the results.

    python -m diptrace_mcp.gates <file.dchxml|file.dipxml> [--native <folder>]
                                 [--rules <file.json>] [--json] [--offline]

A gate either blocks or remarks. A blocking gate looks for what can stop the circuit or
the board from working; its finding is a FAIL. A remarking gate looks at how the drawing
reads; its finding is a REMARK, printed and counted but never a reason to stop.

Exit 0 only when no gate FAILs and none is NOT_RUN. ``--offline`` lets NOT_RUN pass,
and the output says so: an offline pass is not an acceptance. Exit 1 when a gate stops
the file, 2 when the file cannot be read at all.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from ..errors import DipTraceMcpError
from ..xml_document import DipTraceDocument
from .board_gates import run_board_gates
from .model import GateResult
from .schematic_gates import run_schematic_gates
from .schematic_reader import MAX_XML_BYTES


def run_gates(
    path: Path, *, native: Path | None = None, rules: Path | None = None
) -> list[GateResult]:
    """All gates for one export; the kind comes from the file, not from its name."""
    kind = DipTraceDocument.load(path, MAX_XML_BYTES).source_type
    if kind == "DipTrace-Schematic":
        return run_schematic_gates(path, native, rules)
    if kind == "DipTrace-PCB":
        return run_board_gates(path, native, rules)
    raise ValueError(f"{path} is a {kind!r} export; the gates read schematics and boards")


def blocking(results: list[GateResult], *, offline: bool = False) -> list[GateResult]:
    """The gates that stop a stage: every FAIL, and every NOT_RUN unless offline."""
    stop = {"FAIL"} if offline else {"FAIL", "NOT_RUN"}
    return [gate for gate in results if gate.status in stop]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m diptrace_mcp.gates", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("file", type=Path, help="schematic (.dchxml) or board (.dipxml) export")
    parser.add_argument("--native", type=Path, help="folder of a native acceptance run")
    parser.add_argument("--rules", type=Path,
                        help="JSON of the project: the 'schematic' contract for SCH-RULES, "
                        "the 'nets' currents for PCB-WIDTH")
    parser.add_argument("--json", action="store_true", help="print one JSON document")
    parser.add_argument("--offline", action="store_true",
                        help="let NOT_RUN gates pass; the result is then not an acceptance")
    args = parser.parse_args(argv)
    try:
        results = run_gates(args.file, native=args.native, rules=args.rules)
    except (OSError, ValueError, DipTraceMcpError) as error:
        print(f"ERROR: {args.file}: {error}", file=sys.stderr)
        return 2
    stopped = blocking(results, offline=args.offline)
    skipped = [gate.id for gate in results if gate.status == "NOT_RUN"]
    verdict = "FAIL" if stopped else "PASS"
    if args.json:
        print(json.dumps({
            "file": str(args.file), "verdict": verdict, "offline": args.offline,
            "not_run": skipped, "gates": [gate.to_dict() for gate in results],
        }, ensure_ascii=False, indent=1))
        return 1 if stopped else 0
    for gate in results:
        print(gate.line())
    for gate in results:
        for finding in gate.findings:
            print(f"{gate.id}: {finding.line()}")
    print(f"{verdict}: {len(results)} gates, "
          f"{sum(g.status == 'FAIL' for g in results)} failed, "
          f"{sum(g.status == 'REMARK' for g in results)} with remarks, {len(skipped)} not run")
    if args.offline and skipped:
        print(f"OFFLINE: {', '.join(skipped)} not run and let through; "
              "this is not an acceptance of the file")
    return 1 if stopped else 0
