from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    Tag,
    field_validator,
    model_validator,
)

from .domain import QuerySelector, StrictModel
from .xml_document import reject_forbidden_xml_declarations

_MM_FIELD_DESCRIPTION = "Distance in millimetres."
_SCHEMATIC_NET_REFERENCE_DESCRIPTION = (
    "Net name (numeric names included), xml-id:<Id> for an existing XML net id, "
    "or name:<literal> to escape reserved prefixes."
)


class SemanticOperation(StrictModel):
    kind: str


class SelectorOperation(SemanticOperation):
    selector: QuerySelector = Field(default_factory=QuerySelector)


class MoveComponentsOperation(SelectorOperation):
    kind: Literal["move_components"] = "move_components"
    dx: float = Field(default=0.0, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION)
    dy: float = Field(default=0.0, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION)
    absolute_x: float | None = Field(
        default=None, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION
    )
    absolute_y: float | None = Field(
        default=None, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION
    )
    grid_snap: float | None = Field(
        default=None,
        gt=0.0,
        allow_inf_nan=False,
        description=_MM_FIELD_DESCRIPTION,
    )
    allow_locked: bool = False

    @model_validator(mode="after")
    def reject_noop(self) -> MoveComponentsOperation:
        if self.absolute_x is None and self.absolute_y is None and self.dx == 0 and self.dy == 0:
            raise ValueError("move_components requires an offset or absolute coordinate")
        return self


class RotateComponentsOperation(SelectorOperation):
    kind: Literal["rotate_components"] = "rotate_components"
    angle_deg: float = Field(allow_inf_nan=False)
    mode: Literal["absolute", "relative"] = "relative"
    allowed_angles: list[float] = Field(default_factory=list, max_length=360)
    allow_locked: bool = False


class SetComponentSideOperation(SelectorOperation):
    kind: Literal["set_component_side"] = "set_component_side"
    side: Literal["Top", "Bottom"]
    allow_locked: bool = False


class SetComponentLockOperation(SelectorOperation):
    kind: Literal["set_component_lock"] = "set_component_lock"
    locked: bool


class SetComponentValueOperation(SelectorOperation):
    kind: Literal["set_component_value"] = "set_component_value"
    value: str = Field(max_length=4_096)


class SetComponentPropertiesOperation(SelectorOperation):
    kind: Literal["set_component_properties"] = "set_component_properties"
    name: str | None = Field(default=None, max_length=4_096)
    value: str | None = Field(default=None, max_length=4_096)
    refdes: str | None = Field(default=None, min_length=1, max_length=256)
    fields: dict[str, str] = Field(default_factory=dict)
    allow_locked: bool = False

    @model_validator(mode="after")
    def require_property(self) -> SetComponentPropertiesOperation:
        if self.name is None and self.value is None and self.refdes is None and not self.fields:
            raise ValueError("at least one component property is required")
        if any(not key.strip() for key in self.fields):
            raise ValueError("component field names cannot be empty")
        return self


class SetComponentPatternOperation(SelectorOperation):
    kind: Literal["set_component_pattern"] = "set_component_pattern"
    pattern_style: str = Field(min_length=1, max_length=1_000)
    allow_locked: bool = False
    validation_mode: Literal[
        "strict_embedded_pattern",
        "external_pattern_reference",
    ] = "strict_embedded_pattern"


class GroupComponentsOperation(SelectorOperation):
    kind: Literal["group_components"] = "group_components"
    group_id: int | None = Field(default=None, ge=0)
    allow_locked: bool = False


class UngroupComponentsOperation(SelectorOperation):
    kind: Literal["ungroup_components"] = "ungroup_components"
    remove_empty_groups: bool = True
    allow_locked: bool = False


class MoveBoardTextsOperation(SelectorOperation):
    kind: Literal["move_board_texts"] = "move_board_texts"
    dx: float = Field(default=0.0, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION)
    dy: float = Field(default=0.0, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION)
    absolute_x: float | None = Field(
        default=None, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION
    )
    absolute_y: float | None = Field(
        default=None, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION
    )
    allow_locked: bool = False

    @model_validator(mode="after")
    def reject_noop(self) -> MoveBoardTextsOperation:
        if self.absolute_x is None and self.absolute_y is None and self.dx == 0 and self.dy == 0:
            raise ValueError("move_board_texts requires an offset or absolute coordinate")
        return self


class RotateBoardTextsOperation(SelectorOperation):
    kind: Literal["rotate_board_texts"] = "rotate_board_texts"
    angle_deg: float = Field(allow_inf_nan=False)
    mode: Literal["absolute", "relative"] = "relative"
    allow_locked: bool = False


class SetTextVisibilityOperation(SelectorOperation):
    kind: Literal["set_text_visibility"] = "set_text_visibility"
    visibility: Literal["Show", "Hide", "Common"]
    allow_locked: bool = False


