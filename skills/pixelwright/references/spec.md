# Pixelwright Native Contract v1

Pixelwright 26.1230.0 runs on a host Python 3.11+ with `venv` and `ensurepip`, plus a user-supplied Aseprite with scripting support. The portable entry `python -B ${PLUGIN_ROOT}/scripts/launch.py` serves the packaged MCP discovery catalog using only the Python standard library so client connection completes immediately. On the first tool call, the launcher serializes setup inside the plugin's isolated runtime directory (`${PLUGIN_DATA}/venv`, or `PIXELWRIGHT_RUNTIME_DIR` when explicitly overridden), installs the pinned `requirements.txt` (`mcp==2.3.0`, `Pillow==13.0.0`) as needed, replays the MCP handshake, and forwards stdio directly to `scripts/server.py`.

Existing compatible runtime packages are reused offline. No `.venv` is created inside user project repositories, and a single MCP connection can work across multiple projects cleanly. Setup diagnostics go to stderr; stdout is strictly reserved for JSON-RPC. Cold installation honors pip's configured index, certificate, proxy, and local wheel sources while rejecting external `target`, `prefix`, or `root` installation redirects in pip configuration. Cancelling the activating request or closing stdin before handoff aborts setup, returns JSON-RPC error `-32800`, and skips the tool operation. Pre-warming is also available via `python -B scripts/launch.py --prepare-runtime [--runtime-dir <abs_dir>]`.

## Aseprite Resolution

Aseprite is resolved in strict priority order:
1. Explicit `aseprite_path` argument (or recorded `aseprite_path` in `.pixelwright.json`): must be a nonempty native absolute existing file; invalid explicit paths fail immediately and never fall back.
2. `ASEPRITE_BIN` environment variable: when set, must point to an existing file; invalid values fail immediately without fallback.
3. System `PATH` (`aseprite` / `Aseprite.exe`).
4. Read-only standard OS / Steam install discovery (unless `PIXELWRIGHT_DISABLE_AUTO_DETECT=1`). Never launches Aseprite during discovery.

`doctor` reports `executable` and `executable_source` (`explicit`, `asset_binding`, `env`, `path`, or `auto_detected`). Even `aseprite --version` can initialize Aseprite's crash database, so standalone `doctor()` inspects dependencies without spawning Aseprite; `doctor(asset_path=...)` runs the owned profile probe and verifies `app.fs.userConfigPath`.

## Paths, Ownership & Shared Style Packs

`create_asset(project_root, resource_dir, asset_name, config, planner_id, aseprite_path=None, style_file=None)` requires a native absolute existing `project_root` and an explicit `resource_dir` strictly beneath `project_root`. `asset_name` and all design IDs match `[A-Za-z][A-Za-z0-9_-]{0,63}`. Occupied directories are rejected. Project assets, runtime environments, and auxiliary reads may never reside inside the plugin installation (`PLUGIN_ROOT`) or `${PLUGIN_DATA}`.

Optional `style_file` points to a JSON file strictly inside `project_root`:

```json
{
  "style_version": 1,
  "palette": {"clear": [0,0,0,0], "ink": [32,40,56,255], "accent": [213,153,71,255]},
  "palette_budget": {"accent": {"max_ratio": 0.25}},
  "metrics": {"tile_width": 16, "frame_border": 2},
  "references": ["art/style_sheet.png"],
  "forbidden_notes": ["Avoid unapproved high-saturation accents outside the accent budget."]
}
```

When `style_file` is supplied:
- If `config.palette` is omitted/empty, the asset inherits `style.palette`.
- If `config.palette` is supplied, every entry must match `style.palette` identically (strict subset).
- `style.palette_budget` rules for included palette IDs are enforced on composite verification; asset-level `palette_budget` entries may tighten but never loosen shared style bounds.
- A hashed snapshot of the style pack is stored in `.pixelwright.json` (`marker.style`) for reviewer visibility.

Permanent files in an owned asset directory are `.pixelwright.json`, `state.json`, `asset.aseprite` (single multi-layer editable master), `composite.png`, and finally `atlas.png` / `atlas.json`. `.work` holds at most one candidate ASE plus temporary inspection exports and is cleaned on commit/publish. Failed Aseprite jobs remove their own job directory. Submitting a revision, palette revision, or re-export preserves currently published `atlas.*` until an accepted master commit invalidates them or a replacement atlas is published.

