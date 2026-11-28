"""Plane geometry for the gates: one shape type, exact distances, a grid index.

Standard library only, so the gates give the same answer with and without Shapely.
"""

from __future__ import annotations

import math
from collections import defaultdict
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field

Point = tuple[float, float]
Box = tuple[float, float, float, float]


def box_of(points: Iterable[Point], pad: float = 0.0) -> Box:
    xs, ys = zip(*points, strict=True)
    return (min(xs) - pad, min(ys) - pad, max(xs) + pad, max(ys) + pad)


def box_union(boxes: Iterable[Box]) -> Box:
    x0, y0, x1, y1 = zip(*boxes, strict=True)
    return (min(x0), min(y0), max(x1), max(y1))


def box_gap(a: Box, b: Box) -> float:
    dx = max(a[0] - b[2], b[0] - a[2], 0.0)
    dy = max(a[1] - b[3], b[1] - a[3], 0.0)
    return math.hypot(dx, dy)


def box_inside(inner: Box, outer: Box, tol: float = 1e-6) -> bool:
    return (
        inner[0] >= outer[0] - tol
        and inner[1] >= outer[1] - tol
        and inner[2] <= outer[2] + tol
        and inner[3] <= outer[3] + tol
    )


def point_segment_distance(p: Point, a: Point, b: Point) -> float:
    dx, dy = b[0] - a[0], b[1] - a[1]
    length2 = dx * dx + dy * dy
    if length2 == 0.0:
        return math.hypot(p[0] - a[0], p[1] - a[1])
    t = max(0.0, min(1.0, ((p[0] - a[0]) * dx + (p[1] - a[1]) * dy) / length2))
    return math.hypot(p[0] - a[0] - t * dx, p[1] - a[1] - t * dy)


def _cross(o: Point, a: Point, b: Point) -> float:
    return (a[0] - o[0]) * (b[1] - o[1]) - (a[1] - o[1]) * (b[0] - o[0])


def segments_cross(a: Point, b: Point, c: Point, d: Point) -> bool:
    """True when the two segments properly cross (not a touch, not collinear)."""
    d1, d2, d3, d4 = _cross(c, d, a), _cross(c, d, b), _cross(a, b, c), _cross(a, b, d)
    return d1 * d2 < 0 and d3 * d4 < 0


def segment_distance(a: Point, b: Point, c: Point, d: Point) -> float:
    if segments_cross(a, b, c, d):
        return 0.0
    return min(
        point_segment_distance(a, c, d),
        point_segment_distance(b, c, d),
        point_segment_distance(c, a, b),
        point_segment_distance(d, a, b),
    )


def collinear_overlap(a: Point, b: Point, c: Point, d: Point, tol: float) -> float:
    """Length the two segments share along one line, 0 when they are not collinear."""
    length = math.hypot(b[0] - a[0], b[1] - a[1])
    if length == 0.0 or math.hypot(d[0] - c[0], d[1] - c[1]) == 0.0:
        return 0.0
    ux, uy = (b[0] - a[0]) / length, (b[1] - a[1]) / length
    if any(abs((p[0] - a[0]) * uy - (p[1] - a[1]) * ux) > tol for p in (c, d)):
        return 0.0
    t0, t1 = sorted(((p[0] - a[0]) * ux + (p[1] - a[1]) * uy) for p in (c, d))
    return max(0.0, min(length, t1) - max(0.0, t0))


def point_in_polygon(p: Point, polygon: Sequence[Point]) -> bool:
    inside = False
    for (x0, y0), (x1, y1) in zip(polygon, [*polygon[1:], polygon[0]], strict=True):
        if (y0 > p[1]) != (y1 > p[1]) and p[0] < x0 + (p[1] - y0) * (x1 - x0) / (y1 - y0):
            inside = not inside
    return inside


def polygon_area(polygon: Sequence[Point]) -> float:
    return abs(
        sum(
            x0 * y1 - x1 * y0
            for (x0, y0), (x1, y1) in zip(polygon, [*polygon[1:], polygon[0]], strict=True)
        )
    ) / 2.0