class SetTextStyleOperation(SelectorOperation):
    kind: Literal["set_text_style"] = "set_text_style"
    font_size: int | None = Field(default=None, ge=1, le=1_000)
    font_width: float | None = Field(
        default=None, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION
    )
    horizontal_align: Literal["Left", "Center", "Right"] | None = None
    vertical_align: Literal["Top", "Center", "Bottom"] | None = None
    mirrored: bool | None = None
    allow_locked: bool = False

    @model_validator(mode="after")
    def require_style(self) -> SetTextStyleOperation:
        if all(
            value is None
            for value in (
                self.font_size,
                self.font_width,
                self.horizontal_align,
                self.vertical_align,
                self.mirrored,
            )
        ):
            raise ValueError("at least one text style property is required")
        return self


class SetPinNoConnectOperation(SelectorOperation):
    kind: Literal["set_pin_no_connect"] = "set_pin_no_connect"
    no_connect: bool


class RenameNetOperation(SelectorOperation):
    kind: Literal["rename_net"] = "rename_net"
    new_name: str = Field(min_length=1, max_length=1_000)


class UpdateNetClassRulesOperation(SemanticOperation):
    kind: Literal["update_net_class_rules"] = "update_net_class_rules"
    class_name: str = Field(min_length=1, max_length=256)
    layer: str | None = Field(default=None, max_length=256)
    width: float | None = Field(
        default=None, gt=0.0, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION
    )
    min_width: float | None = Field(
        default=None, gt=0.0, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION
    )
    max_width: float | None = Field(
        default=None, gt=0.0, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION
    )
    clearance: float | None = Field(
        default=None, ge=0.0, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION
    )
    neck_width: float | None = Field(
        default=None, gt=0.0, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION
    )
    differential_gap: float | None = Field(
        default=None, ge=0.0, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION
    )
    max_uncoupled_length: float | None = Field(
        default=None, ge=0.0, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION
    )
    tolerance: float | None = Field(
        default=None, ge=0.0, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION
    )
    check_length: bool | None = None
    fixed_length: float | None = Field(
        default=None, ge=0.0, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION
    )
    length_delta: float | None = Field(
        default=None, ge=0.0, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION
    )

    @model_validator(mode="after")
    def validate_rules(self) -> UpdateNetClassRulesOperation:
        values = (
            self.width,
            self.min_width,
            self.max_width,
            self.clearance,
            self.neck_width,
            self.differential_gap,
            self.max_uncoupled_length,
            self.tolerance,
            self.check_length,
            self.fixed_length,
            self.length_delta,
        )
        if all(value is None for value in values):
            raise ValueError("at least one net class rule is required")
        if (
            self.min_width is not None
            and self.max_width is not None
            and self.min_width > self.max_width
        ):
            raise ValueError("min_width cannot exceed max_width")
        if self.width is not None and self.min_width is not None and self.width < self.min_width:
            raise ValueError("width cannot be smaller than min_width")
        if self.width is not None and self.max_width is not None and self.width > self.max_width:
            raise ValueError("width cannot exceed max_width")
        return self


class AssignNetsToClassOperation(SelectorOperation):
    kind: Literal["assign_nets_to_class"] = "assign_nets_to_class"
    class_name: str = Field(min_length=1, max_length=256)


class AddTestpointOperation(SemanticOperation):
    kind: Literal["add_testpoint"] = "add_testpoint"
    net: str = Field(min_length=1, max_length=1_000)
    x: float = Field(allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION)
    y: float = Field(allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION)
    side: Literal["Top", "Bottom"] = "Top"
    pad_diameter: float = Field(
        gt=0.0, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION
    )
    hole_diameter: float = Field(
        default=0.0,
        ge=0.0,
        allow_inf_nan=False,
        description=_MM_FIELD_DESCRIPTION,
    )
    refdes: str | None = Field(default=None, pattern=r"^TP[A-Za-z0-9_.-]*$", max_length=256)

    @model_validator(mode="after")
    def validate_geometry(self) -> AddTestpointOperation:
        if self.hole_diameter >= self.pad_diameter:
            raise ValueError("hole_diameter must be smaller than pad_diameter")
        return self


class MoveTestpointsOperation(SelectorOperation):
    kind: Literal["move_testpoints"] = "move_testpoints"
    dx: float = Field(default=0.0, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION)
    dy: float = Field(default=0.0, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION)
    absolute_x: float | None = Field(
        default=None, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION
    )
    absolute_y: float | None = Field(
        default=None, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION
    )
    grid_snap: float | None = Field(
        default=None,
        gt=0.0,
        allow_inf_nan=False,
        description=_MM_FIELD_DESCRIPTION,
    )
    allow_locked: bool = False

    @model_validator(mode="after")
    def reject_noop(self) -> MoveTestpointsOperation:
        if self.absolute_x is None and self.absolute_y is None and self.dx == 0 and self.dy == 0:
            raise ValueError("move_testpoints requires an offset or absolute coordinate")
        return self


class RemoveTestpointsOperation(SelectorOperation):
    kind: Literal["remove_testpoints"] = "remove_testpoints"
    allow_locked: bool = False
    library_parts: bool = Field(
        default=False,
        description=(
            "Also remove one-pad library components whose pattern name starts with TP_ "
            "(DipTrace's own test-point library), whatever their RefDes."
        ),
    )


class TracePathPoint(StrictModel):
    x: float = Field(allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION)
    y: float = Field(allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION)
    layer: str | None = Field(default=None, min_length=1, max_length=256)
    width: float | None = Field(
        default=None, gt=0.0, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION
    )
    via_style: str | None = Field(default=None, min_length=1, max_length=256)


