"""Lifecycle owner: frozen plan, palette revision, independent receipts and commit gates."""

import base64
import io
import math
import os
import time
from contextlib import contextmanager
from pathlib import Path

from PIL import Image

from . import aseprite, verification
from .contracts import (AssetConfig, AtlasSpec, LayerPlan, PixelwrightError, Point, Rect, RequirementCheck,
                        Revision, StylePack, apply_style_to_config, parse, rect_in_canvas, unique,
                        validate_atlas, validate_palette_updates, validate_plan)
from .storage import Asset, atomic_json, contained, digest, file_hash, native_absolute, read_json

_DIVIDER_COLOR = (72, 78, 92, 255)


def identity(value: str) -> None:
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise PixelwrightError("plan_invalid", "Role identity must be a nonempty audit label of at most 256 characters.")


def _phase(asset: Asset, allowed: set[str]) -> None:
    if asset.state["phase"] not in allowed:
        raise PixelwrightError("phase_error", f"This action requires phase {sorted(allowed)}; current phase is {asset.state['phase']}.")


@contextmanager
def operation(asset_path: str, name: str):
    asset = Asset.load(asset_path)
    with asset.lock():
        try:
            asset.assert_fresh(
                pending_files=name not in {"submit_plan", "revise_palette", "render_layer"},
                atlas_files=name != "export_atlas",
            )
            yield asset
        except PixelwrightError as exc:
            asset.state["last_error"] = exc.result()["error"]
            asset.record(name, error=exc.code, message=str(exc))
            asset.save()
            raise
        except (OSError, KeyError, ValueError) as exc:
            failure = PixelwrightError("tool_error", f"{name} could not complete: {exc}")
            asset.state["last_error"] = failure.result()["error"]
            asset.record(name, error=failure.code, message=str(failure))
            asset.save()
            raise failure from exc


def _response(asset: Asset, **extra) -> dict:
    return {"ok": True, "asset_path": str(asset.root), "phase": asset.state["phase"],
            "next_action": next_action(asset.state), **extra}


def next_action(state: dict) -> str:
    return {
        "awaiting_plan": "submit_plan for the next required layer",
        "planned": "render_layer for the frozen pending plan",
        "palette_planned": "render_layer to apply the frozen palette revision across accepted layers",
        "rendered": "independent verify(target='layer')",
        "layer_verified": "independent visual review(target='layer')",
        "layer_reviewed": "compose the reviewed candidate",
        "composed": "independent verify(target='composite')",
        "composite_verified": "independent visual review(target='composite'); acceptance commits the master",
        "ready_for_atlas": "export_atlas with explicit crops, layer subsets and anchors",
        "atlas_exported": "independent verify(target='atlas')",
        "atlas_verified": "independent visual review(target='atlas'); acceptance publishes exports",
        "complete": "deliver asset.aseprite, composite.png, atlas.png, atlas.json and current state/ownership metadata",
        "committing": "inspect the interrupted commit and restore a consistent recorded version; do not advance",
        "publishing": "inspect the interrupted atlas publication and restore a consistent recorded version; do not advance",
    }.get(state["phase"], "inspect unrecognized state; no automatic advancement")


def doctor(asset_path: str | None = None, aseprite_path: str | None = None) -> dict:
    if asset_path is not None and aseprite_path is not None:
        raise PixelwrightError("plan_invalid", "Supply asset_path or aseprite_path, not both; owned assets use their recorded executable binding.")
    if asset_path is not None:
        with operation(asset_path, "doctor") as asset:
            bound = asset.marker.get("aseprite_path")
            result = aseprite.dependency_status(bound, bound_asset=bound is not None)
            try:
                actual = aseprite.execute(asset, "doctor", {}, "doctor")
                result.update({"profile_verified": True, "actual_user_config_path": actual["user_config_path"],
                               "aseprite_version": actual["aseprite_version"], "aseprite_api_version": actual["api_version"],
                               "profile_check": "Actual app.fs.userConfigPath matched the owned job profile.", "process": actual["process"]})
            finally:
                aseprite.remove_job(asset, "doctor")
    else:
        result = aseprite.dependency_status(aseprite_path)
    return {"ok": True, **result, "identity_boundary": "Role strings are audit labels, not authenticated host identities."}


