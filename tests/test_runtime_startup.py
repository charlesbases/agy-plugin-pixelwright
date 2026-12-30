"""验证基于 ${PLUGIN_DATA}/venv 的零依赖启动代理、离线复用、跨多项目无污染与取消回收。"""

import asyncio
import concurrent.futures
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import asynccontextmanager
from pathlib import Path

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from support import PLUGIN, SCRATCH, config

SCRIPTS = PLUGIN / "scripts"
sys.path.insert(0, str(SCRIPTS))
from build_catalog import collect
from launch import sdk_handshake
from pixelwright.errors import PixelwrightError
from pixelwright.process import owned_subprocess

BASE = sys._base_executable
DECLARATION = json.loads((PLUGIN / "mcp_config.json").read_text(encoding="utf-8"))["mcpServers"]["aseprite"]
ENTRY = [arg.replace("${PLUGIN_ROOT}", str(PLUGIN)) for arg in DECLARATION["args"]]


def offline(wheel_dir: Path, plugin_data: Path | None = None):
    env = {k: v for k, v in os.environ.items() if k not in ("PLUGIN_DATA", "PIXELWRIGHT_RUNTIME_DIR")}
    env.update(
        PIP_NO_INDEX="1",
        PIP_FIND_LINKS=wheel_dir.resolve().as_uri(),
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONUTF8="1",
    )
    if plugin_data is not None:
        env["PLUGIN_DATA"] = str(plugin_data)
    return env


def wheels(test):
    value = os.environ.get("PIXELWRIGHT_TEST_WHEELHOUSE")
    if not value:
        test.skipTest("Set PIXELWRIGHT_TEST_WHEELHOUSE to the downloaded runtime wheels.")
    return Path(value)


def prepare(runtime_dir: Path, env: dict):
    return subprocess.run(
        [BASE, "-I", "-X", "utf8", *ENTRY, "--prepare-runtime", "--runtime-dir", str(runtime_dir)],
        cwd=PLUGIN, env=env, capture_output=True, text=True, encoding="utf-8", timeout=240,
    )


@asynccontextmanager
async def client_for(env, log):
    options = StdioServerParameters(command=BASE, args=["-I", "-X", "utf8", *ENTRY], env=env, cwd=PLUGIN)
    async with stdio_client(options, errlog=log) as streams, ClientSession(*streams, read_timeout_seconds=240) as client:
        yield client