class AddTraceOperation(SemanticOperation):
    kind: Literal["add_trace"] = "add_trace"
    net: str = Field(min_length=1, max_length=1_000)
    start_object_id: str = Field(min_length=1)
    end_object_id: str = Field(min_length=1)
    points: list[TracePathPoint] = Field(min_length=2, max_length=10_000)
    layer: str = Field(min_length=1, max_length=256)
    width: float = Field(gt=0.0, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION)
    clearance: float | None = Field(
        default=None, ge=0.0, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION
    )
    allow_via_in_pad: bool = False

    @model_validator(mode="after")
    def validate_path(self) -> AddTraceOperation:
        if self.start_object_id == self.end_object_id:
            raise ValueError("trace endpoints must be different objects")
        if all(
            left.x == right.x and left.y == right.y
            for left, right in zip(self.points, self.points[1:], strict=False)
        ):
            raise ValueError("trace path must contain a non-zero segment")
        return self


class DifferentialPairCenterPoint(StrictModel):
    x: float = Field(allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION)
    y: float = Field(allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION)
    layer: str = Field(min_length=1, max_length=256)
    via_style: str | None = Field(default=None, min_length=1, max_length=256)
    positive_dx: float = Field(allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION)
    positive_dy: float = Field(allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION)
    negative_dx: float = Field(allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION)
    negative_dy: float = Field(allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION)


class AddDifferentialPairRouteOperation(SemanticOperation):
    kind: Literal["add_differential_pair_route"] = "add_differential_pair_route"
    pair: str = Field(min_length=1, max_length=1_000)
    positive_net: str = Field(min_length=1, max_length=1_000)
    negative_net: str = Field(min_length=1, max_length=1_000)
    positive_start_object_id: str = Field(min_length=1)
    positive_end_object_id: str = Field(min_length=1)
    negative_start_object_id: str = Field(min_length=1)
    negative_end_object_id: str = Field(min_length=1)
    positive_points: list[TracePathPoint] = Field(min_length=2, max_length=10_000)
    negative_points: list[TracePathPoint] = Field(min_length=2, max_length=10_000)
    center_points: list[DifferentialPairCenterPoint] = Field(
        min_length=2, max_length=10_000
    )
    start_pad_point_id: str = Field(min_length=1, max_length=256)
    end_pad_point_id: str = Field(min_length=1, max_length=256)
    layer: str = Field(min_length=1, max_length=256)
    width: float = Field(gt=0.0, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION)
    clearance: float | None = Field(
        default=None, ge=0.0, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION
    )
    allow_via_in_pad: bool = False

    @model_validator(mode="after")
    def validate_coupled_paths(self) -> AddDifferentialPairRouteOperation:
        lengths = {
            len(self.positive_points),
            len(self.negative_points),
            len(self.center_points),
        }
        if len(lengths) != 1:
            raise ValueError("positive, negative and center paths must have equal point counts")
        if self.positive_net == self.negative_net:
            raise ValueError("differential pair nets must be different")
        return self


class ReplaceTraceOperation(SemanticOperation):
    kind: Literal["replace_trace"] = "replace_trace"
    trace_id: str = Field(min_length=1)
    points: list[TracePathPoint] = Field(min_length=2, max_length=10_000)
    layer: str = Field(min_length=1, max_length=256)
    width: float = Field(gt=0.0, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION)
    clearance: float | None = Field(
        default=None, ge=0.0, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION
    )
    allow_via_in_pad: bool = False


_EDIT_POINTS_DESCRIPTION = "Trace points [x, y] in millimetres, in order along the trace."
# [x, y] as a list: staged operations are compared after a JSON round trip.
_EditPoint = Annotated[list[float], Field(min_length=2, max_length=2)]


class ReplaceTraceEdit(StrictModel):
    """Lay the run of one trace through ``old`` again through ``new`` (makepcb.edits.v1)."""

    op: Literal["replace"] = "replace"
    net: str = Field(min_length=1, max_length=1_000)
    layer: str = Field(min_length=1, max_length=256)
    width: float = Field(gt=0.0, description=_MM_FIELD_DESCRIPTION)
    old: list[_EditPoint] = Field(
        min_length=2, max_length=10_000, description=_EDIT_POINTS_DESCRIPTION
    )
    new: list[_EditPoint] = Field(
        min_length=2, max_length=10_000, description=_EDIT_POINTS_DESCRIPTION
    )


class RemoveTraceEdit(StrictModel):
    """Delete the run of one trace through ``points`` and the net's vias at ``vias``."""

    op: Literal["remove"]
    net: str = Field(min_length=1, max_length=1_000)
    layer: str | None = Field(default=None, min_length=1, max_length=256)
    points: list[_EditPoint] | None = Field(
        default=None, min_length=2, max_length=10_000, description=_EDIT_POINTS_DESCRIPTION
    )
    vias: list[_EditPoint] | None = Field(
        default=None, min_length=1, max_length=10_000, description="Via positions in millimetres."
    )
    pair: bool = Field(
        default=False,
        description=(
            "The run is a differential pair's and the same write lays it again: without this a "
            "pair's trace is refused."
        ),
    )

    @model_validator(mode="after")
    def validate_target(self) -> RemoveTraceEdit:
        if self.points is None and self.vias is None:
            raise ValueError("a remove edit names points, vias or both")
        if self.points is not None and self.layer is None:
            raise ValueError("a remove edit with points needs their layer")
        return self