def create_asset(project_root: str, resource_dir: str, asset_name: str, config: AssetConfig, planner_id: str,
                 aseprite_path: str | None = None, style_file: str | None = None) -> dict:
    identity(planner_id)
    config = parse(AssetConfig, config)
    project = native_absolute(project_root, "project_root")
    if not project.is_dir():
        raise PixelwrightError("path_error", "project_root must already be an existing project directory.")
    style_snapshot = None
    if style_file is not None:
        style_path = contained(native_absolute(style_file, "style_file"), project, strict_child=True)
        if not style_path.is_file():
            raise PixelwrightError("path_error", f"style_file does not exist: {style_path}")
        raw_style = read_json(style_path)
        style_pack = parse(StylePack, raw_style)
        for ref in style_pack.references:
            ref_path = Path(ref)
            contained(ref_path if ref_path.is_absolute() else project / ref_path, project, strict_child=True)
        config = apply_style_to_config(config, style_pack)
        dumped_style = style_pack.model_dump(mode="json")
        style_snapshot = {"source_file": str(style_path), "style_hash": digest(dumped_style), **dumped_style}
    # 显式绑定先验证，任何项目资源写入都在成功解析之后。
    binding = str(aseprite.executable(aseprite_path)) if aseprite_path is not None else None
    asset = Asset.create(project_root, resource_dir, asset_name, config, planner_id, binding, style_snapshot)
    extra = {"config_hash": asset.marker["config_hash"], "native_size": [config.width, config.height]}
    if style_snapshot is not None:
        extra["style_hash"] = style_snapshot["style_hash"]
    return _response(asset, **extra)


def _invalidate_atlas(asset: Asset) -> None:
    for filename in ("atlas.png", "atlas.json"):
        asset.path(filename).unlink(missing_ok=True)
    asset.state["atlas"] = None
    asset.state["published"] = None


def submit_plan(asset_path: str, planner_id: str, plan: LayerPlan | None = None, plan_file: str | None = None,
                revision: Revision | None = None, geometry_reason: str | None = None) -> dict:
    identity(planner_id)
    if (plan is None) == (plan_file is None):
        raise PixelwrightError("plan_incomplete", "Supply exactly one of inline plan or an absolute plan_file.")
    with operation(asset_path, "submit_plan") as asset:
        if asset.state.get("pending_palette"):
            raise PixelwrightError("phase_error", "Finish or replace the pending palette revision before submitting a layer plan.")
        if plan_file is not None:
            source = contained(native_absolute(plan_file, "plan_file"), native_absolute(asset.marker["resource_root"], "resource_root"), strict_child=True)
            plan = parse(LayerPlan, read_json(source))
        else:
            plan = parse(LayerPlan, plan)
        validate_plan(plan, asset.config)
        revision = parse(Revision, revision) if revision is not None else None
        current = asset.state["pending"]
        if current and current["plan"]["id"] != plan.id:
            raise PixelwrightError("phase_error", "Finish or repair the current layer before planning a different layer.")
        accepted = asset.state["plans"]
        if plan.id in accepted:
            if revision is None:
                raise PixelwrightError("plan_incomplete", "Revising an accepted layer requires an explicit rectangle and reason.")
            rect_in_canvas(revision.rect, asset.config)
            previous = parse(LayerPlan, accepted[plan.id])
            outside = verification.compare(verification.decode(plan, asset.config), verification.decode(previous, asset.config),
                                           asset.config.width, revision.rect)
            if not outside["passed"]:
                raise PixelwrightError("plan_invalid", "Revision changes planned pixels outside the declared rectangle.", outside)
            old_checks = {check.id: check.kind for check in previous.checks}
            new_checks = {check.id: check.kind for check in plan.checks}
            if any(new_checks.get(key) != kind for key, kind in old_checks.items()):
                raise PixelwrightError("plan_invalid", "Revision must retain existing geometry check identities and kinds.")
            if previous.checks != plan.checks and not revision.geometry_reason:
                raise PixelwrightError("plan_incomplete", "Changed revision geometry requires an explicit planner geometry_reason.")
        else:
            remaining = [layer for layer in asset.config.layers if layer not in accepted]
            if not remaining or plan.id != remaining[0]:
                raise PixelwrightError("phase_error", "Only the next required layer may be submitted.")
            if revision is not None:
                raise PixelwrightError("plan_invalid", "An unaccepted layer is a pending plan, not an accepted-layer revision.")
        if current and current["plan"]["checks"] != plan.model_dump(mode="json")["checks"] and not geometry_reason:
            raise PixelwrightError("plan_incomplete", "Changing pending geometry checks requires planner geometry_reason; do not weaken checks to fit output.")
        asset.clean_work()
        # 新计划只取代候选；当前主文件仍对应已发布图集，直到提交替代版本。
        asset.state["atlas"] = None
        frozen = plan.model_dump(mode="json")
        asset.state["pending"] = {"plan": frozen, "plan_hash": digest(frozen), "planner_id": planner_id,
                                  "implementer_id": None, "base_master_hash": asset.state["master_hash"],
                                  "revision": revision.model_dump(mode="json") if revision else None,
                                  "geometry_reason": geometry_reason, "files": {}, "receipts": {}, "reviews": {}}
        asset.state["phase"] = "planned"
        asset.state["last_error"] = None
        asset.record("submit_plan", layer_id=plan.id, plan_hash=digest(frozen), planner_id=planner_id,
                     revision=revision.model_dump(mode="json") if revision else None)
        asset.save()
        return _response(asset, plan_hash=digest(frozen))


