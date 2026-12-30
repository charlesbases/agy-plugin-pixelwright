"""Independent Python RLE decoder and geometry/palette/atlas verification.

This module does not import the Aseprite executor or renderer. Its expectations
come only from the frozen planning contract, never from rendered output.
"""

from pathlib import Path

from PIL import Image

from .contracts import (AssetConfig, AtlasSpec, BoundsCheck, EdgeCheck, GuideCheck,
                        LayerPlan, PixelwrightError, Point, ProbeCheck, Rect, resolve_point)
from .storage import digest


def decode(plan: LayerPlan, config: AssetConfig) -> bytes:
    pixels = bytearray()
    for row in plan.rows:
        for count, palette_id in row:
            pixels.extend(bytes(config.palette[palette_id]) * count)
    if len(pixels) != config.width * config.height * 4:
        raise PixelwrightError("plan_incomplete", "Independent decoder found incomplete native pixel coverage.")
    return bytes(pixels)


def composite(plans: list[LayerPlan], config: AssetConfig) -> bytes:
    # 契约保证 alpha 仅为 0 或 255；使用二值 alpha mask 的 paste 与逐像素覆盖完全逐字节等价。
    canvas = Image.new("RGBA", (config.width, config.height), (0, 0, 0, 0))
    for plan in plans:
        layer_img = Image.frombytes("RGBA", (config.width, config.height), decode(plan, config))
        canvas.paste(layer_img, (0, 0), mask=layer_img.getchannel("A"))
    return canvas.tobytes()


def read_pixels(path: Path, width: int, height: int) -> bytes:
    try:
        with Image.open(path) as image:
            if image.size != (width, height):
                raise PixelwrightError("implementation_mismatch", "Actual image dimensions differ from the native contract.",
                                       {"actual": list(image.size), "expected": [width, height]})
            return image.convert("RGBA").tobytes()
    except (OSError, ValueError) as exc:
        raise PixelwrightError("tool_error", f"Cannot decode actual PNG: {path.name}: {exc}") from exc


