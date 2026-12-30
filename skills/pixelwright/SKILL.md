---
name: pixelwright
description: Plan complete native pixel colors before drawing in Aseprite, delegate isolated layer rendering and independent visual review, revise bounded regions or palettes, and deliver one editable multi-layer ASE with a verified atlas. Use for authored pixel assets, sprites, tilesets, bitmap UI, and deterministic native-pixel production; not photo generation, vector editing, animation, or retrospective pixel plans derived from finished artwork.
---

# Pixelwright

Use this workflow when creating or revising pixel art, sprites, tilesets, or bitmap UI whose complete native pixel colors should be planned before drawing and rendered deterministically through Aseprite. Preserve the user's design intent, visual style, resource locations, and viewing instructions. Explicit user instructions take precedence; never substitute a generated image, resize painted artwork, or invent missing colors to force progress.

Read [the native contract and tool specification](references/spec.md) before the first tool call and [the role handoff](references/roles.md) before delegating. The MCP resource `pixelwright://contract` exposes the same specification.

## 1. Establish Runtime, Project & Style Baseline

1. Gather project root, existing resource directory convention, asset goal, canvas size, palette, bottom-to-top layer IDs, requirements, references, and any cross-asset constraints. Resolve only missing outcome-affecting choices. Explicit native absolute paths are required; the server working directory is never a project locator.
2. Call `doctor()` (or `doctor(aseprite_path=...)` when overriding auto-detection). On first use, Pixelwright prepares or reuses its isolated Python runtime inside `${PLUGIN_DATA}/venv` (without creating `.venv` inside the calling project) and locates Aseprite via explicit path, `ASEPRITE_BIN`, `PATH`, or read-only standard install discovery.
3. **Multi-Asset Consistency (Recommended)**: When producing a set of related assets (such as a sprite set, tileset, or UI kit), establish a project-local shared `style.json` first (`palette`, optional `palette_budget` ratio limits, shared `metrics`, `references`, and `forbidden_notes`), and pass `style_file` to `create_asset`. For a brand-new visual direction, align on a compact style reference or initial exemplar with the user before scaling out parallel asset production.
4. Create the owned asset with `create_asset(project_root=..., resource_dir=..., asset_name=..., config=..., planner_id=..., aseprite_path?=..., style_file?=...)`, then verify isolated Aseprite profile enforcement with `doctor(asset_path=...)`.
5. Keep one current `asset.aseprite` per asset, plus `.pixelwright.json`, `state.json`, `composite.png`, and accepted `atlas.png` / `atlas.json`. Temporary candidates and inspection exports belong solely under `.work` and are cleaned on commit/publish. Never store project assets inside the plugin directory or `${PLUGIN_DATA}`.

## 2. Plan, Render & Independently Validate Each Layer

1. **Plan Before Drawing**: The Planner defines the **entire native pixel map before rendering**—every row contains ordered lossless `[run_length, palette_id]` runs summing to canvas width, including every transparent `[0,0,0,0]` pixel—along with rationale and independent geometry checks (`bounds`, `probe`, and optional `line`, `edge`, `guide_line`, `parallel`).
   - For non-trivial canvases, write clean programmatic Python or reuse the bundled stdlib [plan_helper.py](../../scripts/plan_helper.py) (`PixelCanvas` primitives: rectangles, beveled panels, Bresenham lines, dithering, outlines, symmetry mirroring, ASCII grids → exact RLE + auto `bounds`) and write `.work/plan-input.json` to pass via `submit_plan(plan_file=...)`.
   - Programmatic generation must derive from authored intent and geometry **before** rendering—never reverse-engineer a plan from an already painted or generated image.