def revise_palette(asset_path: str, planner_id: str, palette_updates: dict[str, list[int]], reason: str) -> dict:
    identity(planner_id)
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 8192:
        raise PixelwrightError("plan_incomplete", "Palette revision requires a nonempty reason.")
    with operation(asset_path, "revise_palette") as asset:
        if asset.state["pending"]:
            raise PixelwrightError("phase_error", "Finish the pending layer plan before revising the palette.")
        _phase(asset, {"awaiting_plan", "ready_for_atlas", "complete", "palette_planned", "composed", "composite_verified"})
        if not asset.state["plans"]:
            raise PixelwrightError("phase_error", "At least one accepted layer is required before revising the palette.")
        merged = validate_palette_updates(asset.config.palette, palette_updates)
        asset.clean_work()
        asset.state["atlas"] = None
        palette_hash = digest(merged)
        asset.state["pending_palette"] = {
            "previous_palette": {k: list(v) for k, v in asset.config.palette.items()},
            "new_palette": merged,
            "palette_updates": {k: list(v) for k, v in palette_updates.items()},
            "palette_hash": palette_hash,
            "reason": reason,
            "planner_id": planner_id,
            "implementer_id": None,
            "base_master_hash": asset.state["master_hash"],
            "files": {},
            "receipts": {},
            "reviews": {},
        }
        asset.state["phase"] = "palette_planned"
        asset.state["last_error"] = None
        asset.record("revise_palette", palette_hash=palette_hash, planner_id=planner_id,
                     updated_keys=sorted(palette_updates), reason=reason)
        asset.save()
        return _response(asset, palette_hash=palette_hash, updated_keys=sorted(palette_updates))


def render_layer(asset_path: str, implementer_id: str) -> dict:
    identity(implementer_id)
    with operation(asset_path, "render_layer") as asset:
        pending_palette = asset.state.get("pending_palette")
        if pending_palette:
            _phase(asset, {"palette_planned", "composed", "composite_verified"})
            plans = [asset.state["plans"][layer] for layer in asset.config.layers if layer in asset.state["plans"]]
            asset.clean_work()
            pending_palette.update({"implementer_id": implementer_id, "files": {}, "receipts": {}, "reviews": {}})
            asset.state["phase"] = "palette_planned"
            asset.save()
            updated_config = dict(asset.marker["config"], palette=pending_palette["new_palette"])
            payload = {"config": updated_config, "plans": plans}
            try:
                result = aseprite.execute(asset, "render", payload, "render")
                for filename in ("candidate.aseprite", "composite.png"):
                    source = asset.path(f".work/render/{filename}")
                    destination = asset.path(f".work/{filename}")
                    os.replace(source, destination)
                    pending_palette["files"][f".work/{filename}"] = file_hash(destination)
                asset.assert_file("asset.aseprite", pending_palette["base_master_hash"])
            except Exception:
                asset.clean_work()
                pending_palette["files"] = {}
                raise
            finally:
                aseprite.remove_job(asset, "render")
            asset.state["toolchain"] = {"aseprite_version": result["aseprite_version"], "api_version": result["api_version"],
                                        "executable": result["executable"], "render_script_hash": result["script_hash"], "last_render_process": result["process"]}
            asset.state["phase"] = "composed"
            asset.state["last_error"] = None
            asset.record("render_layer", mode="palette_revision", implementer_id=implementer_id,
                         palette_hash=pending_palette["palette_hash"], candidate_hash=pending_palette["files"][".work/candidate.aseprite"])
            asset.save()
            return _response(asset, candidate=str(asset.path(".work/candidate.aseprite")), hashes=pending_palette["files"])

        _phase(asset, {"planned", "rendered", "layer_verified", "layer_reviewed", "composed", "composite_verified"})
        pending = asset.state["pending"]
        if not pending:
            raise PixelwrightError("phase_error", "No frozen pending plan to render.")
        plan = parse(LayerPlan, pending["plan"])
        validate_plan(plan, asset.config)
        asset.clean_work()
        pending.update({"implementer_id": implementer_id, "files": {}, "receipts": {}, "reviews": {}})
        asset.state["phase"] = "planned"
        asset.save()
        payload = {"config": asset.marker["config"], "plan": pending["plan"]}
        if asset.state["master_hash"]:
            payload["source"] = str(asset.path("asset.aseprite"))
        try:
            result = aseprite.execute(asset, "render", payload, "render")
            for filename in ("candidate.aseprite", "layer.png", "composite.png"):
                source = asset.path(f".work/render/{filename}")
                destination = asset.path(f".work/{filename}")
                os.replace(source, destination)
                pending["files"][f".work/{filename}"] = file_hash(destination)
            asset.assert_file("asset.aseprite", pending["base_master_hash"])
        except Exception:
            asset.clean_work()
            pending["files"] = {}
            raise
        finally:
            aseprite.remove_job(asset, "render")
        asset.state["toolchain"] = {"aseprite_version": result["aseprite_version"], "api_version": result["api_version"],
                                    "executable": result["executable"], "render_script_hash": result["script_hash"], "last_render_process": result["process"]}
        asset.state["phase"] = "rendered"
        asset.state["last_error"] = None
        asset.record("render_layer", layer_id=plan.id, implementer_id=implementer_id,
                     plan_hash=pending["plan_hash"], candidate_hash=pending["files"][".work/candidate.aseprite"])
        asset.save()
        return _response(asset, candidate=str(asset.path(".work/candidate.aseprite")), hashes=pending["files"])