State and marker envelopes carry SHA-256 fingerprints (`payload` + `sha256`). Every receipt binds config, plan/palette/spec, candidate/export, and master hashes. A single-writer `.lock` (`O_CREAT|O_EXCL`) prevents concurrent writes and records its PID. Multi-file commits write `committing` / `publishing` before replacing artifacts; interrupted states surface explicitly and never advance automatically.

## Frozen Config, Full RLE Plan & Palette Revision

Input models forbid extra fields, coercive booleans/floats for integers, duplicate IDs, duplicate JSON keys, missing pixel coverage, unknown palette IDs, and out-of-canvas coordinates. Canvas and atlas axes are `1..2048` with maximum `4,194,304` pixels. Assets are static single-frame RGBA with normal blend, layer/cel opacity 255, `z_index = 0`, alpha strictly `0` or `255`, and every transparent color strictly `[0,0,0,0]`.

Config example:

```json
{
  "contract_version": 1,
  "width": 4,
  "height": 4,
  "palette": {"clear": [0,0,0,0], "ink": [32,40,56,255]},
  "palette_budget": {"ink": {"min_ratio": 0.1, "max_ratio": 1.0}},
  "layers": ["base", "detail"],
  "requirements": [{"id":"silhouette","text":"Centered two-pixel solid square with clean edges.","targets":["layer","composite","atlas"]}],
  "guides": {"points":{},"lines":{},"parallel":[]}
}
```

`submit_plan(asset_path, planner_id, plan?, plan_file?, revision?, geometry_reason?)` requires exactly one inline `plan` or an absolute JSON `plan_file` strictly inside `resource_root` (prefer `<asset_path>/.work/plan-input.json`, which is read before `.work` cleanup). Every row must be an ordered list of `[positive_int_length, palette_id]` runs summing to `width`, with explicit transparent runs. Exactly one `bounds` check and at least one `probe` check are required. Empty transparent layers use `bounds.rect = null` and a transparent probe; absent Aseprite cels are interpreted as transparent without dropping layer identity.

Geometry check kinds:
- `bounds`: exact opaque bounding rectangle (`rect`), or `null` for fully transparent layers.
- `probe`: exact native point and palette color.
- `line`: integer Bresenham line between points or guide point IDs in a declared color.
- `edge`: line plus cardinal `outside: {x, y}` (`|x|+|y| == 1`) and `outside_palette_id`.
- `guide_line`: named `guides.lines` ID and color; `guides.parallel` pairs enforce zero integer cross product.

`revise_palette(asset_path, planner_id, palette_updates, reason)` allows audited in-place palette RGBA updates on assets with at least one accepted layer and no pending layer plan:
- Every updated key must already exist in the current palette, change at least one RGBA value, and preserve its opacity class (`alpha == 0` stays `[0,0,0,0]`, `alpha == 255` stays `255`).
- Enters `palette_planned`; `render_layer` re-renders all accepted layers from their unchanged frozen RLEs using the new palette into `.work/candidate.aseprite` and `.work/composite.png` (`composed`); `verify(target="composite")` checks all layers, geometry, composite pixels, and palette budgets; `review(target="composite", verdict="accept")` atomically updates `asset.aseprite`, `composite.png`, `.pixelwright.json` (`config.palette`, `config_hash`, provenance audit), invalidates stale published atlas files, and cleans `.work`.

## Eleven Tools & Lifecycle