def compare(actual: bytes, expected: bytes, width: int, protected: Rect | None = None) -> dict:
    if protected is None and actual == expected:
        return {"passed": True, "checked_pixels": len(expected) // 4, "mismatch_count": 0, "samples": []}
    mismatches = 0
    checked = 0
    samples = []
    for offset in range(0, len(expected), 4):
        index = offset // 4
        x, y = index % width, index // width
        if protected and protected.x <= x < protected.x + protected.width and protected.y <= y < protected.y + protected.height:
            continue
        checked += 1
        if actual[offset:offset + 4] != expected[offset:offset + 4]:
            mismatches += 1
            if len(samples) < 16:
                samples.append({"x": x, "y": y, "expected": list(expected[offset:offset + 4]),
                                "actual": list(actual[offset:offset + 4])})
    return {"passed": mismatches == 0, "checked_pixels": checked, "mismatch_count": mismatches, "samples": samples}


def line_points(a: Point, b: Point):
    # 独立的整数 Bresenham 检查，不依赖 Aseprite 画线行为。
    x, y = a.x, a.y
    dx, dy = abs(b.x - a.x), -abs(b.y - a.y)
    sx, sy = (1 if a.x < b.x else -1), (1 if a.y < b.y else -1)
    error = dx + dy
    while True:
        yield x, y
        if (x, y) == (b.x, b.y):
            break
        twice = 2 * error
        if twice >= dy:
            error += dy
            x += sx
        if twice <= dx:
            error += dx
            y += sy


def palette_analysis(pixels: bytes, config: AssetConfig, enforce_budget: bool = False) -> dict:
    """统计实际可见像素在命名调色板中的分布，并按需核对 palette_budget 占比上下限。"""
    total = config.width * config.height
    image = Image.frombytes("RGBA", (config.width, config.height), pixels)
    colors = image.getcolors(maxcolors=max(4096, len(config.palette) + 16))
    if colors is None:
        colors = image.getcolors(maxcolors=total)
    rgba_counts = {rgba: count for count, rgba in colors}
    transparent = sum(count for rgba, count in rgba_counts.items() if rgba[3] == 0)
    opaque = total - transparent
    known_opaque = {tuple(color) for color in config.palette.values() if color[3] == 255}
    unmapped = sum(count for rgba, count in rgba_counts.items() if rgba[3] != 0 and rgba not in known_opaque)

    distribution = {}
    for name, color in config.palette.items():
        if color[3] != 255:
            continue
        count = rgba_counts.get(tuple(color), 0)
        ratio = round(count / opaque, 6) if opaque else 0.0
        distribution[name] = {"pixels": count, "opaque_ratio": ratio}

    budget_checks = []
    if enforce_budget and config.palette_budget:
        for name, rule in config.palette_budget.items():
            count = rgba_counts.get(tuple(config.palette[name]), 0)
            ratio = (count / opaque) if opaque else 0.0
            ok = (rule.min_ratio is None or ratio >= rule.min_ratio) and (rule.max_ratio is None or ratio <= rule.max_ratio)
            budget_checks.append({
                "palette_id": name,
                "pixels": count,
                "opaque_ratio": round(ratio, 6),
                "min_ratio": rule.min_ratio,
                "max_ratio": rule.max_ratio,
                "passed": ok,
            })

    return {
        "passed": all(item["passed"] for item in budget_checks),
        "total_pixels": total,
        "opaque_pixels": opaque,
        "transparent_pixels": transparent,
        "unmapped_opaque_pixels": unmapped,
        "distribution": distribution,
        "budget_checks": budget_checks,
    }


def geometry(actual: bytes, plan: LayerPlan, config: AssetConfig) -> dict:
    def pixel(x: int, y: int) -> list[int]:
        offset = (y * config.width + x) * 4
        return list(actual[offset:offset + 4])

    results = []
    for check in plan.checks:
        failures = []
        count = 0
        if isinstance(check, BoundsCheck):
            image = Image.frombytes("RGBA", (config.width, config.height), actual)
            bounds = image.getchannel("A").getbbox()
            expected = None if check.rect is None else (check.rect.x, check.rect.y,
                       check.rect.x + check.rect.width, check.rect.y + check.rect.height)
            count = config.width * config.height
            if bounds != expected:
                failures.append({"expected_bounds": expected, "actual_bounds": bounds})
        elif isinstance(check, ProbeCheck):
            count = 1
            value = pixel(check.point.x, check.point.y)
            if value != config.palette[check.palette_id]:
                failures.append({"x": check.point.x, "y": check.point.y, "actual": value})
        else:
            if isinstance(check, GuideCheck):
                guide = config.guides.lines[check.guide]
                a, b = resolve_point(guide.start, config), resolve_point(guide.end, config)
            else:
                a, b = resolve_point(check.start, config), resolve_point(check.end, config)
            for x, y in line_points(a, b):
                count += 1
                if pixel(x, y) != config.palette[check.palette_id]:
                    failures.append({"x": x, "y": y, "actual": pixel(x, y)})
                if isinstance(check, EdgeCheck):
                    count += 1
                    nx, ny = x + check.outside.x, y + check.outside.y
                    if pixel(nx, ny) != config.palette[check.outside_palette_id]:
                        failures.append({"x": nx, "y": ny, "actual": pixel(nx, ny), "outside": True})
        results.append({"id": check.id, "kind": check.kind, "passed": not failures,
                        "checked_pixels": count, "failure_count": len(failures), "samples": failures[:16]})
    for pair in config.guides.parallel:
        first, second = config.guides.lines[pair.first], config.guides.lines[pair.second]
        a, b = resolve_point(first.start, config), resolve_point(first.end, config)
        c, d = resolve_point(second.start, config), resolve_point(second.end, config)
        cross = (b.x - a.x) * (d.y - c.y) - (b.y - a.y) * (d.x - c.x)
        results.append({"kind": "declared_parallel", "first": pair.first, "second": pair.second,
                        "cross_product": cross, "passed": cross == 0, "checked_pixels": 0})
    return {"passed": all(result["passed"] for result in results), "checks": results,
            "coverage": "Opaque bounds, explicit probes, declared integer line/edge pixels and guide-vector parallelism only; no universal geometry or aesthetic guarantee."}


def verify_inspection(config: AssetConfig, plans: list[LayerPlan], inspection: dict, folder: Path,
                      target: str, layer_id: str | None, baseline: tuple[dict, Path] | None = None,
                      revision_rect: Rect | None = None) -> dict:
    expected_order = [plan.id for plan in plans]
    layers = inspection.get("layers", [])
    structural = []
    if (inspection.get("width"), inspection.get("height"), inspection.get("frames")) != (config.width, config.height, 1):
        structural.append("Canvas dimensions or frame count differ.")
    if [layer["name"] for layer in layers] != expected_order:
        structural.append("Actual ASE layer identity/order differs from the approved sequence.")
    for layer in layers:
        if not (layer["opacity"] == 255 and layer["normal_blend"] and layer["visible"] and not layer["background"]
                and layer["cel_opacity"] == 255 and layer["z_index"] == 0 and layer["cel_count"] <= 1):
            structural.append(f"Unsupported actual layer/cel properties: {layer['name']}")
    if structural:
        return {"passed": False, "classification": "implementation_mismatch", "structure_errors": structural}
    checks = {}
    geometry_results = {}
    actual_by_layer = {}
    for layer, plan in zip(layers, plans):
        actual = read_pixels(folder / layer["file"], config.width, config.height)
        actual_by_layer[plan.id] = actual
        checks[plan.id] = compare(actual, decode(plan, config), config.width)
        if plan.id == layer_id or target == "composite":
            geometry_results[plan.id] = geometry(actual, plan, config)
    actual_composite = read_pixels(folder / "composite.png", config.width, config.height)
    composite_check = compare(actual_composite, composite(plans, config), config.width)
    # 调色板预算仅在合成视角强制门禁，避免单装饰层误报；各层与合成的色彩分布均客观输出。
    palette_report = palette_analysis(actual_composite, config, enforce_budget=(target == "composite"))
    layer_distribution = palette_analysis(actual_by_layer[layer_id], config, enforce_budget=False)["distribution"] if layer_id and layer_id in actual_by_layer else None
    protected = {}
    if baseline and layer_id is not None:
        old_inspection, old_folder = baseline
        old_layers = {layer["name"]: layer for layer in old_inspection["layers"]}
        for layer in layers:
            if layer["name"] == layer_id or layer["name"] not in old_layers:
                continue
            old = old_layers[layer["name"]]
            old_pixels = read_pixels(old_folder / old["file"], config.width, config.height)
            comparison = compare(actual_by_layer[layer["name"]], old_pixels, config.width)
            comparison["metadata_preserved"] = {k: v for k, v in layer.items() if k != "file"} == {k: v for k, v in old.items() if k != "file"}
            comparison["passed"] = comparison["passed"] and comparison["metadata_preserved"]
            protected[layer["name"]] = comparison
        if revision_rect:
            old_layer = old_layers[layer_id]
            old_pixels = read_pixels(old_folder / old_layer["file"], config.width, config.height)
            protected["edited_layer_outside_rect"] = compare(actual_by_layer[layer_id], old_pixels, config.width, revision_rect)
            old_composite = read_pixels(old_folder / "composite.png", config.width, config.height)
            protected["composite_outside_rect"] = compare(actual_composite, old_composite, config.width, revision_rect)
    pixels_pass = all(check["passed"] for check in checks.values()) and composite_check["passed"] and all(check["passed"] for check in protected.values())
    geometry_pass = all(check["passed"] for check in geometry_results.values())
    style_pass = palette_report["passed"]
    if not pixels_pass:
        classification = "implementation_mismatch"
    elif not geometry_pass:
        classification = "plan_geometry_failure"
    elif not style_pass:
        classification = "plan_style_failure"
    else:
        classification = "pass"
    report = {
        "passed": pixels_pass and geometry_pass and style_pass,
        "classification": classification,
        "layer_pixels": checks,
        "composite_pixels": composite_check,
        "protected_content": protected,
        "geometry": geometry_results,
        "palette_distribution": palette_report,
        "source_plan_hashes": {plan.id: digest(plan.model_dump(mode="json")) for plan in plans},
        "visual_approval": False,
    }
    if layer_distribution is not None:
        report["layer_palette_distribution"] = layer_distribution
    return report


def verify_atlas(config: AssetConfig, plans: list[LayerPlan], spec: AtlasSpec, metadata: dict, atlas_path: Path,
                 master_hash: str) -> dict:
    # 验证器独立推算排版与元数据，不使用生产端的排版函数或绘制像素。
    x = y = spec.padding
    row_height = 0
    placements = []
    for entry in spec.entries:
        if x + entry.crop.width + spec.padding > spec.max_width:
            x = spec.padding
            y += row_height + spec.padding
            row_height = 0
        placements.append({"name": entry.name, "rect": {"x": x, "y": y, "width": entry.crop.width, "height": entry.crop.height},
                           "crop": entry.crop.model_dump(), "canvas": {"width": config.width, "height": config.height},
                           "anchor": entry.anchor.model_dump(), "layer_ids": entry.layer_ids, "state": entry.state,
                           "direction": entry.direction})
        x += entry.crop.width + spec.padding
        row_height = max(row_height, entry.crop.height)
    height = y + row_height + spec.padding
    expected_metadata = {"format": 1, "width": spec.max_width, "height": height, "padding": spec.padding,
                         "entries": placements, "source_master_hash": master_hash,
                         "source_plan_hashes": {plan.id: digest(plan.model_dump(mode="json")) for plan in plans},
                         "spec_hash": digest(spec.model_dump(mode="json")), "rotation": False, "scale": 1}
    if metadata != expected_metadata:
        return {"passed": False, "classification": "implementation_mismatch", "metadata_match": False,
                "message": "Atlas metadata differs from the independently reconstructed layout and source digests."}
    expected = Image.new("RGBA", (spec.max_width, height), (0, 0, 0, 0))
    for entry, placement in zip(spec.entries, placements):
        selected = [plan for plan in plans if plan.id in entry.layer_ids]
        image = Image.frombytes("RGBA", (config.width, config.height), composite(selected, config))
        crop = entry.crop
        region = image.crop((crop.x, crop.y, crop.x + crop.width, crop.y + crop.height))
        expected.paste(region, (placement["rect"]["x"], placement["rect"]["y"]))
    comparison = compare(read_pixels(atlas_path, spec.max_width, height), expected.tobytes(), spec.max_width)
    return {"passed": comparison["passed"], "classification": "pass" if comparison["passed"] else "implementation_mismatch",
            "metadata_match": True, "bounds_and_nonoverlap": True, "padding_included": True, "pixels": comparison,
            "source_master_hash": master_hash, "source_plan_hashes": expected_metadata["source_plan_hashes"], "visual_approval": False}