def _plans(asset: Asset, include_pending: bool = True) -> list[LayerPlan]:
    plans = dict(asset.state["plans"])
    if include_pending and asset.state["pending"]:
        pending = asset.state["pending"]["plan"]
        plans[pending["id"]] = pending
    return [parse(LayerPlan, plans[layer]) for layer in asset.config.layers if layer in plans]


def _holder(asset: Asset, target: str) -> dict:
    if target == "atlas":
        return asset.state["atlas"]
    if asset.state.get("pending_palette"):
        return asset.state["pending_palette"]
    return asset.state["pending"]


def _binding(asset: Asset, target: str) -> dict:
    holder = _holder(asset, target)
    if target == "atlas":
        plan_hash = holder["spec_hash"]
    elif asset.state.get("pending_palette"):
        plan_hash = holder["palette_hash"]
    else:
        plan_hash = holder["plan_hash"]
    return {"target": target, "config_hash": asset.marker["config_hash"], "master_hash": asset.state["master_hash"],
            "plan_hash": plan_hash, "files": holder["files"]}


def verify(asset_path: str, target: str, verifier_id: str) -> dict:
    identity(verifier_id)
    with operation(asset_path, "verify") as asset:
        allowed = {"layer": {"rendered", "layer_verified"}, "composite": {"composed", "composite_verified"},
                   "atlas": {"atlas_exported", "atlas_verified"}}
        if target not in allowed:
            raise PixelwrightError("plan_invalid", "target must be layer, composite or atlas.")
        _phase(asset, allowed[target])
        holder = _holder(asset, target)
        if not holder:
            raise PixelwrightError("phase_error", f"No active candidate for target {target}.")
        if verifier_id == holder["implementer_id"]:
            raise PixelwrightError("identity_conflict", "Independent verifier must have a different audit label from the implementer.")
        binding = _binding(asset, target)
        if target == "atlas":
            report = verification.verify_atlas(asset.config, _plans(asset, False), parse(AtlasSpec, holder["spec"]),
                                               read_json(asset.path(".work/atlas.json")), asset.path(".work/atlas.png"), asset.state["master_hash"])
        else:
            is_palette_rev = bool(asset.state.get("pending_palette"))
            effective_config = asset.config.model_copy(update={"palette": holder["new_palette"]}) if is_palette_rev else asset.config
            try:
                actual = aseprite.execute(asset, "inspect", {"source": str(asset.path(".work/candidate.aseprite"))}, "inspect")
                baseline = None
                if not is_palette_rev and asset.state["master_hash"]:
                    baseline_result = aseprite.execute(asset, "inspect", {"source": str(asset.path("asset.aseprite"))}, "baseline")
                    baseline = (baseline_result, asset.path(".work/baseline"))
                revision = None if is_palette_rev else (parse(Revision, holder["revision"]) if holder["revision"] else None)
                layer_id = None if is_palette_rev else holder["plan"]["id"]
                report = verification.verify_inspection(effective_config, _plans(asset, include_pending=not is_palette_rev),
                                                        actual, asset.path(".work/inspect"), target, layer_id,
                                                        baseline, revision.rect if revision else None)
                # 展示出口也必须与重新打开的实际 ASE 相符，不能只验证独立临时图。
                preview_names = ("composite",) if is_palette_rev else ("layer", "composite")
                for name in preview_names:
                    if name == "layer":
                        inspected_layer = next(layer for layer in actual["layers"] if layer["name"] == layer_id)
                        expected_path = asset.path(".work/inspect") / inspected_layer["file"]
                    else:
                        expected_path = asset.path(".work/inspect/composite.png")
                    expected = verification.read_pixels(expected_path, effective_config.width, effective_config.height)
                    exported = verification.read_pixels(asset.path(f".work/{name}.png"), effective_config.width, effective_config.height)
                    check = verification.compare(exported, expected, effective_config.width)
                    report[f"{name}_preview_matches_ase"] = check
                    if not check["passed"]:
                        report.update({"passed": False, "classification": "implementation_mismatch"})
            finally:
                aseprite.remove_job(asset, "inspect")
                aseprite.remove_job(asset, "baseline")
        asset.assert_fresh()
        receipt = {"binding": binding, "binding_hash": digest(binding), "verifier_id": verifier_id, "report": report}
        holder["receipts"][target] = receipt
        holder["reviews"].pop(target, None)
        if report["passed"]:
            asset.state["phase"] = f"{target}_verified"
            asset.state["last_error"] = None
        else:
            asset.state["phase"] = {"layer": "rendered", "composite": "composed", "atlas": "atlas_exported"}[target]
            asset.state["last_error"] = {"code": report["classification"], "message": "Mechanical verification failed; gate did not advance.", "details": report}
        asset.record("verify", target=target, binding_hash=receipt["binding_hash"], verifier_id=verifier_id,
                     passed=report["passed"], classification=report["classification"])
        asset.save()
        return {**_response(asset, receipt=receipt), "ok": report["passed"]}


