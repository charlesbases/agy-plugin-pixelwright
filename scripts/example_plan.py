"""Print a small authored RLE plan; no rendered input is read."""

import argparse
import json
from pathlib import Path
import sys

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
from plan_helper import PixelCanvas

PALETTE = {"clear": [0, 0, 0, 0], "ink": [32, 40, 56, 255]}


def main() -> None:
    parser = argparse.ArgumentParser(description="Print a 4x4 centered-square plan for the specification's palette.")
    parser.add_argument("--layer-id", default="base")
    arguments = parser.parse_args()
    canvas = PixelCanvas(4, 4, transparent="clear")
    canvas.fill_rect(1, 1, 2, 2, "ink")
    plan = canvas.to_plan(
        layer_id=arguments.layer_id,
        palette=PALETTE,
        rationale="A centered two-by-two solid square with a one-pixel transparent margin.",
        probe=(1, 1),
        extra_checks=[{"kind": "line", "id": "top", "start": {"x": 1, "y": 1}, "end": {"x": 2, "y": 1}, "palette_id": "ink"}],
    )
    print(json.dumps(plan, indent=2))


if __name__ == "__main__":
    main()