@dataclass(frozen=True)
class Shape:
    """A polyline swept by a disc of `radius`; `filled` closes it into an area.

    One point with a radius is a round pad or via, two points a wire, pin or trace,
    a filled ring a rectangle, polygon, pad or text box.
    """

    points: tuple[Point, ...]
    radius: float = 0.0
    filled: bool = False
    box: Box = field(init=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "box", box_of(self.points, self.radius))

    def edges(self) -> Iterator[tuple[Point, Point]]:
        pts = self.points
        if len(pts) == 1:
            yield pts[0], pts[0]
            return
        yield from zip(pts, pts[1:], strict=False)
        if self.filled and len(pts) > 2:
            yield pts[-1], pts[0]

    def contains(self, p: Point) -> bool:
        return self.filled and len(self.points) > 2 and point_in_polygon(p, self.points)

    def centre(self) -> Point:
        return ((self.box[0] + self.box[2]) / 2.0, (self.box[1] + self.box[3]) / 2.0)


def rectangle(box: Box) -> Shape:
    x0, y0, x1, y1 = box
    return Shape(((x0, y0), (x1, y0), (x1, y1), (x0, y1)), filled=True)


def distance(a: Shape, b: Shape) -> float:
    """Gap between two shapes in mm; 0 when they touch, cross or one holds the other."""
    if a.contains(b.points[0]) or b.contains(a.points[0]):
        return 0.0
    best = min(segment_distance(p, q, r, s) for p, q in a.edges() for r, s in b.edges())
    return max(0.0, best - a.radius - b.radius)


def nearest_point(a: Shape, b: Shape) -> Point:
    """A point of `a` close to `b`, for reporting where a conflict is."""
    best: tuple[float, Point] = (math.inf, a.points[0])
    for p, q in a.edges():
        for r, s in b.edges():
            for candidate, (u, v) in ((p, (r, s)), (q, (r, s)), (r, (p, q)), (s, (p, q))):
                d = point_segment_distance(candidate, u, v)
                if d < best[0]:
                    best = (d, candidate)
            if segments_cross(p, q, r, s):
                den = (q[0] - p[0]) * (s[1] - r[1]) - (q[1] - p[1]) * (s[0] - r[0])
                t = ((r[0] - p[0]) * (s[1] - r[1]) - (r[1] - p[1]) * (s[0] - r[0])) / den
                return (p[0] + t * (q[0] - p[0]), p[1] + t * (q[1] - p[1]))
    return best[1]


def transform(
    p: Point, *, at: Point = (0.0, 0.0), angle: float = 0.0, flip_x: bool = False,
    flip_y: bool = False,
) -> Point:
    """Flip in the local frame, rotate counter-clockwise by `angle` radians, then move."""
    x = -p[0] if flip_x else p[0]
    y = -p[1] if flip_y else p[1]
    c, s = math.cos(angle), math.sin(angle)
    return (at[0] + x * c - y * s, at[1] + x * s + y * c)


class Grid:
    """Uniform grid over boxes: candidates whose box may be within `reach` of a query."""

    def __init__(self, cell: float) -> None:
        self.cell = cell
        self._cells: dict[tuple[int, int], list[int]] = defaultdict(list)
        self._boxes: list[Box] = []

    def _span(self, box: Box, reach: float) -> Iterator[tuple[int, int]]:
        c = self.cell
        for i in range(math.floor((box[0] - reach) / c), math.floor((box[2] + reach) / c) + 1):
            for j in range(math.floor((box[1] - reach) / c), math.floor((box[3] + reach) / c) + 1):
                yield i, j

    def add(self, box: Box) -> int:
        index = len(self._boxes)
        self._boxes.append(box)
        for key in self._span(box, 0.0):
            self._cells[key].append(index)
        return index

    def near(self, box: Box, reach: float) -> list[int]:
        found = {i for key in self._span(box, reach) for i in self._cells.get(key, ())}
        return sorted(i for i in found if box_gap(box, self._boxes[i]) <= reach)
