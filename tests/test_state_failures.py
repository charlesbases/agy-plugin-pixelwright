"""陈旧证据、并发锁、脚本失败、原生空 cel 与调色板修订回滚测试。"""

import hashlib
import json
import os
import shutil
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from ase_reader import read_native_ase
from support import (PLUGIN, config, external_session, personal_profile_snapshot,
                     restore_profile_read_access_times, review_args, scratch_case,
                     sha, square_plan, write_json)
from pixelwright import aseprite, workflow
from pixelwright.contracts import PixelwrightError
from pixelwright.storage import Asset


def rewrite_envelope(path, payload):
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()
    path.write_text(json.dumps({"payload": payload, "sha256": hashlib.sha256(canonical).hexdigest()}), encoding="utf-8")


class StateFailureTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        if not os.environ.get("ASEPRITE_BIN"):
            raise unittest.SkipTest("Set ASEPRITE_BIN for the real Aseprite boundary.")
        cls.profile_before = personal_profile_snapshot()

    async def asyncTearDown(self):
        self.assertEqual(restore_profile_read_access_times(self.profile_before), [])

    async def test_stale_plan_candidate_master_metadata_lock_and_interrupted_restart(self):
        with scratch_case("state-failures") as folder:
            project = Path(folder)
            async with external_session("stale-inputs") as client:
                result = await client.call("create_asset", project_root=str(project), resource_dir="resources", asset_name="square", config=config(), planner_id="calibration")
                asset = result["asset_path"]; root = Path(asset)
                await client.call("submit_plan", asset_path=asset, plan=square_plan(), planner_id="calibration")
                owner = Asset.load(asset)
                before = (root / "state.json").read_bytes()
                with owner.lock():
                    error = await client.call("render_layer", expected=False, asset_path=asset, implementer_id="implementer")
                    self.assertEqual(error["error"]["code"], "asset_busy")
                    self.assertEqual((root / "state.json").read_bytes(), before)
                self.assertFalse((root / ".lock").exists())
                state_path = root / "state.json"
                original = state_path.read_bytes()
                stale = json.loads(original)["payload"]
                stale["pending"]["plan"]["rationale"] = "Changed without replacing frozen plan fingerprint"
                rewrite_envelope(state_path, stale)
                try:
                    status = await client.call("status", expected=False, asset_path=asset)
                    self.assertEqual(status["integrity_error"]["code"], "stale_evidence")
                    error = await client.call("render_layer", expected=False, asset_path=asset, implementer_id="implementer")
                    self.assertEqual(error["error"]["code"], "stale_evidence")
                finally:
                    state_path.write_bytes(original)
                await client.call("render_layer", asset_path=asset, implementer_id="implementer")
                candidate = root / ".work/candidate.aseprite"
                candidate.write_bytes(candidate.read_bytes() + b"stale")
                error = await client.call("verify", expected=False, asset_path=asset, target="layer", verifier_id="verifier")
                self.assertEqual(error["error"]["code"], "stale_evidence")
                await client.call("render_layer", asset_path=asset, implementer_id="implementer")
                await client.call("verify", asset_path=asset, target="layer", verifier_id="verifier")
                await client.call("review", asset_path=asset, **review_args("layer"))
                await client.call("compose", asset_path=asset)
                await client.call("verify", asset_path=asset, target="composite", verifier_id="verifier")
                await client.call("review", asset_path=asset, **review_args("composite"))
                master = root / "asset.aseprite"; master_bytes = master.read_bytes()
                master.write_bytes(master_bytes + b"stale")
                try:
                    status = await client.call("status", expected=False, asset_path=asset)
                    self.assertEqual(status["integrity_error"]["code"], "stale_evidence")
                finally:
                    master.write_bytes(master_bytes)
                spec = {"max_width": 6, "padding": 1, "entries": [{"name": "square", "layer_ids": ["base"], "crop": {"x": 0, "y": 0, "width": 4, "height": 4}, "anchor": {"x": 2, "y": 4}, "state": "idle", "direction": "front"}]}
                await client.call("export_atlas", asset_path=asset, spec=spec, implementer_id="implementer")
                metadata = root / ".work/atlas.json"
                stale = json.loads(metadata.read_text()); stale["entries"][0]["anchor"]["x"] = 1; write_json(metadata, stale)
                error = await client.call("verify", expected=False, asset_path=asset, target="atlas", verifier_id="verifier")
                self.assertEqual(error["error"]["code"], "stale_evidence")
                await client.call("export_atlas", asset_path=asset, spec=spec, implementer_id="implementer")
                await client.call("verify", asset_path=asset, target="atlas", verifier_id="verifier")
                await client.call("review", asset_path=asset, **review_args("atlas"))

                # 调色板修订在渲染失败或视觉驳回时绝不破坏已提交主文件与已发布图集。
                before_pal = {name: (root / name).read_bytes() for name in (".pixelwright.json", "asset.aseprite", "composite.png", "atlas.png", "atlas.json")}
                await client.call("revise_palette", asset_path=asset, planner_id="planner",
                                  palette_updates={"ink": [64, 156, 168, 255]}, reason="Test visual reject preserves master.")
                await client.call("render_layer", asset_path=asset, implementer_id="implementer")
                await client.call("verify", asset_path=asset, target="composite", verifier_id="verifier")
                rejected = await client.call("review", expected=False, asset_path=asset, **review_args("composite", "reject"))
                self.assertEqual(rejected["phase"], "composite_verified")
                for name, raw in before_pal.items():
                    self.assertEqual((root / name).read_bytes(), raw, name)

                original = state_path.read_bytes(); payload = json.loads(original)["payload"]
                payload["phase"] = "committing"; rewrite_envelope(state_path, payload)
            try:
                async with external_session("interrupted-restart") as client:
                    status = await client.call("status", expected=False, asset_path=asset)
                    self.assertEqual(status["phase"], "committing")
                    self.assertEqual(status["integrity_error"]["code"], "interrupted_state")
                    error = await client.call("export_atlas", expected=False, asset_path=asset, spec=spec, implementer_id="implementer")
                    self.assertEqual(error["error"]["code"], "interrupted_state")
            finally:
                state_path.write_bytes(original)

    async def test_real_script_failure_is_actionable_and_cleans_owned_outputs(self):
        with scratch_case("script-failure") as folder:
            project = Path(folder)
            scripts = project / "plugin-copy" / "lua"
            scripts.mkdir(parents=True)
            shutil.copy2(PLUGIN / "lua/runtime.lua", scripts / "runtime.lua")
            (scripts / "render.lua").write_text('local r=dofile(app.params.library)\nerror("Injected fixed script failure")\n', encoding="utf-8")
            created = workflow.create_asset(str(project), "resources", "fault", config(), "calibration")
            asset = created["asset_path"]; root = Path(asset)
            workflow.submit_plan(asset, "calibration", square_plan())
            with patch.object(aseprite, "PLUGIN_ROOT", scripts.parent):
                with self.assertRaises(PixelwrightError) as caught:
                    workflow.render_layer(asset, "implementer")
            self.assertEqual(caught.exception.code, "tool_error")
            self.assertIn("Injected fixed script failure", str(caught.exception.details))
            self.assertEqual(workflow.status(asset)["phase"], "planned")
            self.assertFalse((root / "asset.aseprite").exists())
            self.assertFalse((root / ".work").exists())
            self.assertFalse((root / ".lock").exists())

    async def test_native_absent_cel_remains_transparent_and_verifies(self):
        with scratch_case("absent-cel") as folder:
            project = Path(folder)
            production_hashes = {name: sha(PLUGIN / "lua" / name) for name in ("runtime.lua", "render.lua", "inspect.lua")}
            scripts = project / "plugin-copy" / "lua"
            scripts.mkdir(parents=True)
            shutil.copy2(PLUGIN / "lua/runtime.lua", scripts / "runtime.lua")
            original = (PLUGIN / "lua/render.lua").read_text(encoding="utf-8")
            save = 'sprite:saveAs(request.job .. "/candidate.aseprite")'
            self.assertGreaterEqual(original.count(save), 1)
            # 在单层分支替换保存行前删除透明 cel。
            parts = original.rsplit(save, 1)
            copied = parts[0] + "sprite:deleteCel(layer, 1)\n" + save + parts[1]
            (scripts / "render.lua").write_text(copied, encoding="utf-8")
            plan = square_plan()
            plan["rows"] = [[[4, "clear"]] for _ in range(4)]
            plan["checks"][0]["rect"] = None
            plan["checks"][1]["palette_id"] = "clear"
            created = workflow.create_asset(str(project), "resources", "empty", config(), "calibration")
            asset_path = created["asset_path"]; root = Path(asset_path)
            workflow.submit_plan(asset_path, "calibration", plan)
            with patch.object(aseprite, "PLUGIN_ROOT", scripts.parent):
                workflow.render_layer(asset_path, "implementer")
            candidate = root / ".work/candidate.aseprite"
            candidate_hash = sha(candidate)
            width, height, layers = read_native_ase(candidate)
            self.assertEqual((width, height), (4, 4))
            self.assertEqual([layer["name"] for layer in layers], ["base"])
            self.assertFalse(layers[0]["cel_present"])
            self.assertEqual(bytes(layers[0]["pixels"]), bytes(64))
            result = workflow.verify(asset_path, "layer", "verifier")
            report = result["receipt"]["report"]
            self.assertTrue(result["ok"])
            self.assertEqual(result["phase"], "layer_verified")
            self.assertEqual(report["classification"], "pass")
            self.assertEqual(report["layer_pixels"]["base"]["mismatch_count"], 0)
            self.assertFalse(report["visual_approval"])
            self.assertEqual(sha(candidate), candidate_hash)
            self.assertEqual({name: sha(PLUGIN / "lua" / name) for name in production_hashes}, production_hashes)