2. **Freeze Layer Plan**: Submit ONLY the next required layer with `submit_plan`. Submission absorbs `plan_file` into current state and cleans `.work`.
3. **Delegate Rendering**: Invoke the bundled **`pixelwright-implementer`** subagent (`invoke_subagent`) with `asset_path`, `plan_hash`, authorized layer ID, and read-only brief. It calls `render_layer` with its own audit label; Aseprite starts from a blank `Image`, paints the frozen RLE verbatim, and preserves all other layers in `.work/candidate.aseprite`.
4. **Delegate Independent Verification & Visual Review**: Invoke the bundled **`pixelwright-reviewer`** subagent (`invoke_subagent`) in a clean isolated context with `asset_path`, target, `implementer_id`, requirement IDs, and any backdrop or reference/peer PNG paths.
   - It runs `verify(target="layer")`, checks `palette_distribution`, views the **clean full composition first** (via `preview(include_image=true)` or read-only `read_file(..., MediaResolution="high")` if > 500 KB), optionally checks `preview(backdrop_path=..., compare_paths=...)` for scene integration and scale parity, inspects native detail crops, and records `review(target="layer")`.
   - Never simulate independent review by inventing multiple role strings inside one session.
5. **Compose & Commit**: After layer verification and review accept, call `compose`, then delegate `verify(target="composite")` (which also enforces any `palette_budget`) and `review(target="composite")` to `pixelwright-reviewer`. Acceptance atomically commits `asset.aseprite` and `composite.png`, cleans `.work`, and unlocks the next layer.

## 3. Attribute Failures & Revise Cleanly

- `plan_incomplete` / `plan_invalid`: Planner fixes missing coverage, invalid contracts, or out-of-bounds edits before rendering.
- `implementation_mismatch`: Implementer/tool owner fixes rendering, offsets, layer preservation, or export mismatches against the unchanged frozen plan. Never rewrite expected colors to bless faulty output.
- `plan_geometry_failure`: Pixels match the plan, but declared geometry assertions fail. Planner repairs the design and any affected checks from original intent with `geometry_reason` (never weaken checks to fit bad output).
- `plan_style_failure`: Pixels and geometry match, but composite opaque color ratios violate `palette_budget`. Planner adjusts color distribution or palette usage to satisfy the style budget.
- `visual_design_failure`: Independent visual review rejected silhouette, proportions, palette harmony, readability, or edge integration. Planner revises the design from concrete observations and original requirements.
- `tool_error` / `stale_evidence`: Stop the affected gate, inspect `status`, repair dependency/process/state, or rerender from the frozen plan.

### Revision Paths for Accepted Assets

- **Bounded Layer Revision**: Pass `revision: {rect, reason, geometry_reason?}` to `submit_plan`. Pixels outside `rect` must remain unchanged; existing geometry check IDs/kinds must remain; other layers and outside-rect composite pixels are independently verified against the master.
- **In-Place Palette Revision**: When geometry, structure, and layer RLEs stay identical and only palette RGBA values need adjustment, call `revise_palette(asset_path=..., planner_id=..., palette_updates=..., reason=...)` (preserving each color's opaque/transparent class). Delegate `render_layer` to `pixelwright-implementer` (re-renders all accepted layers in one pass into `composed`), then delegate `verify(target="composite")` and `review(target="composite")` to `pixelwright-reviewer`. Acceptance atomically updates `asset.aseprite`, `composite.png`, and `.pixelwright.json` while invalidating any stale published atlas. Rejected revisions leave the master and published atlas untouched.

## 4. Export & Publish Atlas

After all required layers are accepted, define named `AtlasSpec` entries (approved bottom-to-top layer subsets, native crops, anchors within crop edges, state/direction labels, `max_width`, `padding`). Delegate `export_atlas` to `pixelwright-implementer`, then `verify(target="atlas")` and `review(target="atlas")` to `pixelwright-reviewer`. Existing published `atlas.png`/`atlas.json` remain intact until replacement acceptance publishes atomically.

Deliver the editable `asset.aseprite`, `composite.png`, `atlas.png`, `atlas.json`, and state/provenance metadata. Report actual checks run, reviewed hashes, palette summary, and remaining limits honestly. Respect stop/interrupt requests immediately and confirm owned subagents and subprocesses have exited.