class TraceEditVia(StrictModel):
    pad: float = Field(gt=0.0, description=_MM_FIELD_DESCRIPTION)
    drill: float = Field(gt=0.0, description=_MM_FIELD_DESCRIPTION)


class AddTraceEdit(StrictModel):
    """A new trace; ``layers`` names each segment's layer, ``vias`` the via positions."""

    op: Literal["add"]
    net: str = Field(min_length=1, max_length=1_000)
    width: float = Field(gt=0.0, description=_MM_FIELD_DESCRIPTION)
    points: list[_EditPoint] = Field(
        min_length=2, max_length=10_000, description=_EDIT_POINTS_DESCRIPTION
    )
    layers: list[str] = Field(min_length=1, max_length=10_000)
    via: TraceEditVia | None = None
    vias: list[_EditPoint] | None = Field(
        default=None,
        max_length=10_000,
        description="Via positions in millimetres; omitted: where the layer changes.",
    )

    @model_validator(mode="after")
    def validate_layers(self) -> AddTraceEdit:
        if len(self.layers) != len(self.points) - 1:
            raise ValueError("layers needs one entry per segment (len(points) - 1)")
        changes = any(a != b for a, b in zip(self.layers, self.layers[1:], strict=False))
        if self.via is None and (self.vias or (self.vias is None and changes)):
            raise ValueError("a trace with vias needs the via pad and drill")
        return self


class MovePartEdit(StrictModel):
    """A part turned counter-clockwise by ``rotate`` degrees about ``about``, then shifted."""

    op: Literal["move"]
    ref: str = Field(min_length=1, max_length=256)
    dx: float = Field(description=_MM_FIELD_DESCRIPTION)
    dy: float = Field(description=_MM_FIELD_DESCRIPTION)
    rotate: float = 0.0
    about: _EditPoint = Field(description="The centre of the turn, [x, y] in millimetres.")


def _trace_edit_op(value: Any) -> str:
    op = value.get("op", "replace") if isinstance(value, dict) else getattr(value, "op", "")
    return str(op)


TraceEdit = Annotated[
    Annotated[ReplaceTraceEdit, Tag("replace")]
    | Annotated[RemoveTraceEdit, Tag("remove")]
    | Annotated[AddTraceEdit, Tag("add")]
    | Annotated[MovePartEdit, Tag("move")],
    Discriminator(_trace_edit_op),
]


class JoinTraceEndsOperation(SemanticOperation):
    """Record what free trace ends lie on: a pad, another trace, or the trace that runs on."""

    kind: Literal["join_trace_ends"] = "join_trace_ends"
    # no name: every net of the board
    nets: list[Annotated[str, Field(min_length=1, max_length=200)]] = Field(
        default_factory=list, max_length=1000
    )
    # a free end that stops this close (mm) to a vertex or a segment of another trace of its
    # net, on copper that already overlaps, is moved onto it
    snap: float = Field(default=0.0, ge=0.0, le=0.1)


class ApplyTraceEditsOperation(SemanticOperation):
    """The edits of one makepcb.edits.v1 file; one refused edit refuses them all."""

    kind: Literal["apply_trace_edits"] = "apply_trace_edits"
    edits: list[TraceEdit] = Field(min_length=1, max_length=10_000)
    # a file split into writes under the per-write limit removes in one write what a later
    # one routes again
    allow_connectivity_regression: bool = False
    # pairs of parts (RefDes) whose boxes may overlap after the moves: a pattern's box takes in
    # its courtyard and its keycap outline, which a part may stand in on purpose
    # (lists, not tuples: a commit must dump the same as its stored preview)
    accept_overlaps: list[Annotated[list[str], Field(min_length=2, max_length=2)]] = Field(
        default_factory=list, max_length=64
    )


class DeleteTraceOperation(SelectorOperation):
    kind: Literal["delete_trace"] = "delete_trace"
    allow_connectivity_regression: bool = False


class SetTraceWidthOperation(SelectorOperation):
    kind: Literal["set_trace_width"] = "set_trace_width"
    width: float = Field(gt=0.0, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION)
    segment_indices: list[int] = Field(default_factory=list, max_length=10_000)

    @field_validator("segment_indices")
    @classmethod
    def validate_segment_indices(cls, values: list[int]) -> list[int]:
        if any(value < 0 for value in values):
            raise ValueError("segment indices cannot be negative")
        return sorted(set(values))


class AddViaOperation(SemanticOperation):
    kind: Literal["add_via"] = "add_via"
    trace_id: str = Field(min_length=1)
    x: float = Field(allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION)
    y: float = Field(allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION)
    via_style: str = Field(min_length=1, max_length=256)
    layer_before: str | None = Field(default=None, min_length=1, max_length=256)
    layer_after: str | None = Field(default=None, min_length=1, max_length=256)
    allow_via_in_pad: bool = False