def _check_receipt(asset: Asset, target: str) -> dict:
    holder = _holder(asset, target)
    receipt = holder["receipts"].get(target) if holder else None
    if not receipt or not receipt["report"]["passed"] or receipt["binding_hash"] != digest(_binding(asset, target)):
        raise PixelwrightError("stale_evidence", "No current passing mechanical receipt for this target.")
    return receipt


def review(asset_path: str, target: str, reviewer_id: str, verdict: str, observations: str,
           requirement_checks: list[RequirementCheck], clean_viewed: bool, native_viewed: bool,
           independent_session: str) -> dict:
    identity(reviewer_id)
    identity(independent_session)
    if verdict not in {"accept", "reject"} or not observations.strip():
        raise PixelwrightError("plan_invalid", "Review needs accept/reject and concrete observations.")
    if not clean_viewed or not native_viewed:
        raise PixelwrightError("review_incomplete", "Review the clean full composition first and native details second before recording a verdict.")
    with operation(asset_path, "review") as asset:
        if target not in {"layer", "composite", "atlas"}:
            raise PixelwrightError("plan_invalid", "Unknown review target.")
        _phase(asset, {f"{target}_verified"})
        receipt = _check_receipt(asset, target)
        holder = _holder(asset, target)
        if reviewer_id == holder["implementer_id"]:
            raise PixelwrightError("identity_conflict", "Implementer cannot accept their own output; use an independent reviewer.")
        checks = [parse(RequirementCheck, check) for check in requirement_checks]
        unique([check.id for check in checks], "Review requirement IDs")
        required = {requirement.id for requirement in asset.config.requirements if target in requirement.targets}
        if {check.id for check in checks} != required:
            raise PixelwrightError("review_incomplete", "Review checks must cover exactly the relevant frozen requirement IDs.", {"required": sorted(required)})
        if verdict == "accept" and not all(check.passed for check in checks):
            raise PixelwrightError("review_incomplete", "Acceptance requires every relevant requirement check to pass.")
        record = {"reviewer_id": reviewer_id, "independent_session": independent_session, "verdict": verdict,
                  "observations": observations, "requirement_checks": [check.model_dump() for check in checks],
                  "clean_viewed": clean_viewed, "native_viewed": native_viewed,
                  "binding_hash": receipt["binding_hash"], "identity_limit": "Audit labels are not host-enforced identity."}
        holder["reviews"][target] = record
        asset.record("review", target=target, **record)
        if verdict == "reject":
            asset.state["last_error"] = {"code": "visual_design_failure", "message": observations, "details": {"target": target}}
            asset.save()
            return {**_response(asset, review=record), "ok": False}
        asset.state["last_error"] = None
        if target == "layer":
            asset.state["phase"] = "layer_reviewed"
            asset.save()
        elif target == "composite":
            if asset.state.get("pending_palette"):
                _commit_palette(asset)
            else:
                _commit(asset)
        else:
            _publish(asset)
        return _response(asset, review=record)


def compose(asset_path: str) -> dict:
    with operation(asset_path, "compose") as asset:
        _phase(asset, {"layer_reviewed"})
        receipt = _check_receipt(asset, "layer")
        review_record = asset.state["pending"]["reviews"].get("layer")
        if not review_record or review_record["verdict"] != "accept" or review_record["binding_hash"] != receipt["binding_hash"]:
            raise PixelwrightError("stale_evidence", "Layer visual review is missing or stale.")
        # 候选已经保留全部图层；组合阶段从该 ASE 重新导出，不另存图层 ASE。
        try:
            aseprite.execute(asset, "inspect", {"source": str(asset.path(".work/candidate.aseprite"))}, "compose")
            generated = asset.path(".work/compose/composite.png")
            current = asset.path(".work/composite.png")
            if file_hash(generated) != file_hash(current):
                expected = verification.read_pixels(generated, asset.config.width, asset.config.height)
                actual = verification.read_pixels(current, asset.config.width, asset.config.height)
                if expected != actual:
                    raise PixelwrightError("stale_evidence", "Composition differs from the reviewed candidate preview.")
        finally:
            aseprite.remove_job(asset, "compose")
        asset.assert_fresh()
        asset.state["phase"] = "composed"
        asset.record("compose", candidate_hash=asset.state["pending"]["files"][".work/candidate.aseprite"])
        asset.save()
        return _response(asset, composite=str(asset.path(".work/composite.png")))


