"""Text size and net-name conventions shared by the schematic and the board gates."""

from __future__ import annotations

import re

from .geom import Point, transform

# Measured on DipTrace 5.3 schematic output, vector font: a 9 pt label of 8 characters
# is about 17 mm wide and 2.5 mm high.
ADVANCE_MM_PER_CHAR_PT = 0.235
HEIGHT_MM_PER_PT = 0.28
# Not measured: distance between the baselines of a multi-line note.
LINE_PITCH_MM_PER_PT = 0.52

GROUND_NAME = re.compile(r"^(?:[ADP]?GND|GND[ADP]?|VSS[A-Z]?)(?:[_\-.].*)?$", re.IGNORECASE)
SUPPLY_NAME = re.compile(r"^(?:\+.+|VBUS.*|VCC.*|VDD.*|VIN.*|VBAT.*|\d+V\d*.*)$", re.IGNORECASE)


def text_size(text: str, points: float) -> tuple[float, float]:
    """Width and height in mm of one line."""
    return (ADVANCE_MM_PER_CHAR_PT * points * len(text), HEIGHT_MM_PER_PT * points)


def block_size(lines: list[str], points: float, spacing: float = 1.0) -> tuple[float, float]:
    width = max((text_size(line, points)[0] for line in lines), default=0.0)
    pitch = LINE_PITCH_MM_PER_PT * points * (spacing or 1.0)
    return (width, HEIGHT_MM_PER_PT * points + pitch * max(len(lines) - 1, 0))


def text_corners(
    anchor: Point, size: tuple[float, float], horz: str, vert: str, angle: float
) -> list[Point]:
    """Corners of a text block placed by its alignment point and rotated about it."""
    w, h = size
    x0 = {"Left": 0.0, "Right": -w}.get(horz, -w / 2.0)
    y0 = {"Top": -h, "Bottom": 0.0}.get(vert, -h / 2.0)
    local = [(x0, y0), (x0 + w, y0), (x0 + w, y0 + h), (x0, y0 + h)]
    return [transform(p, at=anchor, angle=angle) for p in local]