| Tool | Inputs and Behavior |
| --- | --- |
| `doctor` | Optional `asset_path` or `aseprite_path`, never both (`plan_invalid`). Standalone reports runtime venv, package versions, and Aseprite executable/source without launching Aseprite. With `asset_path`, runs isolated `doctor.lua` profile verification. |
| `create_asset` | Explicit `project_root`, `resource_dir`, `asset_name`, `config`, `planner_id`, optional `aseprite_path` (validated before writes), optional `style_file`. Phase `awaiting_plan`. |
| `submit_plan` | Inline `plan` or resource-contained `plan_file`; next required layer only, or bounded accepted revision (`revision: {rect, reason, geometry_reason?}`). Phase `planned`. |
| `revise_palette` | `asset_path`, `planner_id`, `palette_updates`, `reason`; audited in-place recolor preserving opacity classes and frozen RLEs. Phase `palette_planned`. |
| `render_layer` | `asset_path`, `implementer_id`; blank-paints frozen layer plan (`rendered`) or batch-renders pending palette revision across all accepted layers (`composed`). |
| `verify` | `asset_path`, `target` (`layer`, `composite`, `atlas`), `verifier_id`; independent Python pixel, geometry, protected-content, `palette_distribution`/budget, and atlas verification. Never sets `visual_approval=true`. |
| `review` | `asset_path`, `target`, `reviewer_id`, `verdict` (`accept`/`reject`), `observations`, `requirement_checks`, `clean_viewed`, `native_viewed`, `independent_session`. Composite accept commits; atlas accept publishes. |
| `compose` | `asset_path`; requires accepted layer receipt & review; confirms candidate composite matches reviewed preview. Phase `composed`. |
| `export_atlas` | `asset_path`, `spec`, `implementer_id`; requires all layers accepted and no pending plan/palette revision. Deterministic integer shelves, no rotation/scaling. Phase `atlas_exported`. |
| `status` | `asset_path`; phase, next action, integrity/lock status, style snapshot, hashes, toolchain, recent records, and recovery guidance. |
| `preview` | `asset_path`, `target`, optional `crop`, `scale` `(0, 16]`, `include_image`, read-only project `backdrop_path` + `backdrop_offset`, and `compare_paths` (1–4 project PNGs for 1:1 side-by-side comparison). Strictly `<= 500,000` bytes per encoded PNG; never mutates source pixels. |

Standard layer sequence: `create_asset` → `submit_plan` → `render_layer` → `verify(layer)` → `review(layer)` → `compose` → `verify(composite)` → `review(composite)` (commit) → next layer.
Palette revision sequence: `revise_palette` → `render_layer` → `verify(composite)` → `review(composite)` (commit).
Atlas sequence: `export_atlas` → `verify(atlas)` → `review(atlas)` (publish).

## Atlas Specification

Selections retain frozen bottom-to-top layer order. Crops are native canvas rectangles; anchors are integer coordinates measured from crop top-left within inclusive edges (`0 <= x <= crop.width`, `0 <= y <= crop.height`). Deterministic shelf layout starts at `(padding, padding)`, advances horizontally by `width + padding`, wraps before exceeding `max_width - padding`, and advances rows by `row_height + padding`. Atlas dimensions are `max_width × (final_row_end + padding)`, `scale: 1`, `rotation: false`. `verify(target="atlas")` independently reconstructs layout, metadata, source hashes, cropped regions, and every padding pixel.

## Errors, Previews & Process Boundary

Known errors return MCP `isError=true` and `{"ok": false, "error": {"code": ..., "message": ..., "details": ...}}`. Failure classifications distinguish `plan_incomplete`, `plan_invalid`, `implementation_mismatch`, `plan_geometry_failure`, `plan_style_failure`, `visual_design_failure`, `tool_error`, `stale_evidence`, `phase_error`, `path_error`, `identity_conflict`, `review_incomplete`, `asset_busy`, `interrupted_state`, `preview_too_large`, `environment_error`, `environment_busy`, and `request_cancelled`.

Preview content is verified by actual encoded PNG size (`<= 500,000` bytes). Diagnostic previews (backdrop compositing, side-by-side comparison, crops, nearest-neighbor scaling) are explicitly labeled and never alter source files.

Aseprite is launched by argv with `shell=False`, bounded timeout, and owned process-group cleanup. On Windows, `CREATE_SUSPENDED` prevents execution before `AssignProcessToJobObject` succeeds, then documented Toolhelp/OpenThread APIs verify ownership and resume the unique primary thread (asserting previous suspend count `1`). POSIX uses `start_new_session=True` and `os.killpg`. Every job sets `ASEPRITE_USER_FOLDER`, `APPDATA`, `LOCALAPPDATA`, `XDG_CONFIG_HOME`, `XDG_CACHE_HOME`, and `TEMP`/`TMP`/`TMPDIR` under `.work/<job>` and asserts `app.fs.userConfigPath` inside Lua before drawing.