class MoveViaOperation(SelectorOperation):
    kind: Literal["move_via"] = "move_via"
    dx: float = Field(default=0.0, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION)
    dy: float = Field(default=0.0, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION)
    absolute_x: float | None = Field(
        default=None, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION
    )
    absolute_y: float | None = Field(
        default=None, allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION
    )
    allow_via_in_pad: bool = False

    @model_validator(mode="after")
    def reject_noop(self) -> MoveViaOperation:
        if self.absolute_x is None and self.absolute_y is None and self.dx == 0 and self.dy == 0:
            raise ValueError("move_via requires an offset or absolute coordinate")
        return self


class DeleteViaOperation(SelectorOperation):
    kind: Literal["delete_via"] = "delete_via"


class SetViaStyleOperation(SelectorOperation):
    kind: Literal["set_via_style"] = "set_via_style"
    via_style: str = Field(min_length=1, max_length=256)
    allow_via_in_pad: bool = False


class AddSheetOperation(SemanticOperation):
    kind: Literal["add_sheet"] = "add_sheet"
    name: str = Field(min_length=1, max_length=256)
    sheet_type: Literal["Normal", "Hierarchy Block"] = "Normal"


class PlacePartOperation(SemanticOperation):
    kind: Literal["place_part"] = "place_part"
    component_style: str = Field(min_length=1, max_length=1_000)
    refdes: str = Field(min_length=1, max_length=256)
    name: str | None = Field(default=None, max_length=1_000)
    value: str = Field(default="", max_length=4_096)
    x: float = Field(allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION)
    y: float = Field(allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION)
    sheet: int = Field(default=0, ge=0)
    pin_count: int = Field(ge=0, le=10_000)
    angle_deg: float = Field(default=0.0, allow_inf_nan=False)
    component_part: int = Field(default=0, ge=0)
    part_number: int = Field(default=0, ge=0)
    part_refdes: str | None = Field(default=None, max_length=256)
    part_name: str | None = Field(default=None, max_length=1_000)
    allow_shared_refdes: bool = False
    library_component_xml: str | None = None
    library_pattern_xml: list[str] = Field(default_factory=list, max_length=256)
    library_pad_style_xml: list[str] = Field(default_factory=list, max_length=256)

    @model_validator(mode="after")
    def validate_library_definitions(self) -> PlacePartOperation:
        definitions = [
            *([self.library_component_xml] if self.library_component_xml else []),
            *self.library_pattern_xml,
            *self.library_pad_style_xml,
        ]
        if self.library_component_xml is None and definitions:
            raise ValueError("library patterns require a component definition")
        if sum(len(item) for item in definitions) > 8 * 1024 * 1024:
            raise ValueError("embedded component definitions exceed 8 MiB")
        for definition in definitions:
            reject_forbidden_xml_declarations(
                definition,
                error_type=ValueError,
                context="fragment",
            )
        return self


class PcbSyncComponent(StrictModel):
    refdes: str = Field(min_length=1, max_length=256)
    name: str = Field(default="", max_length=1_000)
    value: str = Field(default="", max_length=4_096)
    pattern_style: str = Field(min_length=1, max_length=1_000)
    x: float = Field(allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION)
    y: float = Field(allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION)
    side: Literal["Top", "Bottom"] = "Top"
    pad_numbers: list[str] = Field(min_length=1, max_length=10_000)
    fields: dict[str, str] = Field(default_factory=dict)

    @field_validator("pad_numbers")
    @classmethod
    def validate_pad_numbers(cls, values: list[str]) -> list[str]:
        normalized = [value.strip() for value in values]
        if any(not value for value in normalized):
            raise ValueError("PCB pad numbers cannot be empty")
        if len({value.casefold() for value in normalized}) != len(normalized):
            raise ValueError("PCB pad numbers must be unique within a component")
        return normalized


class PcbSyncEndpoint(StrictModel):
    refdes: str = Field(min_length=1, max_length=256)
    pad_number: str = Field(min_length=1, max_length=256)


class PcbSyncNet(StrictModel):
    name: str = Field(min_length=1, max_length=1_000)
    endpoints: list[PcbSyncEndpoint] = Field(min_length=1, max_length=100_000)


class SyncSchematicToPcbOperation(SemanticOperation):
    kind: Literal["sync_schematic_to_pcb"] = "sync_schematic_to_pcb"
    schematic_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    components: list[PcbSyncComponent] = Field(min_length=1, max_length=10_000)
    nets: list[PcbSyncNet] = Field(default_factory=list, max_length=100_000)
    pattern_xml: list[str] = Field(default_factory=list, max_length=10_000)
    pad_style_xml: list[str] = Field(default_factory=list, max_length=10_000)
    update_existing_properties: bool = True
    create_ratlines: bool = True
    allow_reconnect: bool = False
    reconciliation_mode: Literal["additive", "exact"] = "additive"
    allow_locked_reconciliation: bool = False
    # Exact mode on a routed board: a changed net keeps its traces, except those that
    # end on a pad the net no longer has.
    keep_routing: bool = False

    @model_validator(mode="after")
    def validate_unique_names(self) -> SyncSchematicToPcbOperation:
        refdes = [item.refdes.casefold() for item in self.components]
        if len(set(refdes)) != len(refdes):
            raise ValueError("sync components must have unique RefDes values")
        nets = [item.name.casefold() for item in self.nets]
        if len(set(nets)) != len(nets):
            raise ValueError("sync nets must have unique names")
        definitions = [*self.pattern_xml, *self.pad_style_xml]
        if sum(len(item) for item in definitions) > 64 * 1024 * 1024:
            raise ValueError("embedded pattern definitions exceed 64 MiB")
        for definition in definitions:
            reject_forbidden_xml_declarations(
                definition,
                error_type=ValueError,
                context="pattern_definition",
            )
        return self


