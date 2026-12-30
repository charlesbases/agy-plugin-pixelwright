"""Pure-stdlib parametric pixel canvas for authoring exact Pixelwright RLE plans.

Authored plans must come from design intent and coordinates BEFORE drawing;
never inspect a rendered or generated image to reverse-engineer a plan.
"""

from __future__ import annotations

import json
from pathlib import Path


def encode_rows(grid: list[list[str]]) -> list[list[list]]:
    """Convert a 2D matrix of palette IDs into canonical Pixelwright RLE rows."""
    encoded: list[list[list]] = []
    for row in grid:
        if not row:
            raise ValueError("Grid rows must be non-empty.")
        runs: list[list] = []
        for color in row:
            if runs and runs[-1][1] == color:
                runs[-1][0] += 1
            else:
                runs.append([1, color])
        encoded.append(runs)
    return encoded


def bresenham_points(x0: int, y0: int, x1: int, y1: int):
    """Integer Bresenham line points matching verification.line_points."""
    x, y = x0, y0
    dx, dy = abs(x1 - x0), -abs(y1 - y0)
    sx, sy = (1 if x0 < x1 else -1), (1 if y0 < y1 else -1)
    error = dx + dy
    while True:
        yield x, y
        if (x, y) == (x1, y1):
            break
        twice = 2 * error
        if twice >= dy:
            error += dy
            x += sx
        if twice <= dx:
            error += dx
            y += sy


