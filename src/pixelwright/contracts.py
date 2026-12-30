"""Strict public input contracts; no rendering or persistence."""

import json
import math
from typing import Annotated, Literal, Union

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, StrictFloat, StrictInt, StrictStr, ValidationError

from .errors import PixelwrightError

MAX_PIXELS = 4_194_304
Identifier = Annotated[StrictStr, Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,63}$")]
Text = Annotated[StrictStr, Field(min_length=1, max_length=8192)]
Integer = StrictInt
Ratio = Annotated[StrictInt | StrictFloat, Field(ge=0.0, le=1.0)]
Target = Literal["layer", "composite", "atlas"]


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Point(Contract):
    x: Integer
    y: Integer


class Rect(Contract):
    x: Integer
    y: Integer
    width: Annotated[StrictInt, Field(ge=1, le=2048)]
    height: Annotated[StrictInt, Field(ge=1, le=2048)]


class GuideLine(Contract):
    start: Identifier
    end: Identifier


class ParallelPair(Contract):
    first: Identifier
    second: Identifier


class Guides(Contract):
    points: dict[Identifier, Point] = Field(default_factory=dict)
    lines: dict[Identifier, GuideLine] = Field(default_factory=dict)
    parallel: list[ParallelPair] = Field(default_factory=list)


class PaletteBudgetRule(Contract):
    min_ratio: Ratio | None = None
    max_ratio: Ratio | None = None


class StylePack(Contract):
    style_version: Literal[1] = 1
    palette: dict[Identifier, list[StrictInt]] = Field(default_factory=dict)
    palette_budget: dict[Identifier, PaletteBudgetRule] = Field(default_factory=dict)
    metrics: dict[Identifier, StrictInt | StrictFloat | StrictStr] = Field(default_factory=dict)
    references: list[StrictStr] = Field(default_factory=list)
    forbidden_notes: list[Text] = Field(default_factory=list)


class Requirement(Contract):
    id: Identifier
    text: Text
    targets: list[Target] = Field(default_factory=lambda: ["layer", "composite", "atlas"])


class AssetConfig(Contract):
    contract_version: Literal[1] = 1
    width: Annotated[StrictInt, Field(ge=1, le=2048)]
    height: Annotated[StrictInt, Field(ge=1, le=2048)]
    palette: dict[Identifier, list[StrictInt]] = Field(default_factory=dict)
    palette_budget: dict[Identifier, PaletteBudgetRule] = Field(default_factory=dict)
    layers: list[Identifier] = Field(min_length=1)
    requirements: list[Requirement] = Field(min_length=1)
    guides: Guides = Field(default_factory=Guides)


class BoundsCheck(Contract):
    kind: Literal["bounds"]
    id: Identifier
    rect: Rect | None


class ProbeCheck(Contract):
    kind: Literal["probe"]
    id: Identifier
    point: Point
    palette_id: Identifier


class LineCheck(Contract):
    kind: Literal["line"]
    id: Identifier
    start: Point | Identifier
    end: Point | Identifier
    palette_id: Identifier


class EdgeCheck(Contract):
    kind: Literal["edge"]
    id: Identifier
    start: Point | Identifier
    end: Point | Identifier
    palette_id: Identifier
    outside: Point
    outside_palette_id: Identifier


class GuideCheck(Contract):
    kind: Literal["guide_line"]
    id: Identifier
    guide: Identifier
    palette_id: Identifier


Check = Annotated[Union[BoundsCheck, ProbeCheck, LineCheck, EdgeCheck, GuideCheck], Field(discriminator="kind")]
Run = Annotated[tuple[StrictInt, Identifier], BeforeValidator(lambda value: tuple(value) if type(value) is list else value)]


class LayerPlan(Contract):
    id: Identifier
    rows: list[list[Run]]
    rationale: Text
    checks: list[Check] = Field(min_length=2)


class Revision(Contract):
    rect: Rect
    reason: Text
    geometry_reason: Text | None = None


