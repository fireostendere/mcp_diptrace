"""The makePCB design gates as review findings.

makePCB (https://github.com/fireostendere/makePCB) judges a DipTrace export: a gate on what
can stop the circuit or the board FAILs, a gate on how the drawing reads REMARKs. Here a
FAIL finding becomes an ``error`` and a REMARK finding a ``warning``, so the write preview,
which refuses a write that adds errors, blocks only on what can stop the design.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

from makepcb import Finding as GateFinding
from makepcb import GateResult, run_gates

from .errors import DocumentError
from .findings import Finding, deterministic_id, make_finding
from .xml_document import DipTraceDocument

# Review category of every gate; the profiles of run_review select by category.
GATE_CATEGORIES = {
    "SCH-NET": "connectivity",
    "SCH-DRIVE": "connectivity",
    "SCH-CONTACT": "connectivity",
    "SCH-PADS": "connectivity",
    "SCH-WIRE-FORM": "connectivity",
    "SCH-CROSSING": "readability",
    "SCH-CLEARANCE": "readability",
    "SCH-TEXT": "readability",
    "SCH-LABEL-OWNER": "readability",
    "SCH-POWER-UP": "readability",
    "SCH-LOCAL": "readability",
    "SCH-PAGE": "readability",
    "PCB-UNROUTED": "connectivity",
    "PCB-NETLIST": "connectivity",
    "PCB-POUR": "grounding",
    "PCB-STITCH": "grounding",
    "PCB-CLEARANCE": "clearance",
    "PCB-VIAS": "clearance",
    "PCB-DIFFPAIR": "clearance",
    "PCB-WIDTH": "thermal",
    "PCB-FAB": "manufacturing",
    "PCB-SILK": "silkscreen",
    "PCB-ANGLES": "readability",
}
# These need inputs an offline review does not have: a native DipTrace run, the project's
# contract, the schematic of a board. run_quality_gate runs them with those inputs.
NEEDS_INPUTS = frozenset({"SCH-NATIVE", "SCH-RULES", "PCB-NATIVE", "PCB-NETLIST"})
MAKEPCB_CHECK_IDS = tuple(f"makepcb.{gate}" for gate in GATE_CATEGORIES if gate not in NEEDS_INPUTS)
# The gates a single write may not make worse: an open net, a short or a clearance between
# different nets. The rest judge a finished stage (a first thin trace, a first wire drawn
# before its pins) and run in run_review and run_quality_gate instead.
WRITE_GUARD = frozenset({"makepcb.PCB-UNROUTED", "makepcb.PCB-CLEARANCE", "makepcb.SCH-CONTACT"})
SUFFIXES = {"DipTrace-Schematic": ".dchxml", "DipTrace-PCB": ".dipxml"}


def gate_results(document: DipTraceDocument) -> list[GateResult]:
    """Every makePCB gate of the document's kind, run on its current bytes."""
    suffix = SUFFIXES.get(document.source_type)
    if suffix is None:
        return []
    with tempfile.TemporaryDirectory(prefix="diptrace-mcp-makepcb-") as folder:
        path = Path(folder) / f"design{suffix}"
        path.write_bytes(document.raw_bytes)
        return run_gates(path)


def _finding(gate: GateResult, item: GateFinding, category: str) -> Finding:
    location = None if item.at is None else {"x": item.at[0], "y": item.at[1]}
    check_id = f"makepcb.{gate.id}"
    # makePCB names objects by RefDes and net name, not by this server's object ids, so they
    # stay in the explanation, and the id comes from the whole finding line.
    found = make_finding(
        check_id,
        category,
        "error" if gate.blocks else "warning",
        gate.title,
        item.line(),
        layer=item.where,
        location=location,
        measured=item.measured,
        required=item.limit,
        units="mm" if item.measured is not None else None,
        rule_source=f"makePCB {gate.id}",
        geometry_accuracy="exact",
    )
    identity = deterministic_id("finding", check_id, item.line())
    return found.model_copy(update={"finding_id": identity})


def gate_findings(
    document: DipTraceDocument,
    categories: set[str] | None = None,
    sheets: list[int] | None = None,
) -> tuple[list[Finding], dict[str, Any], list[dict[str, str]], int]:
    """(findings, metrics, skipped, gates run) in the shape of ``review.run_checks``."""
    findings: list[Finding] = []
    metrics: dict[str, Any] = {}
    skipped: list[dict[str, str]] = []
    try:
        results = gate_results(document)
    except (OSError, ValueError) as error:
        # Fail closed: a file the gates cannot read (a NaN rule, say) must not read as clean.
        raise DocumentError(f"makePCB cannot read the document: {error}") from error
    wanted = None if sheets is None else {f"sheet {index}" for index in sheets}
    count = 0
    for gate in results:
        category = GATE_CATEGORIES.get(gate.id)
        if gate.id in NEEDS_INPUTS or category is None:
            continue
        if categories is not None and category not in categories:
            continue
        count += 1
        check_id = f"makepcb.{gate.id}"
        metrics[check_id] = {"status": gate.status, **gate.numbers}
        if gate.status == "NOT_RUN":
            skipped.append({"check_id": check_id, "reason": gate.note or "not run"})
            continue
        findings += [
            _finding(gate, item, category)
            for item in gate.findings
            if wanted is None or item.where in wanted
        ]
    return findings, metrics, skipped, count