class PixelCanvas:
    """Parametric native-pixel canvas compiling directly to a strict LayerPlan."""

    def __init__(self, width: int, height: int, transparent: str = "clear"):
        if width < 1 or height < 1 or width > 2048 or height > 2048 or width * height > 4_194_304:
            raise ValueError("Canvas dimensions exceed native Pixelwright limits.")
        self.width = width
        self.height = height
        self.transparent = transparent
        self.grid: list[list[str]] = [[transparent] * width for _ in range(height)]

    def _in_bounds(self, x: int, y: int) -> bool:
        return 0 <= x < self.width and 0 <= y < self.height

    def set(self, x: int, y: int, color: str) -> None:
        if not self._in_bounds(x, y):
            raise IndexError(f"Pixel ({x}, {y}) is outside {self.width}x{self.height} canvas.")
        self.grid[y][x] = color

    def get(self, x: int, y: int) -> str:
        if not self._in_bounds(x, y):
            raise IndexError(f"Pixel ({x}, {y}) is outside {self.width}x{self.height} canvas.")
        return self.grid[y][x]

    def fill_rect(self, x: int, y: int, width: int, height: int, color: str) -> None:
        for py in range(y, y + height):
            for px in range(x, x + width):
                self.set(px, py, color)

    def stroke_rect(self, x: int, y: int, width: int, height: int, color: str, thickness: int = 1) -> None:
        if thickness < 1:
            raise ValueError("thickness must be >= 1.")
        for t in range(thickness):
            x0, y0 = x + t, y + t
            w, h = width - 2 * t, height - 2 * t
            if w <= 0 or h <= 0:
                break
            for px in range(x0, x0 + w):
                self.set(px, y0, color)
                self.set(px, y0 + h - 1, color)
            for py in range(y0, y0 + h):
                self.set(x0, py, color)
                self.set(x0 + w - 1, py, color)

    def bevel_rect(
        self,
        x: int,
        y: int,
        width: int,
        height: int,
        fill: str,
        light: str,
        dark: str,
        *,
        border: str | None = None,
        corner: str | None = None,
        thickness: int = 1,
    ) -> None:
        """Draw a crisp pixel panel with top/left light bevel, bottom/right dark bevel, and optional outer border."""
        self.fill_rect(x, y, width, height, fill)
        inset = 0
        if border is not None:
            self.stroke_rect(x, y, width, height, border, thickness=1)
            inset = 1
        bx, by = x + inset, y + inset
        bw, bh = width - 2 * inset, height - 2 * inset
        for t in range(thickness):
            rx, ry, rw, rh = bx + t, by + t, bw - 2 * t, bh - 2 * t
            if rw <= 0 or rh <= 0:
                break
            for px in range(rx, rx + rw):
                self.set(px, ry, light)
                self.set(px, ry + rh - 1, dark)
            for py in range(ry + 1, ry + rh - 1):
                self.set(rx, py, light)
                self.set(rx + rw - 1, py, dark)
            if corner is not None and rw >= 2 and rh >= 2:
                self.set(rx, ry, corner)
                self.set(rx + rw - 1, ry, corner)
                self.set(rx, ry + rh - 1, corner)
                self.set(rx + rw - 1, ry + rh - 1, corner)

    def line(self, x0: int, y0: int, x1: int, y1: int, color: str) -> None:
        for px, py in bresenham_points(x0, y0, x1, y1):
            self.set(px, py, color)

    def dither_rect(self, x: int, y: int, width: int, height: int, color_a: str, color_b: str, pattern: str = "checker") -> None:
        for py in range(y, y + height):
            for px in range(x, x + width):
                if pattern == "checker":
                    pick = (px + py) % 2 == 0
                elif pattern == "hstripe":
                    pick = py % 2 == 0
                elif pattern == "vstripe":
                    pick = px % 2 == 0
                elif pattern == "bayer2":
                    pick = ((px & 1) == 0 and (py & 1) == 0) or ((px & 1) == 1 and (py & 1) == 1)
                else:
                    raise ValueError(f"Unsupported dither pattern: {pattern}")
                self.set(px, py, color_a if pick else color_b)

    def outline(self, color: str, *, target_colors: set[str] | None = None, connectivity: int = 4) -> None:
        """Add a 1px outer outline onto transparent pixels bordering opaque (or target) pixels."""
        if connectivity == 4:
            offsets = ((-1, 0), (1, 0), (0, -1), (0, 1))
        elif connectivity == 8:
            offsets = ((-1, -1), (0, -1), (1, -1), (-1, 0), (1, 0), (-1, 1), (0, 1), (1, 1))
        else:
            raise ValueError("connectivity must be 4 or 8.")
        snapshot = [row[:] for row in self.grid]
        for y in range(self.height):
            for x in range(self.width):
                if snapshot[y][x] != self.transparent:
                    continue
                for dx, dy in offsets:
                    nx, ny = x + dx, y + dy
                    if not self._in_bounds(nx, ny):
                        continue
                    neighbor = snapshot[ny][nx]
                    if neighbor == self.transparent:
                        continue
                    if target_colors is None or neighbor in target_colors:
                        self.grid[y][x] = color
                        break

    def mirror_x(self) -> None:
        """Mirror the left half onto the right half for exact horizontal symmetry."""
        for y in range(self.height):
            for x in range(self.width // 2):
                self.grid[y][self.width - 1 - x] = self.grid[y][x]

    def mirror_y(self) -> None:
        """Mirror the top half onto the bottom half for exact vertical symmetry."""
        for y in range(self.height // 2):
            self.grid[self.height - 1 - y] = self.grid[y][:]

    def blit_grid(self, x: int, y: int, rows: list[str], legend: dict[str, str], *, skip_chars: str = " ") -> None:
        """Stamp a character-coded pixel pattern onto the canvas."""
        for dy, row in enumerate(rows):
            for dx, ch in enumerate(row):
                if ch in skip_chars:
                    continue
                if ch not in legend:
                    raise KeyError(f"Symbol '{ch}' not found in legend.")
                self.set(x + dx, y + dy, legend[ch])

    def encode_rle(self) -> list[list[list]]:
        return encode_rows(self.grid)

    def opaque_bounds(self, palette: dict[str, list[int]]) -> dict | None:
        min_x = self.width
        min_y = self.height
        max_x = -1
        max_y = -1
        for y, row in enumerate(self.grid):
            for x, color in enumerate(row):
                if color not in palette:
                    raise KeyError(f"Unknown palette ID on canvas: {color}")
                if palette[color][3] == 255:
                    if x < min_x:
                        min_x = x
                    if y < min_y:
                        min_y = y
                    if x > max_x:
                        max_x = x
                    if y > max_y:
                        max_y = y
        if max_x < 0:
            return None
        return {"x": min_x, "y": min_y, "width": max_x - min_x + 1, "height": max_y - min_y + 1}

    def first_opaque_probe(self, palette: dict[str, list[int]]) -> tuple[int, int, str]:
        for y, row in enumerate(self.grid):
            for x, color in enumerate(row):
                if palette[color][3] == 255:
                    return x, y, color
        return 0, 0, self.grid[0][0]

    def to_plan(
        self,
        layer_id: str,
        palette: dict[str, list[int]],
        rationale: str,
        *,
        extra_checks: list[dict] | None = None,
        probe: tuple[int, int] | None = None,
    ) -> dict:
        """Compile this authored canvas into a strict Pixelwright LayerPlan dict."""
        bounds = self.opaque_bounds(palette)
        if probe is not None:
            px, py = probe
            probe_color = self.get(px, py)
        else:
            px, py, probe_color = self.first_opaque_probe(palette)
        checks: list[dict] = [
            {"kind": "bounds", "id": "bounds", "rect": bounds},
            {"kind": "probe", "id": "probe", "point": {"x": px, "y": py}, "palette_id": probe_color},
        ]
        if extra_checks:
            checks.extend(extra_checks)
        return {"id": layer_id, "rows": self.encode_rle(), "rationale": rationale, "checks": checks}

    def write_plan(self, path: str | Path, layer_id: str, palette: dict[str, list[int]], rationale: str, **kwargs) -> Path:
        destination = Path(path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        plan = self.to_plan(layer_id, palette, rationale, **kwargs)
        destination.write_text(json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return destination

    def render_ascii(self, symbols: dict[str, str] | None = None) -> str:
        mapping = {self.transparent: "."}
        if symbols:
            mapping.update(symbols)
        alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789"
        next_idx = 0
        lines: list[str] = []
        for row in self.grid:
            chars = []
            for color in row:
                if color not in mapping:
                    mapping[color] = alphabet[next_idx % len(alphabet)]
                    next_idx += 1
                chars.append(mapping[color])
            lines.append("".join(chars))
        return "\n".join(lines)
