# Role Handoff & Subagent Isolation

Pixelwright separates planning, mechanical rendering, and independent validation/visual review into three distinct roles using Antigravity's native subagents (`invoke_subagent`).

## Roles

- **Planner (Primary Session)**: Owns user intent, style baseline (`style.json`), palette, complete pre-drawing native pixel plans (hand-authored or programmatically generated via `scripts/plan_helper.py`), geometry assertions, bounded revisions, palette revisions, and failure attribution. Never derives an authoritative plan from a rendered or generated image.
- **Implementer (`agents/pixelwright-implementer.md`)**: Invoked in an isolated subagent context with `asset_path`, `plan_hash` / `palette_hash` (or `AtlasSpec`), authorized target, and read-only brief. Calls `render_layer` or `export_atlas` with its own distinct audit label. Never alters plans, invents pixels, edits masters outside tools, or approves its own output.
- **Validator & Reviewer (`agents/pixelwright-reviewer.md`)**: Invoked in a clean isolated subagent context distinct from both Planner and Implementer. Calls `verify`, inspects mechanical pixel/geometry/`palette_distribution` reports, views the **clean full composition first** (via `preview` or high-resolution `read_file`), optionally inspects backdrop/reference comparisons (`preview(backdrop_path=..., compare_paths=...)`) and native detail crops, evaluates both objective requirements and visual craft honestly, and records `review` only for the exact verified fingerprints. Passing a layer never passes the composition or atlas.

## Attribution & Iteration Discipline

- **`implementation_mismatch`**: Keep expected pixels unchanged unless independent evidence proves the plan itself was wrong; assign repair to the implementer/tool boundary.
- **`plan_geometry_failure` / `plan_style_failure` / `visual_design_failure`**: Return to the Planner to revise the plan, geometry (with `geometry_reason`), or palette (`revise_palette`). Rerender, reverify, and rereview before advancing.
- **True Context Separation**: Never simulate independence by invoking all roles from one session with invented labels. Tool identity strings catch accidental label reuse; real isolation comes from dispatching `pixelwright-implementer` and `pixelwright-reviewer` via `invoke_subagent`. Reuse an idle subagent via `send_message` only when continuing the same role on the same asset/rework loop, and stop active subagents cleanly on user interrupt.
- **Parallel Multi-Asset Work**: Distinct assets hold independent locks and may be planned/rendered/reviewed concurrently while sharing one read-only project `style.json` to preserve cross-asset palette and scale consistency.

## Minimum Handoff Record

Include in every subagent brief and return summary:
- `asset_path`, current `phase`, and active fingerprints (`config_hash`, `plan_hash`/`palette_hash`/`spec_hash`, `candidate_hash`, `master_hash`)
- Target (`layer` / `composite` / `atlas`), layer ID or `AtlasSpec`, and authorized `revision.rect` (if any)
- Frozen requirement IDs, style/reference paths, backdrop/comparison paths (if applicable)
- Exact tool outcomes, clean/comparison/native viewing evidence, failure classification, responsible owner, and next action
