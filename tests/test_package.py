"""AGY 原生插件清单、MCP 配置、子代理、技能结构与 install-local.py 组件测试。"""

import importlib.metadata
import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path

from support import PLUGIN, scratch_case

ALLOWED_MANIFEST_KEYS = {
    "$schema", "name", "displayName", "description", "version", "disabled", "logo",
    "suggestedPrompts", "skills", "author", "homepage", "repository", "license", "keywords", "extensions",
}


def parse_frontmatter(markdown_path: Path) -> dict[str, str]:
    text = markdown_path.read_text(encoding="utf-8")
    match = re.match(r"^---\n(.*?)\n---\n", text, flags=re.DOTALL)
    if not match:
        raise AssertionError(f"Missing YAML frontmatter: {markdown_path}")
    fields = {}
    current_key = None
    for line in match.group(1).splitlines():
        if re.match(r"^[A-Za-z0-9_-]+:", line):
            key, val = line.split(":", 1)
            fields[key.strip()] = val.strip()
            current_key = key.strip()
        elif current_key and line.startswith("  "):
            fields[current_key] = (fields[current_key] + " " + line.strip()).strip()
    return fields


class PackageTests(unittest.TestCase):
    def test_agy_plugin_manifest_and_mcp_config(self):
        manifest = json.loads((PLUGIN / "plugin.json").read_text(encoding="utf-8"))
        self.assertEqual(set(manifest) - ALLOWED_MANIFEST_KEYS, set())
        self.assertEqual(manifest["$schema"], "https://antigravity.google/schemas/v1/plugin.json")
        self.assertRegex(manifest["name"], r"^[a-z0-9]+(-[a-z0-9]+)*$")
        self.assertEqual(manifest["name"], "pixelwright")
        self.assertTrue((PLUGIN / manifest["logo"]).is_file())
        self.assertLessEqual(len(manifest["suggestedPrompts"]), 3)
        self.assertTrue(manifest["repository"].startswith("https://"))
        self.assertTrue(manifest["homepage"].startswith("https://"))
        self.assertFalse((PLUGIN / "mcp.json").exists(), "Native AGY plugins must use mcp_config.json, not mcp.json.")
        self.assertFalse((PLUGIN / "hooks.json").exists(), "Domain plugin should not ship always-on hooks.")
        self.assertFalse((PLUGIN / "rules").exists(), "Domain plugin should not ship always-on rules.")

        mcp_config = json.loads((PLUGIN / "mcp_config.json").read_text(encoding="utf-8"))
        server = mcp_config["mcpServers"]["aseprite"]
        self.assertNotIn("type", server)
        self.assertEqual(server["command"], "python")
        self.assertEqual(server["args"][0], "-B")
        self.assertTrue((PLUGIN / server["args"][1].replace("${PLUGIN_ROOT}/", "")).is_file())
        self.assertNotIn("PLUGIN_ROOT", server.get("env", {}))
        self.assertNotIn("PLUGIN_DATA", server.get("env", {}))
        self.assertNotIn("variables", server)

    def test_skills_agents_links_and_portability(self):
        skill_dir = PLUGIN / "skills/pixelwright"
        skill_fm = parse_frontmatter(skill_dir / "SKILL.md")
        self.assertEqual(skill_fm["name"], skill_dir.name)
        self.assertTrue(skill_fm["description"])

        expected_agents = {"pixelwright-implementer", "pixelwright-reviewer"}
        found_agents = set()
        for agent_file in (PLUGIN / "agents").glob("*.md"):
            fm = parse_frontmatter(agent_file)
            self.assertEqual(fm["name"], agent_file.stem)
            self.assertEqual(fm.get("subagent"), "true")
            self.assertEqual(fm.get("mainAgent"), "false")
            self.assertEqual(fm.get("inheritMcp"), "true")
            found_agents.add(fm["name"])
        self.assertEqual(found_agents, expected_agents)

        for markdown in [*(PLUGIN / "skills").rglob("*.md"), *(PLUGIN / "agents").rglob("*.md"), PLUGIN / "README.md"]:
            for destination in re.findall(r"\]\(([^)]+)\)", markdown.read_text(encoding="utf-8")):
                if "://" not in destination and not destination.startswith("#"):
                    self.assertTrue((markdown.parent / destination.split("#")[0]).is_file(), f"Broken link in {markdown}: {destination}")

        drive_path = re.compile(r"(?<![A-Za-z])[A-Za-z]:/")
        checked_paths = [
            PLUGIN / "plugin.json",
            PLUGIN / "mcp_config.json",
            PLUGIN / "README.md",
            *(PLUGIN / "skills").rglob("*.md"),
            *(PLUGIN / "agents").rglob("*.md"),
            *(PLUGIN / "lua").rglob("*.lua"),
            *(PLUGIN / "scripts").rglob("*.py"),
        ]
        # aseprite.py 合法包含 Windows 标准安装路径探测字面量；其余文件不得含盘符路径。
        checked_paths.extend(p for p in (PLUGIN / "src").rglob("*.py") if p.name != "aseprite.py")
        for path in checked_paths:
            text = path.read_text(encoding="utf-8")
            self.assertIsNone(drive_path.search(text.replace("\\", "/")), f"Unexpected drive path in {path}")

        self.assertEqual(list(PLUGIN.rglob("*.pyc")), [])
        self.assertEqual(list(PLUGIN.rglob("__pycache__")), [])
        self.assertEqual(importlib.metadata.version("mcp"), "2.3.0")
        self.assertEqual(importlib.metadata.version("Pillow"), "13.0.0")

    def test_install_local_isolated_install_sync_and_conflict(self):
        with scratch_case("install-local") as folder:
            config_root = Path(folder) / "gemini-config"
            cmd = [sys.executable, "-B", str(PLUGIN / "install-local.py"), "--gemini-config-root", str(config_root)]
            first = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=20)
            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertIn("Plugin ID: pixelwright", first.stdout)
            self.assertIn("(installed)", first.stdout)
            self.assertFalse((config_root / "config.json").exists(), "install-local.py must never touch config.json.")

            installed = config_root / "plugins" / "pixelwright"
            self.assertTrue((installed / "plugin.json").is_file())
            self.assertTrue((installed / "mcp_config.json").is_file())
            self.assertTrue((installed / "skills/pixelwright/SKILL.md").is_file())
            self.assertTrue((installed / "agents/pixelwright-reviewer.md").is_file())
            if os.name == "nt":
                self.assertFalse((installed / "tests").exists(), "tests/ should be excluded from local plugin installation.")

            second = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=20)
            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertTrue("(synced)" in second.stdout or "(already linked)" in second.stdout, second.stdout)

            # 冲突目录必须原子拒绝，不破坏已有内容。
            conflict_root = Path(folder) / "conflict-config"
            conflict_dir = conflict_root / "plugins" / "pixelwright" / "skills"
            conflict_dir.mkdir(parents=True)
            sentinel = conflict_dir / "keep.txt"
            sentinel.write_text("user-data", encoding="utf-8")
            third = subprocess.run(
                [sys.executable, "-B", str(PLUGIN / "install-local.py"), "--gemini-config-root", str(conflict_root)],
                capture_output=True, text=True, encoding="utf-8", timeout=20,
            )
            self.assertNotEqual(third.returncode, 0)
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "user-data")
