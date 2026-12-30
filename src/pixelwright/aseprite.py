"""Fixed Aseprite subprocess boundary; never executes caller-provided code."""

import os
import platform
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from .contracts import PixelwrightError
from .process import OwnedProcessGroup
from .storage import PLUGIN_ROOT, Asset, atomic_json, file_hash, native_absolute, read_json

SCRIPTS = {"doctor", "render", "inspect", "atlas"}
_VDF_PATH_RE = re.compile(r'"path"\s+"([^"]+)"')


def _steam_library_roots_windows() -> list[Path]:
    steam_roots: list[Path] = []
    try:
        import winreg
        for hive, subkey, value_name in (
            (winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam", "SteamPath"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Valve\Steam", "InstallPath"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Valve\Steam", "InstallPath"),
        ):
            try:
                with winreg.OpenKey(hive, subkey) as key:
                    val, _ = winreg.QueryValueEx(key, value_name)
                    if isinstance(val, str) and val.strip():
                        steam_roots.append(Path(val.strip()))
            except OSError:
                continue
    except ImportError:
        pass
    for fallback in (
        Path("C:/Program Files (x86)/Steam"),
        Path("C:/Program Files/Steam"),
        Path("D:/Steam"),
        Path("D:/Game/Steam"),
        Path("E:/Steam"),
    ):
        steam_roots.append(fallback)

    libraries: list[Path] = []
    seen: set[str] = set()
    for root in steam_roots:
        if not root.is_dir():
            continue
        for candidate in [root]:
            key = os.path.normcase(str(candidate.resolve()))
            if key not in seen:
                seen.add(key)
                libraries.append(candidate.resolve())
        vdf = root / "steamapps" / "libraryfolders.vdf"
        if vdf.is_file():
            try:
                text = vdf.read_text(encoding="utf-8", errors="ignore")
                for match in _VDF_PATH_RE.finditer(text):
                    lib = Path(match.group(1).replace("\\\\", "\\"))
                    if lib.is_dir():
                        key = os.path.normcase(str(lib.resolve()))
                        if key not in seen:
                            seen.add(key)
                            libraries.append(lib.resolve())
            except OSError:
                continue
    return libraries


def _detect_standard_aseprite() -> Path | None:
    """只读检查常见操作系统/Steam 标准安装位置；绝不启动 Aseprite 进程。"""
    candidates: list[Path] = []
    if os.name == "nt":
        for lib in _steam_library_roots_windows():
            candidates.append(lib / "steamapps" / "common" / "Aseprite" / "Aseprite.exe")
        candidates.append(Path("C:/Program Files/Aseprite/Aseprite.exe"))
        candidates.append(Path("C:/Program Files (x86)/Aseprite/Aseprite.exe"))
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            candidates.append(Path(local_app) / "Aseprite" / "Aseprite.exe")
    elif sys.platform == "darwin":
        candidates.append(Path("/Applications/Aseprite.app/Contents/MacOS/aseprite"))
        candidates.append(Path.home() / "Library/Application Support/Steam/steamapps/common/Aseprite/Aseprite.app/Contents/MacOS/aseprite")
    else:
        candidates.extend([
            Path.home() / ".local/share/Steam/steamapps/common/Aseprite/aseprite",
            Path.home() / ".steam/steam/steamapps/common/Aseprite/aseprite",
            Path("/usr/bin/aseprite"),
            Path("/usr/local/bin/aseprite"),
        ])
    for candidate in candidates:
        try:
            if candidate.is_file():
                return candidate.resolve()
        except OSError:
            continue
    return None


def executable_info(aseprite_path: str | None = None) -> tuple[Path, str]:
    """解析 Aseprite 可执行文件路径及来源；显式路径或已设 ASEPRITE_BIN 无效时立即失败，绝不静默回退。"""
    if aseprite_path is not None:
        if not isinstance(aseprite_path, str) or not aseprite_path.strip():
            raise PixelwrightError("path_error", "aseprite_path must be a nonempty native absolute path.")
        path = native_absolute(aseprite_path, "aseprite_path")
        if not path.is_file():
            raise PixelwrightError("tool_error", f"Aseprite executable file is missing: {path}")
        return path, "explicit"

    env_bin = os.environ.get("ASEPRITE_BIN")
    if env_bin is not None and env_bin.strip():
        path = Path(env_bin.strip()).expanduser().resolve()
        if not path.is_file():
            raise PixelwrightError("tool_error", f"Aseprite executable file from ASEPRITE_BIN is missing: {path}")
        return path, "env"

    from_path = shutil.which("aseprite") or shutil.which("Aseprite.exe")
    if from_path:
        path = Path(from_path).resolve()
        if path.is_file():
            return path, "path"

    disable_auto = (os.environ.get("PIXELWRIGHT_DISABLE_AUTO_DETECT") or "").strip().lower()
    if disable_auto not in {"1", "true", "yes"}:
        detected = _detect_standard_aseprite()
        if detected is not None:
            return detected, "auto_detected"

    raise PixelwrightError(
        "tool_error",
        "Aseprite is missing. Supply aseprite_path to doctor/create_asset, set ASEPRITE_BIN, or add Aseprite to PATH. No substitute renderer is used.",
    )


def executable(aseprite_path: str | None = None) -> Path:
    return executable_info(aseprite_path)[0]


def _run(argv: list[str], cwd: Path, environment: dict, timeout: int = 60) -> dict:
    options = {"cwd": cwd, "env": environment, "stdin": subprocess.DEVNULL,
               "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "text": True,
               "encoding": "utf-8", "errors": "replace", "shell": False}
    if os.name == "nt":
        # CREATE_SUSPENDED：应用代码只能在加入所属 Job 后执行。
        options["creationflags"] = subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP | 0x00000004
    else:
        options["start_new_session"] = True
    started = time.monotonic()
    group = OwnedProcessGroup()
    try:
        process = subprocess.Popen(argv, **options)
    except OSError as exc:
        group.close()
        raise PixelwrightError("tool_error", f"Cannot start Aseprite: {exc}") from exc
    try:
        group.attach(process)
        stdout, stderr = process.communicate(timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        group.close()
        if process.poll() is None:
            process.kill()
        stdout, stderr = process.communicate()
        raise PixelwrightError("tool_error", f"Aseprite timed out after {timeout}s; owned PID {process.pid} was stopped.",
                               {"pid": process.pid, "returncode": process.returncode, "stderr": stderr[-2048:]}) from exc
    except BaseException:
        group.close()
        if process.poll() is None:
            process.kill()
        process.communicate()
        raise
    finally:
        group.close()
    if process.returncode != 0:
        raise PixelwrightError("tool_error", f"Aseprite exited with code {process.returncode}.",
                               {"pid": process.pid, "stdout": stdout[-2048:], "stderr": stderr[-2048:]})
    return {"pid": process.pid, "returncode": process.returncode, "elapsed_seconds": round(time.monotonic() - started, 3),
            "stdout": stdout[-2048:], "stderr": stderr[-2048:]}


def dependency_status(aseprite_path: str | None = None, *, bound_asset: bool = False) -> dict:
    binary, source = executable_info(aseprite_path)
    if bound_asset and aseprite_path is not None:
        source = "asset_binding"
    # Aseprite 连 --version 都会初始化崩溃数据库；无素材目录时不启动进程。
    from importlib.metadata import version
    return {"executable": str(binary), "executable_source": source, "aseprite_version": None,
            "python": platform.python_version(), "python_executable": sys.executable,
            "runtime_dir": str(Path(sys.prefix).resolve()),
            "mcp": version("mcp"), "pillow": version("Pillow"),
            "profile_verified": False, "profile_check": "Pass asset_path to doctor to verify actual app.fs.userConfigPath."}


def execute(asset: Asset, action: str, payload: dict, job_name: str) -> dict:
    if action not in SCRIPTS or not job_name.replace("-", "").isalnum():
        raise PixelwrightError("tool_error", "Only fixed packaged Aseprite actions are supported.")
    job = asset.path(f".work/{job_name}")
    if job.exists():
        for child in job.rglob("*"):
            asset.path(str(child.relative_to(asset.root)))
        shutil.rmtree(job)
    job.mkdir(parents=True)
    profile = asset.path(f".work/{job_name}/profile")
    cache = asset.path(f".work/{job_name}/cache")
    temporary = asset.path(f".work/{job_name}/tmp")
    appdata = asset.path(f".work/{job_name}/appdata")
    localappdata = asset.path(f".work/{job_name}/localappdata")
    for directory in (profile, cache, temporary, appdata, localappdata):
        directory.mkdir()
    binary = executable(asset.marker.get("aseprite_path"))
    environment = os.environ.copy()
    environment.update({"ASEPRITE_USER_FOLDER": str(profile), "XDG_CACHE_HOME": str(cache),
                        "XDG_CONFIG_HOME": str(profile), "APPDATA": str(appdata), "LOCALAPPDATA": str(localappdata),
                        "TEMP": str(temporary), "TMP": str(temporary), "TMPDIR": str(temporary)})
    request = {**payload, "job": str(job), "profile": str(profile)}
    atomic_json(job / "input.json", request)
    script = PLUGIN_ROOT / "lua" / f"{action}.lua"
    command = [str(binary), "--batch", "--script-param", f"input={job / 'input.json'}",
               "--script-param", f"library={PLUGIN_ROOT / 'lua' / 'runtime.lua'}", "--script", str(script)]
    try:
        process = _run(command, job, environment)
        result = read_json(job / "result.json")
        actual_profile = Path(result.get("user_config_path", "")).resolve()
        if actual_profile != profile:
            raise PixelwrightError("tool_error", "Aseprite did not honor the task-local user configuration directory.",
                                   {"expected": str(profile), "actual": str(actual_profile)})
        if result.get("ok") is not True:
            raise PixelwrightError("tool_error", "Aseprite script did not report success.", result)
        result["process"] = process
        result["executable"] = str(binary)
        result["script_hash"] = file_hash(script)
        return result
    except Exception:
        # 失败进程已退出；仅清理该素材内本次作业的候选与配置。
        for child in job.rglob("*"):
            asset.path(str(child.relative_to(asset.root)))
        shutil.rmtree(job)
        raise


def remove_job(asset: Asset, job_name: str) -> None:
    job = asset.path(f".work/{job_name}")
    if job.exists():
        for child in job.rglob("*"):
            asset.path(str(child.relative_to(asset.root)))
        shutil.rmtree(job)