class RequirementCheck(Contract):
    id: Identifier
    passed: bool
    observation: Text


class AtlasEntry(Contract):
    name: Identifier
    layer_ids: list[Identifier] = Field(min_length=1)
    crop: Rect
    anchor: Point
    state: Identifier
    direction: Identifier


class AtlasSpec(Contract):
    max_width: Annotated[StrictInt, Field(ge=1, le=2048)]
    padding: Annotated[StrictInt, Field(ge=0, le=2048)] = 1
    entries: list[AtlasEntry] = Field(min_length=1)


def parse(model: type[Contract], value: object):
    if isinstance(value, model):
        return value
    try:
        # JSON 数组是 RLE 的公开格式；JSON 校验保留严格整数与布尔隔离。
        return model.model_validate_json(json.dumps(value, ensure_ascii=False, allow_nan=False))
    except (ValidationError, TypeError, ValueError) as exc:
        incomplete = isinstance(exc, ValidationError) and any(error["type"] == "missing" for error in exc.errors())
        raise PixelwrightError("plan_incomplete" if incomplete else "plan_invalid", f"Invalid {model.__name__}: {exc}") from exc


def unique(values: list[str], label: str) -> None:
    if len(values) != len(set(values)):
        raise PixelwrightError("plan_invalid", f"{label} must be unique.")


def point_in_canvas(point: Point, config: AssetConfig) -> None:
    if not (0 <= point.x < config.width and 0 <= point.y < config.height):
        raise PixelwrightError("plan_invalid", "Point is outside the native canvas.", point.model_dump())


def rect_in_canvas(rect: Rect, config: AssetConfig) -> None:
    if rect.x < 0 or rect.y < 0 or rect.x + rect.width > config.width or rect.y + rect.height > config.height:
        raise PixelwrightError("plan_invalid", "Rectangle is outside the native canvas.", rect.model_dump())


def resolve_point(point: Point | str, config: AssetConfig) -> Point:
    if isinstance(point, Point):
        return point
    if point not in config.guides.points:
        raise PixelwrightError("plan_invalid", f"Unknown guide point: {point}")
    return config.guides.points[point]


def validate_rgba(name: str, color: list[int]) -> None:
    if len(color) != 4 or any(type(v) is not int or not 0 <= v <= 255 for v in color):
        raise PixelwrightError("plan_invalid", f"Palette {name} must be four integer bytes.")
    if color[3] not in (0, 255) or (color[3] == 0 and color != [0, 0, 0, 0]):
        raise PixelwrightError("plan_invalid", f"Palette {name}: alpha must be 0 or 255; transparent is [0,0,0,0].")


def validate_palette_budget(budget: dict[str, PaletteBudgetRule], palette: dict[str, list[int]]) -> None:
    for name, rule in budget.items():
        if name not in palette:
            raise PixelwrightError("plan_invalid", f"Palette budget references unknown palette ID: {name}")
        if palette[name][3] != 255:
            raise PixelwrightError("plan_invalid", f"Palette budget applies only to opaque colors: {name}")
        if rule.min_ratio is None and rule.max_ratio is None:
            raise PixelwrightError("plan_invalid", f"Palette budget rule for {name} must specify min_ratio and/or max_ratio.")
        for bound in (rule.min_ratio, rule.max_ratio):
            if bound is not None and not math.isfinite(bound):
                raise PixelwrightError("plan_invalid", f"Palette budget ratio for {name} must be finite.")
        if rule.min_ratio is not None and rule.max_ratio is not None and rule.min_ratio > rule.max_ratio:
            raise PixelwrightError("plan_invalid", f"Palette budget min_ratio exceeds max_ratio for {name}.")