class PinEndpoint(StrictModel):
    refdes: str | None = Field(default=None, min_length=1, max_length=256)
    part_id: str | None = Field(default=None, min_length=1, max_length=512)
    pin: int = Field(ge=0, le=100_000)

    @model_validator(mode="after")
    def require_single_reference(self) -> PinEndpoint:
        if (self.refdes is None) == (self.part_id is None):
            raise ValueError("exactly one of refdes or part_id is required")
        return self


class ConnectPinsOperation(SemanticOperation):
    kind: Literal["connect_pins"] = "connect_pins"
    net: str = Field(
        min_length=1, max_length=1_000, description=_SCHEMATIC_NET_REFERENCE_DESCRIPTION
    )
    pins: list[PinEndpoint] = Field(min_length=1, max_length=10_000)
    allow_reconnect: bool = False


class DisconnectPinsOperation(SelectorOperation):
    kind: Literal["disconnect_pins"] = "disconnect_pins"


class WireEndpoint(StrictModel):
    type: Literal["Pin", "Wire", "Free"]
    refdes: str | None = Field(default=None, min_length=1, max_length=256)
    part_id: str | None = Field(default=None, min_length=1, max_length=512)
    pin: int | None = Field(default=None, ge=0, le=100_000)
    wire_id: str | None = Field(default=None, min_length=1, max_length=512)
    point_index: int | None = Field(default=None, ge=0, le=100_000)

    @model_validator(mode="after")
    def validate_reference(self) -> WireEndpoint:
        if self.type == "Pin":
            if (self.refdes is None) == (self.part_id is None):
                raise ValueError("a Pin endpoint requires exactly one of refdes or part_id")
            if self.pin is None:
                raise ValueError("a Pin endpoint requires a pin index")
        elif self.type == "Wire" and self.wire_id is None:
            raise ValueError("a Wire endpoint requires wire_id")
        return self


class WirePathPoint(StrictModel):
    x: float = Field(allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION)
    y: float = Field(allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION)


class AddWireOperation(SemanticOperation):
    kind: Literal["add_wire"] = "add_wire"
    net: str = Field(
        min_length=1, max_length=1_000, description=_SCHEMATIC_NET_REFERENCE_DESCRIPTION
    )
    sheet: int = Field(default=0, ge=0)
    points: list[WirePathPoint] = Field(min_length=2, max_length=10_000)
    start: WireEndpoint
    end: WireEndpoint
    hidden_power: bool = False
    # "enforce" refuses wires that cannot be routed clear of their pins'
    # symbol bodies; "best_effort" keeps connectivity-safe replacement geometry
    # (for example reroute plans) when no escape-compliant route exists.
    pin_escape_policy: Literal["enforce", "best_effort"] = "enforce"


class DeleteWireOperation(SelectorOperation):
    kind: Literal["delete_wire"] = "delete_wire"


class AddNetLabelOperation(SemanticOperation):
    """Add a visual annotation; native Net Port parts carry cross-sheet connectivity."""

    kind: Literal["add_net_label"] = "add_net_label"
    net: str = Field(
        min_length=1, max_length=1_000, description=_SCHEMATIC_NET_REFERENCE_DESCRIPTION
    )
    x: float = Field(allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION)
    y: float = Field(allow_inf_nan=False, description=_MM_FIELD_DESCRIPTION)
    sheet: int = Field(default=0, ge=0)
    text: str | None = Field(default=None, min_length=1, max_length=1_000)
    font_size: int = Field(default=4, ge=1, le=1_000)
    horizontal_align: Literal["Left", "Center", "Right"] = "Left"


