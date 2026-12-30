"""外部 SDK、真实隔离 Aseprite、七层全流程、style_file、局部修订、原地调色板修订与图集寿命回归。"""

import copy
import io
import json
import os
import shutil
import unittest
from pathlib import Path

from PIL import Image

from support import (SCRATCH, encode_rows, external_session, merge, personal_profile_snapshot,
                     restore_profile_read_access_times, review_args, rgba, scratch_case, sha, write_json)
from artwork import HEIGHT, LAYERS, PALETTE, WIDTH, asset_config, planned_layer
from ase_reader import read_native_ase


class McpWorkflowTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        if not os.environ.get("ASEPRITE_BIN"):
            raise unittest.SkipTest("Set ASEPRITE_BIN to the licensed executable for real integration checks.")
        cls.profile_before = personal_profile_snapshot()

    async def asyncTearDown(self):
        changes = restore_profile_read_access_times(self.profile_before)
        self.assertEqual(changes, [], "Personal profile changed; preserve evidence and attribute before any restoration.")

    async def review(self, client, asset, target, verdict="accept", **overrides):
        arguments = review_args(target, verdict); arguments.update(overrides)
        return await client.call("review", expected=verdict == "accept", asset_path=asset, **arguments)

    async def test_discovery_11_tools_resource_and_actual_errors(self):
        async with external_session("discovery") as client:
            result = await client.session.list_tools()
            tools = result.model_dump(mode="json", by_alias=True)["tools"]
            expected = {
                "doctor", "create_asset", "submit_plan", "revise_palette", "render_layer",
                "verify", "review", "compose", "export_atlas", "status", "preview",
            }
            self.assertEqual({tool["name"] for tool in tools}, expected)
            for tool in tools:
                self.assertEqual(tool["inputSchema"]["type"], "object")
            resource = await client.session.read_resource("pixelwright://contract")
            self.assertIn("Native Contract v1", resource.model_dump(mode="json", by_alias=True)["contents"][0]["text"])
            doctor = await client.call("doctor")
            self.assertIsNone(doctor["aseprite_version"])
            self.assertFalse(doctor["profile_verified"])
            self.assertIn("executable_source", doctor)
            error = await client.call("doctor", expected=False, invented=True)
            self.assertEqual(error["error"]["code"], "plan_invalid")
            error = await client.call("status", expected=False, asset_path="relative/path")
            self.assertEqual(error["error"]["code"], "path_error")
            error = await client.call("create_asset", expected=False, project_root=str(SCRATCH), resource_dir="resources", asset_name="bad", config={"width": 4}, planner_id="calibration")
            self.assertIn("sdk_error", error)

    async def _accept_pending(self, client, asset):
        rendered = await client.call("render_layer", asset_path=asset, implementer_id="synthetic-calibration-implementer")
        self.assertEqual(rendered["phase"], "rendered")
        report = await client.call("verify", asset_path=asset, target="layer", verifier_id="synthetic-calibration-verifier")
        self.assertFalse(report["receipt"]["report"]["visual_approval"])
        await self.review(client, asset, "layer")
        await client.call("compose", asset_path=asset)
        checked = await client.call("verify", asset_path=asset, target="composite", verifier_id="synthetic-calibration-verifier")
        await self.review(client, asset, "composite")
        return checked["receipt"]["report"]

    async def _publish(self, client, asset, spec):
        await client.call("export_atlas", asset_path=asset, spec=spec, implementer_id="synthetic-calibration-implementer")
        verified = await client.call("verify", asset_path=asset, target="atlas", verifier_id="synthetic-calibration-verifier")
        self.assertFalse(verified["receipt"]["report"]["visual_approval"])
        return await self.review(client, asset, "atlas")

    async def test_seven_layer_style_pack_bounded_revision_palette_revision_and_atlas(self):
        with scratch_case("full-workflow") as folder:
            project = Path(folder) / "sample project"
            project.mkdir()
            style_path = project / "resources" / "style.json"
            style_path.parent.mkdir(parents=True)
            ref_png = project / "resources" / "ref.png"
            Image.new("RGBA", (8, 8), tuple(PALETTE["outline"])).save(ref_png)
            write_json(style_path, {
                "style_version": 1,
                "palette": PALETTE,
                "palette_budget": {"gold": {"max_ratio": 0.25}},
                "metrics": {"axis_ratio": "2:1", "door_width": 8},
                "references": ["resources/ref.png"],
                "forbidden_notes": ["Keep accent color within 25 percent of visible opaque pixels."],
            })
            cfg = asset_config()
            cfg["palette"] = {}  # 从共享 style_file 继承完整调色板与预算。
            matrices, plans = {}, {}
            current_palette = copy.deepcopy(PALETTE)

            async with external_session("full-flow") as client:
                created = await client.call(
                    "create_asset", project_root=str(project), resource_dir="resources",
                    asset_name="vignette", config=cfg, planner_id="synthetic-calibration-planner",
                    style_file=str(style_path),
                )
                asset, root = created["asset_path"], Path(created["asset_path"])
                self.assertIn("style_hash", created)
                doctor = await client.call("doctor", asset_path=asset)
                self.assertTrue(doctor["profile_verified"])
                self.assertEqual(Path(doctor["actual_user_config_path"]).resolve(), root / ".work/doctor/profile")
                self.assertFalse((root / ".work/doctor").exists())

                for index, layer in enumerate(LAYERS):
                    plan, matrix = planned_layer(layer)
                    plans[layer], matrices[layer] = plan, matrix
                    if index == 1:
                        input_path = root / ".work/plan-input.json"; input_path.parent.mkdir(exist_ok=True)
                        write_json(input_path, plan)
                        await client.call("submit_plan", asset_path=asset, plan_file=str(input_path), planner_id="synthetic-calibration-planner")
                        self.assertFalse(input_path.exists())
                    else:
                        await client.call("submit_plan", asset_path=asset, plan=plan, planner_id="synthetic-calibration-planner")
                    await client.call("render_layer", asset_path=asset, implementer_id="synthetic-calibration-implementer")
                    if index == 0:
                        error = await client.call("verify", expected=False, asset_path=asset, target="layer", verifier_id="synthetic-calibration-implementer")
                        self.assertEqual(error["error"]["code"], "identity_conflict")
                    verified = await client.call("verify", asset_path=asset, target="layer", verifier_id="synthetic-calibration-verifier")
                    self.assertIn("palette_distribution", verified["receipt"]["report"])
                    await self.review(client, asset, "layer")
                    await client.call("compose", asset_path=asset)
                    comp_verified = await client.call("verify", asset_path=asset, target="composite", verifier_id="synthetic-calibration-verifier")
                    self.assertTrue(comp_verified["receipt"]["report"]["palette_distribution"]["passed"])
                    await self.review(client, asset, "composite")
                    self.assertFalse((root / ".work").exists())
                    width, height, native_layers = read_native_ase(root / "asset.aseprite")
                    self.assertEqual((width, height), (WIDTH, HEIGHT))
                    self.assertEqual([entry["name"] for entry in native_layers], LAYERS[:index + 1])

                spec, rectangles = self.sample_atlas()
                await self._publish(client, asset, spec)
                self.check_sample_atlas(root, spec, rectangles, matrices, current_palette)

                # 1) 受限 1px 矩形修订：保留旧图集直到提交，提交后失效旧图集并保护全部其他像素。
                before = {name: (root / name).read_bytes() for name in ("asset.aseprite", "atlas.png", "atlas.json")}
                revised = copy.deepcopy(plans["door"])
                new_matrix = copy.deepcopy(matrices["door"]); new_matrix[18][14] = "wood_light"
                revised["rows"] = encode_rows(new_matrix)
                revised["checks"][1]["palette_id"] = "wood_light"
                revision = {"rect": {"x": 14, "y": 18, "width": 1, "height": 1}, "reason": "Replace one stud pixel.",
                            "geometry_reason": "Update explicit probe color to match planned pixel."}
                await client.call("submit_plan", asset_path=asset, plan=revised, revision=revision, planner_id="calibration")
                for name, raw in before.items():
                    self.assertEqual((root / name).read_bytes(), raw, name)
                report = await self._accept_pending(client, asset)
                self.assertEqual(report["protected_content"]["composite_outside_rect"]["checked_pixels"], WIDTH * HEIGHT - 1)
                self.assertFalse((root / "atlas.png").exists())
                matrices["door"] = new_matrix
                await self._publish(client, asset, spec)
                self.check_sample_atlas(root, spec, rectangles, matrices, current_palette)

                # 2) 原地审计调色板修订：一次重绘全部 7 层，保持 RLE 与几何，原子更新主文件与标记并失效旧图集。
                new_gold = [190, 125, 62, 255]
                old_config_hash = json.loads((root / ".pixelwright.json").read_text())["payload"]["config_hash"]
                rev_pal = await client.call("revise_palette", asset_path=asset, planner_id="synthetic-calibration-planner",
                                            palette_updates={"gold": new_gold}, reason="Tone down accent highlight.")
                self.assertEqual(rev_pal["phase"], "palette_planned")
                self.assertTrue((root / "atlas.png").exists())
                rendered_pal = await client.call("render_layer", asset_path=asset, implementer_id="synthetic-calibration-implementer")
                self.assertEqual(rendered_pal["phase"], "composed")
                verified_pal = await client.call("verify", asset_path=asset, target="composite", verifier_id="synthetic-calibration-verifier")
                self.assertTrue(verified_pal["receipt"]["report"]["passed"])
                committed_pal = await self.review(client, asset, "composite")
                self.assertEqual(committed_pal["phase"], "ready_for_atlas")
                self.assertFalse((root / "atlas.png").exists())
                current_palette["gold"] = new_gold
                marker_payload = json.loads((root / ".pixelwright.json").read_text())["payload"]
                self.assertNotEqual(marker_payload["config_hash"], old_config_hash)
                self.assertEqual(marker_payload["config"]["palette"]["gold"], new_gold)
                self.assertEqual(len(marker_payload["provenance"]["palette_revisions"]), 1)
                with Image.open(root / "composite.png") as comp_img:
                    self.assertEqual(comp_img.convert("RGBA").tobytes(), merge(list(matrices.values()), current_palette))

                await self._publish(client, asset, spec)
                self.check_sample_atlas(root, spec, rectangles, matrices, current_palette)
                self.assertEqual(sorted(p.name for p in root.iterdir()), [".pixelwright.json", "asset.aseprite", "atlas.json", "atlas.png", "composite.png", "state.json"])

    def sample_atlas(self):
        definitions = [("full", LAYERS, (0, 0, 48, 40), (24, 36), "idle", "front"),
                       ("wall", ["left_wall"], (4, 1, 20, 26), (0, 26), "bare", "left"),
                       ("door", ["door"], (9, 7, 8, 16), (4, 16), "closed", "left"),
                       ("window", ["window"], (31, 9, 8, 11), (4, 11), "lit", "right"),
                       ("floor_crop", ["floor"], (20, 26, 4, 3), (2, 3), "idle", "front")]
        entries = [{"name": name, "layer_ids": layers, "crop": dict(zip(("x", "y", "width", "height"), crop)),
                    "anchor": {"x": anchor[0], "y": anchor[1]}, "state": state, "direction": direction}
                   for name, layers, crop, anchor, state, direction in definitions]
        rectangles = [(1, 1, 48, 40), (50, 1, 20, 26), (71, 1, 8, 16), (1, 42, 8, 11), (10, 42, 4, 3)]
        return {"max_width": 82, "padding": 1, "entries": entries}, rectangles

    def check_sample_atlas(self, root, spec, rectangles, matrices, palette):
        metadata = json.loads((root / "atlas.json").read_text())
        self.assertEqual(len(metadata["entries"]), len(spec["entries"]))
        self.assertEqual((metadata["width"], metadata["height"]), (82, 54))
        expected = Image.new("RGBA", (82, 54), (0, 0, 0, 0))
        with Image.open(root / "atlas.png") as actual:
            actual = actual.convert("RGBA")
            for entry, record, rect in zip(spec["entries"], metadata["entries"], rectangles):
                self.assertEqual(record["rect"], dict(zip(("x", "y", "width", "height"), rect)))
                for key in ("crop", "anchor", "layer_ids", "state", "direction"):
                    self.assertEqual(record[key], entry[key])
                source = Image.frombytes("RGBA", (WIDTH, HEIGHT), merge([matrices[name] for name in entry["layer_ids"]], palette))
                crop = entry["crop"]
                region = source.crop((crop["x"], crop["y"], crop["x"] + crop["width"], crop["y"] + crop["height"]))
                x, y, w, h = rect
                self.assertEqual(actual.crop((x, y, x + w, y + h)).tobytes(), region.tobytes())
                expected.paste(region, (x, y))
            self.assertEqual(actual.tobytes(), expected.tobytes())
        self.assertEqual(metadata["source_master_hash"], sha(root / "asset.aseprite"))
        self.assertEqual(metadata["scale"], 1)
        self.assertIs(metadata["rotation"], False)