def validate_style(style: StylePack) -> None:
    for name, color in style.palette.items():
        validate_rgba(name, color)
    if style.palette_budget:
        if not style.palette:
            raise PixelwrightError("plan_invalid", "Style pack palette_budget requires a matching palette.")
        validate_palette_budget(style.palette_budget, style.palette)
    for key, value in style.metrics.items():
        if type(value) is float and not math.isfinite(value):
            raise PixelwrightError("plan_invalid", f"Style metric {key} must be finite.")
    for ref in style.references:
        if not ref.strip():
            raise PixelwrightError("plan_invalid", "Style references must be nonempty paths.")


def apply_style_to_config(config: AssetConfig, style: StylePack) -> AssetConfig:
    """将共享 StylePack 合并到资产配置；资产调色板须继承或严格为共享调色板子集。"""
    validate_style(style)
    palette = dict(config.palette)
    if style.palette:
        if not palette:
            palette = {k: list(v) for k, v in style.palette.items()}
        else:
            for name, color in palette.items():
                if name not in style.palette or style.palette[name] != color:
                    raise PixelwrightError(
                        "plan_invalid",
                        f"Asset palette entry '{name}' does not match the shared style pack palette.",
                    )
    merged_budget: dict[str, PaletteBudgetRule] = {}
    for name, rule in style.palette_budget.items():
        if name in palette:
            merged_budget[name] = rule
    for name, rule in config.palette_budget.items():
        if name in merged_budget:
            base = merged_budget[name]
            if base.min_ratio is not None and (rule.min_ratio is None or rule.min_ratio < base.min_ratio):
                raise PixelwrightError("plan_invalid", f"Asset budget for '{name}' cannot loosen style min_ratio.")
            if base.max_ratio is not None and (rule.max_ratio is None or rule.max_ratio > base.max_ratio):
                raise PixelwrightError("plan_invalid", f"Asset budget for '{name}' cannot loosen style max_ratio.")
            merged_budget[name] = PaletteBudgetRule(
                min_ratio=max(v for v in (base.min_ratio, rule.min_ratio) if v is not None)
                if (base.min_ratio is not None or rule.min_ratio is not None)
                else None,
                max_ratio=min(v for v in (base.max_ratio, rule.max_ratio) if v is not None)
                if (base.max_ratio is not None or rule.max_ratio is not None)
                else None,
            )
        else:
            merged_budget[name] = rule
    return config.model_copy(update={"palette": palette, "palette_budget": merged_budget})


def validate_palette_updates(current_palette: dict[str, list[int]], updates: dict[str, list[int]]) -> dict[str, list[int]]:
    if not isinstance(updates, dict) or not updates:
        raise PixelwrightError("plan_incomplete", "Supply at least one palette color update.")
    merged = {name: list(color) for name, color in current_palette.items()}
    for name, color in updates.items():
        if name not in current_palette:
            raise PixelwrightError("plan_invalid", f"Unknown palette ID for revision: {name}")
        if not isinstance(color, list):
            raise PixelwrightError("plan_invalid", f"Palette {name} must be four integer bytes.")
        validate_rgba(name, color)
        if current_palette[name][3] != color[3]:
            raise PixelwrightError(
                "plan_invalid",
                f"Palette revision for '{name}' cannot switch between transparent and opaque alpha.",
            )
        merged[name] = list(color)
    if merged == current_palette:
        raise PixelwrightError("plan_invalid", "Palette revision must change at least one RGBA value.")
    return merged


def validate_config(config: AssetConfig) -> None:
    if config.width * config.height > MAX_PIXELS:
        raise PixelwrightError("plan_invalid", "Canvas exceeds 4,194,304 pixels.")
    if not config.palette:
        raise PixelwrightError("plan_invalid", "Palette must contain named RGBA colors.")
    for name, color in config.palette.items():
        validate_rgba(name, color)
    validate_palette_budget(config.palette_budget, config.palette)
    unique(config.layers, "Layer IDs")
    unique([r.id for r in config.requirements], "Requirement IDs")
    for requirement in config.requirements:
        if not requirement.targets:
            raise PixelwrightError("plan_invalid", "Every requirement needs at least one review target.")
        unique(requirement.targets, "Requirement targets")
    for point in config.guides.points.values():
        point_in_canvas(point, config)
    for line in config.guides.lines.values():
        a, b = resolve_point(line.start, config), resolve_point(line.end, config)
        if a == b:
            raise PixelwrightError("plan_invalid", "Guide lines need two different endpoints.")
    for pair in config.guides.parallel:
        if pair.first not in config.guides.lines or pair.second not in config.guides.lines:
            raise PixelwrightError("plan_invalid", "Parallel declarations must reference named guide lines.")