class RuntimeStartupTests(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(parents=True, exist_ok=True)
        self.directory = tempfile.TemporaryDirectory(prefix="runtime-case-", dir=SCRATCH)
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name).resolve()
        self.plugin_data = self.root / "plugin-data"
        self.plugin_data.mkdir()

    def test_invalid_runtime_and_occupied_directory_preserve_files(self):
        # 拒绝落入插件源码目录。
        inside = PLUGIN / ".tmp-forbidden-venv"
        outcome = prepare(inside, offline(self.root))
        self.assertNotEqual(outcome.returncode, 0)
        self.assertFalse(inside.exists())

        # 已占用的非 venv 目录原样保留。
        occupied = self.plugin_data / "venv"
        occupied.mkdir()
        sentinel = occupied / "keep.txt"
        sentinel.write_bytes(b"existing data")
        outcome = prepare(occupied, offline(self.root))
        self.assertNotEqual(outcome.returncode, 0)
        self.assertIn("not a Python venv", outcome.stderr)
        self.assertEqual(list(occupied.iterdir()), [sentinel])
        self.assertEqual(sentinel.read_bytes(), b"existing data")

    def test_file_mirror_and_foreign_interpreter_cannot_redirect_installation(self):
        wheel_dir = wheels(self)
        runtime_dir = self.plugin_data / "venv"
        foreign = self.root / "unrelated-environment"
        subprocess.run([BASE, "-I", "-B", "-m", "venv", "--without-pip", str(foreign)], check=True)
        foreign_python = foreign / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        outside = self.root / "unrelated-target"
        ini = self.root / "pip.ini"
        env = {k: v for k, v in os.environ.items() if not k.startswith("PIP_") and k not in ("PLUGIN_DATA", "PIXELWRIGHT_RUNTIME_DIR")}
        env.update(PIP_CONFIG_FILE=str(ini), PIP_PYTHON=str(foreign_python), PIP_TARGET=str(outside))
        ini_base = (
            f"[global]\nno-index = true\nfind-links = {wheel_dir.resolve().as_uri()}\n"
            f"python = {foreign_python}\n[install]\nuser = true\n"
        )
        for option in ("target", "prefix", "root"):
            with self.subTest(option=option):
                ini.write_text(ini_base + f"{option} = {outside}\n", encoding="utf-8")
                failed = prepare(runtime_dir, env)
                self.assertNotEqual(failed.returncode, 0)
                self.assertIn("install." + option, failed.stderr)
                self.assertFalse(outside.exists())
        ini.write_text(ini_base, encoding="utf-8")
        outcome = prepare(runtime_dir, env)
        self.assertEqual(outcome.returncode, 0, outcome.stderr)
        self.assertIn(wheel_dir.resolve().as_uri(), outcome.stderr)
        self.assertEqual(Path(outcome.stdout.strip()).parent.parent, runtime_dir)
        self.assertFalse(outside.exists())
        self.assertFalse(list(foreign.rglob("*.dist-info")))

    def test_failed_download_then_concurrent_retry_and_offline_reuse(self):
        wheel_dir = wheels(self)
        runtime_dir = self.plugin_data / "venv"
        empty = self.root / "empty-index"
        empty.mkdir()
        failed = prepare(runtime_dir, offline(empty))
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("setup failed", failed.stderr)
        sentinel = runtime_dir / "my-existing-file"
        sentinel.write_bytes(b"preserve")
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(prepare, runtime_dir, offline(wheel_dir)) for _ in range(2)]
            results = [job.result() for job in jobs]
        for result in results:
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(Path(result.stdout.strip()).parent.parent, runtime_dir)
        self.assertEqual(sum("Successfully installed" in result.stderr for result in results), 1)
        reused = prepare(runtime_dir, offline(empty))
        self.assertEqual(reused.returncode, 0, reused.stderr)
        self.assertEqual(reused.stderr.strip(), "")
        self.assertEqual(sentinel.read_bytes(), b"preserve")

    def test_cancellation_during_setup_never_creates_asset_and_allows_retry(self):
        wheel_dir = wheels(self)
        outcome = asyncio.run(self._cancel_and_retry(wheel_dir))
        self.assertEqual(outcome, "awaiting_plan")

    def test_disconnect_during_setup_does_not_create_asset(self):
        asyncio.run(self._cancel_and_retry(wheels(self), disconnect=True))

    def test_cancellation_interrupts_a_stalled_sdk_handshake(self):
        stopped = threading.Event()
        ready = self.root / "received"
        slow_sdk = (
            "import sys,time; from pathlib import Path; sys.stdin.buffer.readline(); "
            "Path('received').touch(); time.sleep(8)"
        )
        with owned_subprocess([BASE, "-I", "-B", "-c", slow_sdk], cwd=self.root,
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as child:
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                reading = pool.submit(sdk_handshake, child, {"method": "initialize"}, stopped)
                deadline = time.monotonic() + 5
                while not ready.exists() and time.monotonic() < deadline:
                    time.sleep(0.01)
                stopped.set()
                self.assertTrue(ready.exists())
                with self.assertRaises(PixelwrightError) as failure:
                    reading.result(timeout=3)
                self.assertEqual(failure.exception.code, "request_cancelled")
                self.assertIsNone(child.poll())
        self.assertIsNotNone(child.poll())

    async def _cancel_and_retry(self, wheel_dir, disconnect=False):
        project = self.root / "project-cancel"
        project.mkdir()
        with (self.root / "cancel.log").open("wb") as log:
            proc = await asyncio.create_subprocess_exec(
                BASE, "-I", "-X", "utf8", *ENTRY, cwd=PLUGIN,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=log,
                env=offline(wheel_dir, self.plugin_data),
            )
            async def send(method, params, request_id=None):
                msg = {"jsonrpc": "2.0", "method": method, "params": params}
                if request_id is not None:
                    msg["id"] = request_id
                proc.stdin.write((json.dumps(msg) + "\n").encode())
                await proc.stdin.drain()

            async def response(request_id):
                data = json.loads(await asyncio.wait_for(proc.stdout.readline(), timeout=180))
                self.assertEqual(data["id"], request_id)
                return data

            try:
                await send("initialize", {"protocolVersion": "2025-11-25", "capabilities": {},
                                          "clientInfo": {"name": "setup-cancellation-test", "version": "1"}}, 1)
                await response(1)
                await send("notifications/initialized", {})
                args = {"project_root": str(project), "resource_dir": "art", "asset_name": "tile",
                        "planner_id": "startup-test", "config": config()}
                await send("tools/call", {"name": "create_asset", "arguments": args}, 2)
                async with asyncio.timeout(10):
                    while not (self.plugin_data / "venv").is_dir():
                        await asyncio.sleep(0.02)
                if disconnect:
                    proc.stdin.close()
                    cancelled = await asyncio.wait_for(response(2), timeout=10)
                    self.assertEqual(cancelled["error"]["code"], -32800)
                    await asyncio.wait_for(proc.wait(), 10)
                    self.assertEqual(proc.returncode, 0)
                    self.assertFalse((project / "art").exists())
                    return
                await send("notifications/cancelled", {"requestId": 2, "reason": "stop while installing"})
                cancelled = await response(2)
                self.assertEqual(cancelled["error"]["code"], -32800)
                self.assertFalse((project / "art").exists())
                await send("tools/call", {"name": "create_asset", "arguments": args}, 3)
                created = (await response(3))["result"]
                self.assertFalse(created.get("isError", False), created)
                self.assertFalse((project / ".venv").exists())
                return created["structuredContent"]["phase"]
            finally:
                proc.stdin.close()
                try:
                    await asyncio.wait_for(proc.wait(), 10)
                except TimeoutError:
                    proc.kill()
                    await proc.wait()

    def test_current_catalog_equals_live_sdk(self):
        self.assertEqual(json.loads((SCRIPTS / "catalog.json").read_text(encoding="utf-8")), asyncio.run(collect()))

    def test_cold_activation_in_plugin_data_serves_multiple_projects_without_project_venv(self):
        wheel_dir = wheels(self)
        asyncio.run(self._exercise_connection(wheel_dir))

    async def _exercise_connection(self, wheel_dir):
        mirror = self.root / "test-index"
        mirror.mkdir()
        env = offline(mirror, self.plugin_data)
        venv = self.plugin_data / "venv"
        binary = os.environ.get("ASEPRITE_BIN", sys.executable)
        project_a = self.root / "project-a"
        project_b = self.root / "project-b"
        project_a.mkdir()
        project_b.mkdir()
        with (self.root / "sdk.log").open("w", encoding="utf-8") as log:
            async with client_for(env, log) as client:
                await client.initialize()
                tools = await client.list_tools()
                self.assertEqual(len(tools.tools), 11)
                self.assertTrue((await client.read_resource("pixelwright://contract")).contents)
                self.assertFalse(venv.exists())
                # 缺少镜像源时返回明确错误并允许同一连接重试。
                failed = await client.call_tool("doctor", {"aseprite_path": binary})
                self.assertTrue(failed.is_error)
                self.assertEqual(failed.structured_content["error"]["code"], "environment_error")
                for wheel in wheel_dir.glob("*.whl"):
                    shutil.copyfile(wheel, mirror / wheel.name)
                result = await client.call_tool("doctor", {"aseprite_path": binary})
                self.assertFalse(result.is_error, result)
                self.assertEqual(Path(result.structured_content["python_executable"]).parent.parent, venv)
                self.assertEqual((result.structured_content["mcp"], result.structured_content["pillow"]), ("2.3.0", "13.0.0"))
                self.assertEqual((await client.list_tools()).tools, tools.tools)
                # 单连接跨多项目创建资产，且任何项目目录内都不生成 .venv。
                created_a = await client.call_tool("create_asset", {
                    "project_root": str(project_a), "resource_dir": "art/sprites",
                    "asset_name": "tile_a", "planner_id": "startup-test", "config": config(), "aseprite_path": binary,
                })
                created_b = await client.call_tool("create_asset", {
                    "project_root": str(project_b), "resource_dir": "assets/ui",
                    "asset_name": "tile_b", "planner_id": "startup-test", "config": config(), "aseprite_path": binary,
                })
                self.assertFalse(created_a.is_error, created_a)
                self.assertFalse(created_b.is_error, created_b)
            self.assertFalse((project_a / ".venv").exists())
            self.assertFalse((project_b / ".venv").exists())
            asset_a = project_a / "art/sprites/tile_a"
            asset_b = project_b / "assets/ui/tile_b"
            self.assertEqual(sorted(p.name for p in asset_a.iterdir()), [".pixelwright.json", "state.json"])
            self.assertEqual(sorted(p.name for p in asset_b.iterdir()), [".pixelwright.json", "state.json"])
            # 新连接使用离线环境秒级恢复并能读取两个项目的资产。
            async with client_for(offline(self.root, self.plugin_data), log) as client:
                await client.discover()
                self.assertEqual(len((await client.list_tools()).tools), 11)
                resumed_a = await client.call_tool("status", {"asset_path": str(asset_a)})
                resumed_b = await client.call_tool("status", {"asset_path": str(asset_b)})
                self.assertFalse(resumed_a.is_error, resumed_a)
                self.assertFalse(resumed_b.is_error, resumed_b)
                self.assertEqual(resumed_a.structured_content["phase"], "awaiting_plan")
                self.assertEqual(resumed_b.structured_content["phase"], "awaiting_plan")
                doc = await client.call_tool("doctor", {"aseprite_path": binary})
                self.assertEqual(Path(doc.structured_content["python_executable"]).parent.parent, venv)