def _commit(asset: Asset) -> None:
    pending = asset.state["pending"]
    asset.assert_fresh()
    _check_receipt(asset, "composite")
    asset.state["phase"] = "committing"
    asset.save()
    os.replace(asset.path(".work/candidate.aseprite"), asset.path("asset.aseprite"))
    os.replace(asset.path(".work/composite.png"), asset.path("composite.png"))
    layer_id = pending["plan"]["id"]
    asset.state["plans"][layer_id] = pending["plan"]
    asset.state["master_hash"] = file_hash(asset.path("asset.aseprite"))
    asset.state["composite_hash"] = file_hash(asset.path("composite.png"))
    asset.state["accepted"][layer_id] = {"plan_hash": pending["plan_hash"], "planner_id": pending["planner_id"],
                                         "implementer_id": pending["implementer_id"], "receipts": pending["receipts"],
                                         "reviews": pending["reviews"], "committed_master_hash": asset.state["master_hash"]}
    _invalidate_atlas(asset)
    asset.state["pending"] = None
    asset.clean_work()
    asset.state["phase"] = "ready_for_atlas" if len(asset.state["plans"]) == len(asset.config.layers) else "awaiting_plan"
    asset.record("commit", layer_id=layer_id, master_hash=asset.state["master_hash"], plan_hash=pending["plan_hash"])
    asset.save()


def _commit_palette(asset: Asset) -> None:
    pending = asset.state["pending_palette"]
    asset.assert_fresh()
    _check_receipt(asset, "composite")
    asset.state["phase"] = "committing"
    asset.save()
    os.replace(asset.path(".work/candidate.aseprite"), asset.path("asset.aseprite"))
    os.replace(asset.path(".work/composite.png"), asset.path("composite.png"))
    previous_config_hash = asset.marker["config_hash"]
    asset.marker["config"]["palette"] = pending["new_palette"]
    asset.marker["config_hash"] = digest(asset.marker["config"])
    revisions = asset.marker["provenance"].setdefault("palette_revisions", [])
    revisions.append({
        "at": time.time(),
        "previous_config_hash": previous_config_hash,
        "new_config_hash": asset.marker["config_hash"],
        "updated_keys": sorted(pending["palette_updates"]),
        "reason": pending["reason"],
        "planner_id": pending["planner_id"],
    })
    asset.save_marker()
    asset.config = parse(AssetConfig, asset.marker["config"])
    asset.state["config_hash"] = asset.marker["config_hash"]
    asset.state["master_hash"] = file_hash(asset.path("asset.aseprite"))
    asset.state["composite_hash"] = file_hash(asset.path("composite.png"))
    asset.state.setdefault("palette_revisions", []).append({
        "palette_hash": pending["palette_hash"],
        "updated_keys": sorted(pending["palette_updates"]),
        "reason": pending["reason"],
        "planner_id": pending["planner_id"],
        "implementer_id": pending["implementer_id"],
        "receipt": pending["receipts"]["composite"],
        "review": pending["reviews"]["composite"],
        "committed_master_hash": asset.state["master_hash"],
    })
    _invalidate_atlas(asset)
    asset.state["pending_palette"] = None
    asset.clean_work()
    asset.state["phase"] = "ready_for_atlas" if len(asset.state["plans"]) == len(asset.config.layers) else "awaiting_plan"
    asset.record("commit_palette", master_hash=asset.state["master_hash"],
                 palette_hash=pending["palette_hash"], config_hash=asset.marker["config_hash"])
    asset.save()


def _layout(asset: Asset, spec: AtlasSpec) -> dict:
    cursor_x = cursor_y = spec.padding
    row_height = 0
    entries = []
    for entry in spec.entries:
        if cursor_x + entry.crop.width + spec.padding > spec.max_width:
            cursor_x = spec.padding
            cursor_y += row_height + spec.padding
            row_height = 0
        entries.append({"name": entry.name, "rect": {"x": cursor_x, "y": cursor_y, "width": entry.crop.width, "height": entry.crop.height},
                        "crop": entry.crop.model_dump(), "canvas": {"width": asset.config.width, "height": asset.config.height},
                        "anchor": entry.anchor.model_dump(), "layer_ids": entry.layer_ids, "state": entry.state, "direction": entry.direction})
        cursor_x += entry.crop.width + spec.padding
        row_height = max(row_height, entry.crop.height)
    height = cursor_y + row_height + spec.padding
    if height > 2048 or spec.max_width * height > 4_194_304:
        raise PixelwrightError("plan_invalid", "Atlas exceeds native v1 limits: 2048 per axis and 4,194,304 pixels.")
    return {"format": 1, "width": spec.max_width, "height": height, "padding": spec.padding, "entries": entries,
            "source_master_hash": asset.state["master_hash"],
            "source_plan_hashes": {plan.id: digest(plan.model_dump(mode="json")) for plan in _plans(asset, False)},
            "spec_hash": digest(spec.model_dump(mode="json")), "rotation": False, "scale": 1}