def validate_plan(plan: LayerPlan, config: AssetConfig) -> None:
    if plan.id not in config.layers:
        raise PixelwrightError("plan_invalid", f"Layer {plan.id} is not in the frozen ordered layer list.")
    if len(plan.rows) != config.height:
        raise PixelwrightError("plan_incomplete", f"Expected exactly {config.height} rows, including transparent rows.")
    for y, row in enumerate(plan.rows):
        if not row or any(length < 1 or color not in config.palette for length, color in row):
            raise PixelwrightError("plan_invalid", f"Row {y} has a nonpositive run or an unknown palette ID.")
        if sum(length for length, _ in row) != config.width:
            raise PixelwrightError("plan_incomplete", f"Row {y} must cover exactly {config.width} native pixels.")
    unique([check.id for check in plan.checks], "Geometry check IDs")
    if sum(check.kind == "bounds" for check in plan.checks) != 1 or not any(check.kind == "probe" for check in plan.checks):
        raise PixelwrightError("plan_incomplete", "Provide exactly one opaque-bounds check and at least one color probe.")
    for check in plan.checks:
        if isinstance(check, BoundsCheck):
            if check.rect:
                rect_in_canvas(check.rect, config)
            continue
        if check.palette_id not in config.palette:
            raise PixelwrightError("plan_invalid", f"Unknown check palette ID: {check.palette_id}")
        if isinstance(check, ProbeCheck):
            point_in_canvas(check.point, config)
        elif isinstance(check, GuideCheck):
            if check.guide not in config.guides.lines:
                raise PixelwrightError("plan_invalid", f"Unknown guide line: {check.guide}")
        else:
            a, b = resolve_point(check.start, config), resolve_point(check.end, config)
            point_in_canvas(a, config)
            point_in_canvas(b, config)
            if isinstance(check, EdgeCheck):
                if abs(check.outside.x) + abs(check.outside.y) != 1:
                    raise PixelwrightError("plan_invalid", "Edge outside offset must be one cardinal native pixel.")
                if check.outside_palette_id not in config.palette:
                    raise PixelwrightError("plan_invalid", "Unknown outside palette ID.")
                point_in_canvas(Point(x=a.x + check.outside.x, y=a.y + check.outside.y), config)
                point_in_canvas(Point(x=b.x + check.outside.x, y=b.y + check.outside.y), config)


def validate_atlas(spec: AtlasSpec, config: AssetConfig) -> None:
    unique([entry.name for entry in spec.entries], "Atlas entry names")
    for entry in spec.entries:
        unique(entry.layer_ids, "Atlas layer selection")
        if any(layer not in config.layers for layer in entry.layer_ids):
            raise PixelwrightError("plan_invalid", "Atlas selects an unknown layer.")
        if entry.layer_ids != [layer for layer in config.layers if layer in entry.layer_ids]:
            raise PixelwrightError("plan_invalid", "Atlas layer_ids must retain the frozen bottom-to-top order.")
        rect_in_canvas(entry.crop, config)
        if entry.crop.width + 2 * spec.padding > spec.max_width:
            raise PixelwrightError("plan_invalid", "Atlas entry plus padding exceeds max_width.")
        if not (0 <= entry.anchor.x <= entry.crop.width and 0 <= entry.anchor.y <= entry.crop.height):
            raise PixelwrightError("plan_invalid", "Native anchor is measured from the crop's top-left, within its edges.")
