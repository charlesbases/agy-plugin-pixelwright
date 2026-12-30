"""预览 500 KB 上限、无损裁剪/最近邻缩放、底图叠放与并排对比边界测试。"""

import io
import json
import os
import random
import unittest
from pathlib import Path

from PIL import Image

from support import (GOLD, INK, TEAL, config, encode_rows, external_session,
                     personal_profile_snapshot, restore_profile_read_access_times,
                     scratch_case, sha, square_plan)


class PreviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_encoded_limit_crop_and_source_preservation(self):
        if not os.environ.get("ASEPRITE_BIN"):
            self.skipTest("Set ASEPRITE_BIN for the real preview boundary.")
        before = personal_profile_snapshot()
        rng = random.Random(2819)
        palette = {f"p{i}": [i % 256, i // 256, rng.randrange(256), 255] for i in range(1024)}
        matrix = [[f"p{rng.randrange(1024)}" for _ in range(512)] for _ in range(512)]
        cfg = {"width": 512, "height": 512, "layers": ["noise"], "palette": palette,
               "requirements": [{"id": "native", "text": "A deterministic preplanned native test field."}]}
        plan = {"id": "noise", "rows": encode_rows(matrix), "rationale": "Preplanned high-entropy field tests the actual encoded PNG budget.",
                "checks": [{"kind": "bounds", "id": "bounds", "rect": {"x": 0, "y": 0, "width": 512, "height": 512}},
                           {"kind": "probe", "id": "origin", "point": {"x": 0, "y": 0}, "palette_id": matrix[0][0]}]}
        try:
            with scratch_case("preview-budget") as folder:
                async with external_session("preview-budget") as client:
                    result = await client.call("create_asset", project_root=folder, resource_dir="resources", asset_name="budget", config=cfg, planner_id="calibration")
                    asset = result["asset_path"]; root = Path(asset)
                    await client.call("submit_plan", asset_path=asset, plan=plan, planner_id="calibration")
                    await client.call("render_layer", asset_path=asset, implementer_id="implementer")
                    frozen = json.loads((root / "state.json").read_text())["payload"]["pending"]["plan_hash"]
                    files = {name: sha(root / ".work" / name) for name in ("candidate.aseprite", "layer.png", "composite.png")}
                    error = await client.call("preview", expected=False, asset_path=asset, target="composite", include_image=True)
                    self.assertEqual(error["error"]["code"], "preview_too_large")
                    self.assertGreater(error["error"]["details"]["bytes"], 500_000)
                    crop = await client.call("preview", asset_path=asset, target="composite", crop={"x": 11, "y": 13, "width": 32, "height": 24}, scale=2, include_image=True)
                    self.assertEqual(crop["native_size"], [512, 512])
                    self.assertEqual(crop["preview_size"], [64, 48])
                    self.assertEqual(crop["preview_bytes"], len(crop["_image"]))
                    self.assertLessEqual(len(crop["_image"]), 500_000)
                    with Image.open(io.BytesIO(crop["_image"])) as actual:
                        for y in range(48):
                            for x in range(64):
                                self.assertEqual(actual.getpixel((x, y)), tuple(palette[matrix[13 + y // 2][11 + x // 2]]))
                    self.assertEqual({name: sha(root / ".work" / name) for name in files}, files)
                    self.assertEqual(json.loads((root / "state.json").read_text())["payload"]["pending"]["plan_hash"], frozen)
                    for arguments in ({"scale": 0.0}, {"crop": {"x": 511, "y": 0, "width": 2, "height": 1}}):
                        await client.call("preview", expected=False, asset_path=asset, target="composite", **arguments)
        finally:
            self.assertEqual(restore_profile_read_access_times(before), [])

    async def test_backdrop_composite_and_side_by_side_comparison(self):
        if not os.environ.get("ASEPRITE_BIN"):
            self.skipTest("Set ASEPRITE_BIN for the real preview boundary.")
        before = personal_profile_snapshot()
        try:
            with scratch_case("preview-backdrop") as folder:
                outer = Path(folder)
                project = outer / "project"
                project.mkdir()
                outside_png = outer / "outside.png"
                Image.new("RGBA", (4, 4), GOLD).save(outside_png)
                bg_path = project / "art" / "backdrop.png"
                ref_path = project / "art" / "reference.png"
                bg_path.parent.mkdir(parents=True)
                Image.new("RGBA", (8, 8), TEAL).save(bg_path)
                Image.new("RGBA", (4, 6), GOLD).save(ref_path)

                async with external_session("preview-backdrop") as client:
                    created = await client.call("create_asset", project_root=str(project), resource_dir="art",
                                                asset_name="tile", config=config(), planner_id="planner")
                    asset = created["asset_path"]
                    await client.call("submit_plan", asset_path=asset, plan=square_plan(), planner_id="planner")
                    await client.call("render_layer", asset_path=asset, implementer_id="implementer")

                    # 叠放到底图 (2, 2)：候选的 (1,1..2,2) ink 落在底图 (3,3..4,4)，外围保留底图 TEAL。
                    over = await client.call("preview", asset_path=asset, target="composite",
                                             backdrop_path=str(bg_path), backdrop_offset={"x": 2, "y": 2}, include_image=True)
                    self.assertTrue(over["backdrop_used"])
                    self.assertEqual(over["native_size"], [4, 4])
                    self.assertEqual(over["preview_size"], [8, 8])
                    with Image.open(io.BytesIO(over["_image"])) as shown:
                        self.assertEqual(shown.getpixel((0, 0)), TEAL)
                        self.assertEqual(shown.getpixel((3, 3)), INK)
                        self.assertEqual(shown.getpixel((4, 4)), INK)
                        self.assertEqual(shown.getpixel((2, 2)), TEAL)

                    # 并排对比（4x4 + 4x6，间隔 4px → 宽 4+4+4+4+4=20，高 6+8=14）。
                    sheet = await client.call("preview", asset_path=asset, target="composite",
                                              compare_paths=[str(ref_path)], include_image=True)
                    self.assertEqual(sheet["compare_count"], 1)
                    self.assertEqual(sheet["preview_size"], [20, 14])
                    with Image.open(io.BytesIO(sheet["_image"])) as shown:
                        self.assertEqual(shown.getpixel((5, 5)), INK)
                        self.assertEqual(shown.getpixel((12, 4)), GOLD)

                    # 项目外路径与非法参数被拒绝。
                    esc = await client.call("preview", expected=False, asset_path=asset, target="composite",
                                            backdrop_path=str(outside_png))
                    self.assertEqual(esc["error"]["code"], "path_error")
                    esc2 = await client.call("preview", expected=False, asset_path=asset, target="composite",
                                             compare_paths=[str(outside_png)])
                    self.assertEqual(esc2["error"]["code"], "path_error")
                    bad_offset = await client.call("preview", expected=False, asset_path=asset, target="composite",
                                                   backdrop_offset={"x": 1, "y": 1})
                    self.assertEqual(bad_offset["error"]["code"], "plan_invalid")
                    too_many = await client.call("preview", expected=False, asset_path=asset, target="composite",
                                                 compare_paths=[str(ref_path)] * 5)
                    self.assertEqual(too_many["error"]["code"], "plan_invalid")
        finally:
            self.assertEqual(restore_profile_read_access_times(before), [])