def export_atlas(asset_path: str, spec: AtlasSpec, implementer_id: str) -> dict:
    identity(implementer_id)
    with operation(asset_path, "export_atlas") as asset:
        _phase(asset, {"ready_for_atlas", "atlas_exported", "atlas_verified", "complete"})
        if asset.state["pending"] or asset.state.get("pending_palette") or len(asset.state["plans"]) != len(asset.config.layers):
            raise PixelwrightError("phase_error", "All required layers and the current composite must be accepted before atlas export.")
        spec = parse(AtlasSpec, spec)
        validate_atlas(spec, asset.config)
        layout = _layout(asset, spec)
        asset.clean_work()
        # 重导出失败或被拒绝时，当前已发布文件及其证据仍然可用。
        asset.state["atlas"] = None
        asset.state["phase"] = "ready_for_atlas"
        asset.save()
        try:
            aseprite.execute(asset, "atlas", {"source": str(asset.path("asset.aseprite")),
                                             "spec": spec.model_dump(mode="json"), "layout": layout}, "atlas")
            os.replace(asset.path(".work/atlas/atlas.png"), asset.path(".work/atlas.png"))
            atomic_json(asset.path(".work/atlas.json"), layout)
            asset.assert_file("asset.aseprite", asset.state["master_hash"])
        except Exception:
            asset.clean_work()
            raise
        finally:
            aseprite.remove_job(asset, "atlas")
        asset.state["atlas"] = {"spec": spec.model_dump(mode="json"), "spec_hash": digest(spec.model_dump(mode="json")),
                                "base_master_hash": asset.state["master_hash"], "implementer_id": implementer_id,
                                "files": {name: file_hash(asset.path(name)) for name in (".work/atlas.png", ".work/atlas.json")},
                                "receipts": {}, "reviews": {}}
        asset.state["phase"] = "atlas_exported"
        asset.state["last_error"] = None
        asset.record("export_atlas", spec_hash=asset.state["atlas"]["spec_hash"], master_hash=asset.state["master_hash"])
        asset.save()
        return _response(asset, atlas=str(asset.path(".work/atlas.png")), metadata=str(asset.path(".work/atlas.json")))


def _publish(asset: Asset) -> None:
    holder = asset.state["atlas"]
    asset.assert_fresh()
    _check_receipt(asset, "atlas")
    asset.state["phase"] = "publishing"
    asset.save()
    for filename in ("atlas.png", "atlas.json"):
        os.replace(asset.path(f".work/{filename}"), asset.path(filename))
    asset.state["published"] = {"spec": holder["spec"], "master_hash": asset.state["master_hash"],
                                "files": {name: file_hash(asset.path(name)) for name in ("atlas.png", "atlas.json")},
                                "receipt": holder["receipts"]["atlas"], "review": holder["reviews"]["atlas"]}
    asset.state["atlas"] = None
    asset.clean_work()
    asset.state["phase"] = "complete"
    asset.record("publish", master_hash=asset.state["master_hash"], files=asset.state["published"]["files"])
    asset.save()


def status(asset_path: str) -> dict:
    asset = Asset.load(asset_path)
    issue = None
    try:
        asset.assert_fresh()
    except PixelwrightError as exc:
        issue = exc.result()["error"]
    lock = read_json(asset.path(".lock")) if asset.path(".lock").exists() else None
    pending_palette = asset.state.get("pending_palette")
    return {**_response(asset), "ok": issue is None, "integrity_error": issue, "lock": lock,
            "last_error": asset.state["last_error"], "native_size": [asset.config.width, asset.config.height],
            "required_layers": asset.config.layers, "accepted_layers": [layer for layer in asset.config.layers if layer in asset.state["plans"]],
            "pending_layer": asset.state["pending"]["plan"]["id"] if asset.state["pending"] else None,
            "pending_palette_keys": sorted(pending_palette["palette_updates"]) if pending_palette else None,
            "style": asset.marker.get("style"),
            "config_hash": asset.marker["config_hash"], "master_hash": asset.state["master_hash"],
            "pending_hashes": pending_palette["files"] if pending_palette else (asset.state["pending"]["files"] if asset.state["pending"] else {}),
            "atlas_hashes": asset.state["atlas"]["files"] if asset.state["atlas"] else {},
            "published_hashes": asset.state["published"]["files"] if asset.state["published"] else {},
            "toolchain": asset.state["toolchain"], "recent_records": asset.state["records"][-5:],
            "recovery": "Restore changed accepted files to their recorded hashes. Re-submit/re-render a changed candidate; re-export a changed pending atlas. An interrupted commit requires manual inspection. Never clear a lock before its PID stops." if issue or lock else None}


def _load_project_png(asset: Asset, raw_path: str, label: str) -> Image.Image:
    project = native_absolute(asset.marker["project_root"], "recorded project_root")
    resolved = contained(native_absolute(raw_path, label), project, strict_child=True)
    if not resolved.is_file():
        raise PixelwrightError("path_error", f"{label} does not exist: {resolved}")
    try:
        with Image.open(resolved) as opened:
            return opened.convert("RGBA")
    except (OSError, ValueError) as exc:
        raise PixelwrightError("tool_error", f"Cannot decode {label}: {exc}") from exc