class SetPanelizationOperation(SemanticOperation):
    kind: Literal["set_panelization"] = "set_panelization"
    panel_type: Literal["V-Scoring", "Tab Routing"] = "V-Scoring"
    columns: int = Field(default=2, ge=1, le=100)
    rows: int = Field(default=1, ge=1, le=100)
    column_spacing: float = Field(
        default=0.0,
        ge=0.0,
        le=500.0,
        allow_inf_nan=False,
        description=_MM_FIELD_DESCRIPTION,
    )
    row_spacing: float = Field(
        default=0.0,
        ge=0.0,
        le=500.0,
        allow_inf_nan=False,
        description=_MM_FIELD_DESCRIPTION,
    )
    rail_left: float = Field(
        default=0.0,
        ge=0.0,
        le=500.0,
        allow_inf_nan=False,
        description=_MM_FIELD_DESCRIPTION,
    )
    rail_right: float = Field(
        default=0.0,
        ge=0.0,
        le=500.0,
        allow_inf_nan=False,
        description=_MM_FIELD_DESCRIPTION,
    )
    rail_top: float = Field(
        default=0.0,
        ge=0.0,
        le=500.0,
        allow_inf_nan=False,
        description=_MM_FIELD_DESCRIPTION,
    )
    rail_bottom: float = Field(
        default=0.0,
        ge=0.0,
        le=500.0,
        allow_inf_nan=False,
        description=_MM_FIELD_DESCRIPTION,
    )
    tab_width: float = Field(
        default=13.5,
        gt=0.0,
        le=500.0,
        allow_inf_nan=False,
        description=_MM_FIELD_DESCRIPTION,
    )
    tab_radius: float = Field(
        default=3.6,
        ge=0.0,
        le=100.0,
        allow_inf_nan=False,
        description=_MM_FIELD_DESCRIPTION,
    )
    tab_step: float = Field(
        default=225.0,
        gt=0.0,
        le=10_000.0,
        allow_inf_nan=False,
        description=_MM_FIELD_DESCRIPTION,
    )
    hole_diameter: float = Field(
        default=2.4,
        gt=0.0,
        le=100.0,
        allow_inf_nan=False,
        description=_MM_FIELD_DESCRIPTION,
    )
    hole_step: float = Field(
        default=3.6,
        gt=0.0,
        le=1_000.0,
        allow_inf_nan=False,
        description=_MM_FIELD_DESCRIPTION,
    )
    hole_inset: float = Field(
        default=0.0,
        ge=0.0,
        le=500.0,
        allow_inf_nan=False,
        description=_MM_FIELD_DESCRIPTION,
    )
    hole_keepout: float = Field(
        default=3.0,
        ge=0.0,
        le=500.0,
        allow_inf_nan=False,
        description=_MM_FIELD_DESCRIPTION,
    )
    combined_radius: float = Field(
        default=1.5,
        ge=0.0,
        le=100.0,
        allow_inf_nan=False,
        description=_MM_FIELD_DESCRIPTION,
    )
    keep_material: bool = False
    border_tabs: Literal[0, 1, 2] = 0


class ClearPanelizationOperation(SemanticOperation):
    kind: Literal["clear_panelization"] = "clear_panelization"


class AddCopperPoursOperation(SemanticOperation):
    """Full-board pours of one net, optionally with a grid of free stitching vias."""

    kind: Literal["add_copper_pours"] = "add_copper_pours"
    net: str = Field(min_length=1, max_length=1_000)
    layers: list[str] = Field(
        default_factory=lambda: ["Top", "Bottom"], min_length=1, max_length=32
    )
    clearance_mm: float = Field(default=0.2, ge=0.0, le=10.0)
    board_clearance_mm: float = Field(default=0.2, ge=0.0, le=10.0)
    spoke_width_mm: float = Field(default=0.3, gt=0.0, le=10.0)
    stitch_pitch_mm: float | None = Field(default=None, gt=0.0, le=100.0)
    stitch_edge_mm: float = Field(default=1.0, ge=0.0, le=100.0)
    extra_vias: list[dict[str, float]] = Field(default_factory=list, max_length=2_048)


class DeleteCopperPoursOperation(SemanticOperation):
    kind: Literal["delete_copper_pours"] = "delete_copper_pours"
    net: str = Field(min_length=1, max_length=1_000)
    layers: list[str] | None = Field(default=None, min_length=1, max_length=32)
    remove_stitching_vias: bool = True


class SetCopperPourBoundaryOperation(SemanticOperation):
    """Give one copper pour a new boundary; the copper needs a native refill."""

    kind: Literal["set_copper_pour_boundary"] = "set_copper_pour_boundary"
    net: str = Field(min_length=1, max_length=1_000)
    layer: str = Field(min_length=1, max_length=200)
    # the pour's present bounding box in mm (min x, min y, max x, max y): a net may hold
    # several pours on one layer
    box: list[float] = Field(min_length=4, max_length=4)
    points: list[dict[str, float]] = Field(min_length=3, max_length=256)


class SetBoardOutlineOperation(SemanticOperation):
    """Replace the board outline with a straight-edged polygon."""

    kind: Literal["set_board_outline"] = "set_board_outline"
    points: list[dict[str, float]] = Field(min_length=3, max_length=256)


class DeletePartsOperation(SelectorOperation):
    kind: Literal["delete_parts"] = "delete_parts"


class MergeNetsOperation(SemanticOperation):
    """Make the pins or pads, wires or traces and pours of ``sources`` part of ``target``."""

    kind: Literal["merge_nets"] = "merge_nets"
    target: str = Field(min_length=1, max_length=1_000, description="Name of the net that stays.")
    sources: list[str] = Field(
        min_length=1, max_length=64, description="Names of the nets that become part of it."
    )
    # a pair whose nets grow is judged over its whole new length: review checks named here may
    # count more errors after the merge (the caller's decision, as accept_overlaps is)
    accept_checks: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(
        default_factory=list, max_length=8
    )

    @model_validator(mode="after")
    def validate_distinct(self) -> MergeNetsOperation:
        if len({self.target, *self.sources}) != len(self.sources) + 1:
            raise ValueError("merge_nets names each net once")
        return self


