# Pixelwright Validation Tests

These tests exercise the AGY plugin packaging, `install-local.py`, strict contracts, parametric canvas helper, independent pixel/geometry/palette/atlas verification, managed `${PLUGIN_DATA}/venv` runtime startup, Windows Job Object process isolation, and real Aseprite multi-layer workflows over the official MCP Python SDK.

Review labels in the tests are deliberately synthetic calibration labels; they do not establish authentic agent separation or aesthetic approval.

## Prerequisites

- Python 3.11+ with `venv` and `ensurepip`.
- An isolated test runtime prepared via `python -B scripts/launch.py --prepare-runtime --runtime-dir <scratch>/runtime-venv` (or pinned dependencies `mcp==2.3.0`, `Pillow==13.0.0`).
- A local licensed Aseprite executable (`ASEPRITE_BIN`) for real integration tests.
- Set `PIXELWRIGHT_TEST_ROOT` to a fresh, owned scratch directory outside the plugin repository.
- For offline startup tests (`test_runtime_startup.py`), download binary wheels once:
  ```bash
  python -m pip download --only-binary=:all: -r requirements.txt -d "$PIXELWRIGHT_TEST_ROOT/wheels"
  ```
  and set `PIXELWRIGHT_TEST_WHEELHOUSE` to that directory.

## Running Tests

Run from the plugin repository root using the prepared runtime Python with `-B`:

```bash
python -B -m unittest discover -s tests -v
```

Run a targeted test module:

```bash
python -B -m unittest discover -s tests -p test_verification.py -v
```

After changing any MCP tool signature or schema, regenerate `scripts/catalog.json` with the prepared runtime interpreter:

```bash
python -B scripts/build_catalog.py
```

The `test_current_catalog_equals_live_sdk` test verifies exact parity between `scripts/catalog.json` and the live MCP SDK.

## Profile & Cleanup Guarantees

- Real Aseprite tests snapshot personal Aseprite profile contents and metadata (`APPDATA`/`LOCALAPPDATA`) before the first Aseprite invocation and assert zero content or non-read-atime modifications afterward.
- Tests never write into the plugin installation, never modify `~/.gemini/config/config.json`, and clean up temporary cases automatically.