def _contact_sheet(images: list[Image.Image], pad: int = 4) -> Image.Image:
    width = sum(img.width for img in images) + pad * (len(images) + 1)
    height = max(img.height for img in images) + pad * 2
    sheet = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    cursor = pad
    for index, img in enumerate(images):
        sheet.paste(img, (cursor, pad))
        cursor += img.width
        if index < len(images) - 1:
            divider_x = cursor + pad // 2
            for y in range(height):
                sheet.putpixel((divider_x, y), _DIVIDER_COLOR)
            cursor += pad
    return sheet


def preview(asset_path: str, target: str, crop: Rect | None = None, scale: float = 1.0, include_image: bool = False,
            backdrop_path: str | None = None, backdrop_offset: Point | None = None,
            compare_paths: list[str] | None = None) -> dict:
    if type(scale) not in (int, float) or not math.isfinite(scale) or not 0 < scale <= 16:
        raise PixelwrightError("plan_invalid", "Diagnostic preview scale must be a finite number greater than 0 and at most 16.")
    if backdrop_offset is not None and backdrop_path is None:
        raise PixelwrightError("plan_invalid", "backdrop_offset requires backdrop_path.")
    if compare_paths is not None and (not isinstance(compare_paths, list) or not (1 <= len(compare_paths) <= 4)):
        raise PixelwrightError("plan_invalid", "compare_paths must contain between 1 and 4 project PNG paths.")
    with operation(asset_path, "preview") as asset:
        pending_palette = asset.state.get("pending_palette")
        if target == "layer" and asset.state["pending"] and asset.state["pending"]["files"]:
            relative = ".work/layer.png"
        elif target == "composite":
            if pending_palette and pending_palette["files"]:
                relative = ".work/composite.png"
            elif asset.state["pending"] and asset.state["pending"]["files"]:
                relative = ".work/composite.png"
            else:
                relative = "composite.png"
        elif target == "atlas":
            relative = ".work/atlas.png" if asset.state["atlas"] else "atlas.png"
        else:
            raise PixelwrightError("phase_error", "No current image for this preview target.")
        source = asset.path(relative)
        if not source.is_file():
            raise PixelwrightError("phase_error", "The requested image has not been rendered yet.")
        with Image.open(source) as opened:
            image = opened.convert("RGBA")
        native_size = list(image.size)
        diagnostic = False
        if backdrop_path is not None:
            offset = parse(Point, backdrop_offset) if backdrop_offset is not None else Point(x=0, y=0)
            if offset.x < 0 or offset.y < 0:
                raise PixelwrightError("plan_invalid", "backdrop_offset coordinates must be non-negative.")
            backdrop = _load_project_png(asset, backdrop_path, "backdrop_path")
            canvas = Image.new("RGBA", (max(backdrop.width, offset.x + image.width),
                                        max(backdrop.height, offset.y + image.height)), (0, 0, 0, 0))
            canvas.paste(backdrop, (0, 0))
            canvas.alpha_composite(image, dest=(offset.x, offset.y))
            image = canvas
            diagnostic = True
        if compare_paths is not None:
            panels = [image, *(_load_project_png(asset, item, "compare_paths") for item in compare_paths)]
            image = _contact_sheet(panels)
            diagnostic = True
        if crop is not None:
            crop = parse(Rect, crop)
            if crop.x < 0 or crop.y < 0 or crop.x + crop.width > image.width or crop.y + crop.height > image.height:
                raise PixelwrightError("plan_invalid", "Preview crop is outside the actual image.")
            image = image.crop((crop.x, crop.y, crop.x + crop.width, crop.y + crop.height))
            diagnostic = True
        if scale != 1:
            image = image.resize((max(1, round(image.width * scale)), max(1, round(image.height * scale))), Image.Resampling.NEAREST)
            diagnostic = True
        encoded = io.BytesIO()
        image.save(encoded, format="PNG", optimize=True)
        content = encoded.getvalue()
        if len(content) > 500_000:
            raise PixelwrightError("preview_too_large", "Preview exceeds 500 KB. Request a native crop or a smaller diagnostic scale; the original remains unchanged.",
                                   {"bytes": len(content), "limit": 500_000, "native_size": native_size, "source_path": str(source)})
        result = {"ok": True, "path": str(source), "source_bytes": source.stat().st_size, "source_hash": file_hash(source),
                  "preview_bytes": len(content), "native_size": native_size, "preview_size": list(image.size),
                  "crop": crop.model_dump() if crop else None, "scale": scale,
                  "backdrop_used": backdrop_path is not None, "compare_count": len(compare_paths) if compare_paths else 0,
                  "label": "Diagnostic preview (backdrop/comparison/crop/nearest-neighbor); source unchanged" if diagnostic else "Clean native image",
                  "mime_type": "image/png"}
        if include_image:
            result["image_base64"] = base64.b64encode(content).decode("ascii")
        return result