class DeleteNetLabelsOperation(SemanticOperation):
    kind: Literal["delete_net_labels"] = "delete_net_labels"
    net: str = Field(
        min_length=1, max_length=1_000, description=_SCHEMATIC_NET_REFERENCE_DESCRIPTION
    )
    sheet: int | None = Field(default=None, ge=0, le=255)


_OPERATION_TYPES: dict[str, type[SemanticOperation]] = {
    "move_components": MoveComponentsOperation,
    "rotate_components": RotateComponentsOperation,
    "set_component_side": SetComponentSideOperation,
    "set_component_lock": SetComponentLockOperation,
    "set_component_value": SetComponentValueOperation,
    "set_component_properties": SetComponentPropertiesOperation,
    "set_component_pattern": SetComponentPatternOperation,
    "group_components": GroupComponentsOperation,
    "ungroup_components": UngroupComponentsOperation,
    "move_board_texts": MoveBoardTextsOperation,
    "rotate_board_texts": RotateBoardTextsOperation,
    "set_text_visibility": SetTextVisibilityOperation,
    "set_text_style": SetTextStyleOperation,
    "set_pin_no_connect": SetPinNoConnectOperation,
    "rename_net": RenameNetOperation,
    "update_net_class_rules": UpdateNetClassRulesOperation,
    "assign_nets_to_class": AssignNetsToClassOperation,
    "add_testpoint": AddTestpointOperation,
    "move_testpoints": MoveTestpointsOperation,
    "remove_testpoints": RemoveTestpointsOperation,
    "add_trace": AddTraceOperation,
    "add_differential_pair_route": AddDifferentialPairRouteOperation,
    "replace_trace": ReplaceTraceOperation,
    "apply_trace_edits": ApplyTraceEditsOperation,
    "join_trace_ends": JoinTraceEndsOperation,
    "delete_trace": DeleteTraceOperation,
    "set_trace_width": SetTraceWidthOperation,
    "add_via": AddViaOperation,
    "move_via": MoveViaOperation,
    "delete_via": DeleteViaOperation,
    "set_via_style": SetViaStyleOperation,
    "add_sheet": AddSheetOperation,
    "place_part": PlacePartOperation,
    "sync_schematic_to_pcb": SyncSchematicToPcbOperation,
    "connect_pins": ConnectPinsOperation,
    "disconnect_pins": DisconnectPinsOperation,
    "add_wire": AddWireOperation,
    "delete_wire": DeleteWireOperation,
    "add_net_label": AddNetLabelOperation,
    "set_panelization": SetPanelizationOperation,
    "clear_panelization": ClearPanelizationOperation,
    "add_copper_pours": AddCopperPoursOperation,
    "delete_copper_pours": DeleteCopperPoursOperation,
    "set_copper_pour_boundary": SetCopperPourBoundaryOperation,
    "delete_parts": DeletePartsOperation,
    "merge_nets": MergeNetsOperation,
    "delete_net_labels": DeleteNetLabelsOperation,
    "set_board_outline": SetBoardOutlineOperation,
}

OperationKind = Literal[
    "move_components",
    "rotate_components",
    "set_component_side",
    "set_component_lock",
    "set_component_value",
    "set_component_properties",
    "set_component_pattern",
    "group_components",
    "ungroup_components",
    "move_board_texts",
    "rotate_board_texts",
    "set_text_visibility",
    "set_text_style",
    "set_pin_no_connect",
    "rename_net",
    "update_net_class_rules",
    "assign_nets_to_class",
    "add_testpoint",
    "move_testpoints",
    "remove_testpoints",
    "add_trace",
    "add_differential_pair_route",
    "replace_trace",
    "apply_trace_edits",
    "join_trace_ends",
    "delete_trace",
    "set_trace_width",
    "add_via",
    "move_via",
    "delete_via",
    "set_via_style",
    "add_sheet",
    "place_part",
    "sync_schematic_to_pcb",
    "connect_pins",
    "disconnect_pins",
    "add_wire",
    "delete_wire",
    "add_net_label",
    "set_panelization",
    "clear_panelization",
    "add_copper_pours",
    "delete_copper_pours",
    "set_copper_pour_boundary",
    "delete_parts",
    "merge_nets",
    "delete_net_labels",
    "set_board_outline",
]


class StagedOperationInput(BaseModel):
    """Schema envelope that publishes the registry discriminator without narrowing payloads."""

    model_config = ConfigDict(extra="allow")

    kind: OperationKind


def semantic_operation_kinds() -> tuple[str, ...]:
    """Return the operation registry keys used by parser and public schema parity tests."""

    return tuple(_OPERATION_TYPES)


def parse_semantic_operations(payload: list[dict[str, Any]]) -> list[SemanticOperation]:
    operations: list[SemanticOperation] = []
    for index, item in enumerate(payload):
        if not isinstance(item, dict):
            raise TypeError(f"Operation {index} must be a mapping")
        kind = item.get("kind")
        operation_type = _OPERATION_TYPES.get(str(kind))
        if operation_type is None:
            raise ValueError(f"Unsupported semantic operation kind: {kind!r}")
        operations.append(operation_type.model_validate(item))
    return operations
