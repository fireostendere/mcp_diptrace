"""Result model shared by every gate: a status, the numbers behind it, the findings."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

Status = Literal["PASS", "FAIL", "REMARK", "NOT_RUN"]

# The gates on how a drawing reads: labels, spacing, the look of wires and traces. A finding
# of theirs is a REMARK. Every other gate looks for what can stop the circuit or the board
# from working or from being made, and a finding of theirs stops the stage.
REMARK_GATES = frozenset({
    "SCH-CROSSING", "SCH-CLEARANCE", "SCH-TEXT", "SCH-LABEL-OWNER", "SCH-POWER-UP",
    "SCH-LOCAL", "SCH-PAGE", "PCB-ANGLES", "PCB-SILK",
})


@dataclass(frozen=True)
class Finding:
    """One defect: where it is, which objects, what was measured against which limit."""

    where: str  # "sheet 2", "Top", "board"
    objects: tuple[str, ...]  # RefDes, net names, "wire GND #3"
    message: str
    at: tuple[float, float] | None = None  # mm
    measured: float | None = None
    limit: float | None = None

    def sort_key(self) -> tuple[Any, ...]:
        return (self.where, self.objects, self.at or (0.0, 0.0), self.message)

    def to_dict(self) -> dict[str, Any]:
        return {
            "where": self.where,
            "objects": list(self.objects),
            "message": self.message,
            "at_mm": None if self.at is None else [round(self.at[0], 4), round(self.at[1], 4)],
            "measured": None if self.measured is None else round(self.measured, 4),
            "limit": self.limit,
        }

    def line(self) -> str:
        at = "" if self.at is None else f" at ({self.at[0]:.2f}, {self.at[1]:.2f})"
        value = "" if self.measured is None else f" [{self.measured:.3f}"
        if self.measured is not None:
            value += "]" if self.limit is None else f", limit {self.limit:g}]"
        return f"{self.where}: {', '.join(self.objects)}: {self.message}{at}{value}"


@dataclass
class GateResult:
    id: str
    title: str
    status: Status = "PASS"
    numbers: dict[str, Any] = field(default_factory=dict)
    limits: dict[str, Any] = field(default_factory=dict)
    findings: list[Finding] = field(default_factory=list)
    note: str = ""  # why NOT_RUN, or what a human has to do next
    blocks: bool = True  # False: a finding is a REMARK and stops nothing

    def __post_init__(self) -> None:
        if self.id in REMARK_GATES:
            self.blocks = False

    def add(self, finding: Finding) -> None:
        self.findings.append(finding)

    def close(self) -> GateResult:
        """Sort the findings and derive the status; NOT_RUN stays as set."""
        self.findings.sort(key=Finding.sort_key)
        if self.status != "NOT_RUN":
            self.status = ("FAIL" if self.blocks else "REMARK") if self.findings else "PASS"
        self.numbers["findings"] = len(self.findings)
        return self

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "title": self.title,
            "status": self.status,
            "blocks": self.blocks,
            "numbers": self.numbers,
            "limits": self.limits,
            "note": self.note,
            "findings": [item.to_dict() for item in self.findings],
        }

    def line(self) -> str:
        shown = ", ".join(f"{key}={value}" for key, value in self.numbers.items() if _scalar(value))
        tail = f" ({self.note})" if self.note else ""
        return f"{self.status:8}{self.id:17}{self.title}: {shown}{tail}"


def _scalar(value: Any) -> bool:
    return isinstance(value, (int, float, str, bool))


def not_run(gate_id: str, title: str, note: str) -> GateResult:
    return GateResult(gate_id, title, status="NOT_RUN", note=note)
