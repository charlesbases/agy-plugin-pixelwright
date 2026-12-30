"""Prepare the isolated Pixelwright runtime venv with only the Python standard library."""

import errno
import json
import os
import subprocess
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from threading import Event

from .errors import PixelwrightError
from .process import owned_subprocess

PLUGIN_ROOT = Path(__file__).resolve().parents[2]
REQUIREMENTS = PLUGIN_ROOT / "requirements.txt"
LOCK = ".pixelwright-setup.lock"
CREATING = ".pixelwright-creating"
PYTHON_FLAGS = ["-I", "-B", "-X", "utf8"]


def _plugin_roots() -> list[Path]:
    roots = [PLUGIN_ROOT]
    env_root = (os.environ.get("PLUGIN_ROOT") or "").strip()
    if env_root:
        candidate = Path(env_root)
        if candidate.is_absolute():
            resolved = candidate.resolve()
            if resolved not in roots:
                roots.append(resolved)
    return roots


def resolve_runtime_dir(runtime_dir: str | None = None) -> tuple[Path, str]:
    """解析独立运行时虚拟环境目录：优先显式参数 / 环境变量，默认 AGY PLUGIN_DATA/venv。"""
    if runtime_dir is not None:
        raw, scope = runtime_dir.strip(), "explicit_runtime"
    elif (os.environ.get("PIXELWRIGHT_RUNTIME_DIR") or "").strip():
        raw, scope = os.environ["PIXELWRIGHT_RUNTIME_DIR"].strip(), "custom_runtime"
    elif (os.environ.get("PLUGIN_DATA") or "").strip():
        plugin_data = Path(os.environ["PLUGIN_DATA"].strip())
        if not plugin_data.is_absolute():
            raise PixelwrightError("path_error", "PLUGIN_DATA must be a native absolute path.")
        raw, scope = str(plugin_data / "venv"), "plugin_data"
    else:
        raise PixelwrightError(
            "environment_error",
            "PLUGIN_DATA or PIXELWRIGHT_RUNTIME_DIR must be set to prepare the Pixelwright runtime environment.",
        )

    candidate = Path(raw)
    if not raw or not candidate.is_absolute():
        raise PixelwrightError("path_error", "Runtime environment directory must be a native absolute path.")
    parent = candidate.parent
    if candidate == parent:
        raise PixelwrightError("path_error", f"Refusing to use filesystem root as runtime directory: {candidate}")
    for root in _plugin_roots():
        if candidate.resolve().is_relative_to(root):
            raise PixelwrightError("path_error", f"Runtime environment must not reside inside the plugin installation: {candidate}")
    return candidate, scope


def _local(path: Path, root: Path) -> Path:
    if not path.resolve().is_relative_to(root):
        raise PixelwrightError("path_error", f"Runtime path resolves outside {root}: {path}")
    return path


@contextmanager
def _setup_lock(directory: Path, cancelled: Event | None):
    # 锁文件保留在运行时目录中。进程退出时由系统释放锁；删除锁文件会让并发等待者锁住不同 inode。
    with _local(directory / LOCK, directory).open("a+b") as lock:
        deadline = time.monotonic() + 180
        while True:
            check_cancelled(cancelled)
            try:
                if os.name == "nt":
                    import msvcrt
                    lock.seek(0)
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                if time.monotonic() >= deadline:
                    raise PixelwrightError("environment_busy", f"Another runtime setup is still running in {directory}. Retry the call.") from exc
                time.sleep(0.1)
            else:
                break
        yield


def check_cancelled(cancelled: Event | None) -> None:
    if cancelled is not None and cancelled.is_set():
        raise PixelwrightError("request_cancelled", "Runtime setup was cancelled.")


def _python(python: Path, args: list[str], *, cwd: Path, cancelled: Event | None, capture: bool = False) -> str:
    check_cancelled(cancelled)
    env = os.environ.copy()
    # 保留索引、代理和离线镜像设置；安装位置由已校验的解释器决定。
    for name in ("PIP_PYTHON", "PIP_TARGET", "PIP_PREFIX", "PIP_ROOT", "PIP_USER", "PYTHONPATH", "PYTHONHOME"):
        env.pop(name, None)
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    env["PIP_NO_CACHE_DIR"] = "1"
    env["PIP_NO_INPUT"] = "1"
    env["PYTHONUTF8"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    with owned_subprocess([str(python), *PYTHON_FLAGS, *args], cwd=cwd, env=env,
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE if capture else sys.stderr,
                          stderr=sys.stderr, text=True, encoding="utf-8") as child:
        deadline = time.monotonic() + 240
        while True:
            check_cancelled(cancelled)
            left = deadline - time.monotonic()
            if left <= 0:
                raise PixelwrightError("environment_error", f"Python runtime setup timed out in {cwd}. Retry after checking the package index.")
            try:
                output, _ = child.communicate(timeout=min(left, 0.25) if cancelled is not None else left)
                break
            except subprocess.TimeoutExpired:
                continue
        if child.returncode:
            raise PixelwrightError("environment_error", f"Python runtime setup failed in {cwd} (exit {child.returncode}). See stderr and retry.")
        return output or ""


# 由目标解释器自行确认虚拟环境归属和包版本；POSIX 标准 venv 解释器可以是符号链接。
_PROBE = """
import importlib.metadata as md, importlib.util, json, sys, sysconfig
from pathlib import Path
directory = Path(sys.argv[1])
if sys.version_info < (3, 11) or sys.prefix == sys.base_prefix or Path(sys.prefix).resolve() != directory:
    sys.exit("Expected an isolated Python 3.11+ interpreter in " + str(directory))
for key in ("purelib", "platlib", "scripts", "data"):
    if not Path(sysconfig.get_path(key)).resolve().is_relative_to(directory):
        sys.exit("Python package destination resolves outside " + str(directory))
def installed(name):
    try:
        dist = md.distribution(name)
        return dist.version if Path(dist.locate_file("")).resolve().is_relative_to(directory) else None
    except md.PackageNotFoundError:
        return None
try:
    from mcp.server.mcpserver import MCPServer
    from PIL import Image
    usable = True
except (ImportError, OSError):
    usable = False
print(json.dumps({"versions": {name: installed(name) for name in sys.argv[2:]},
                  "has_pip": importlib.util.find_spec("pip") is not None, "usable": usable}))
"""


def prepare_runtime(runtime_dir: str | None = None, cancelled: Event | None = None) -> tuple[Path, str]:
    check_cancelled(cancelled)
    candidate, scope = resolve_runtime_dir(runtime_dir)
    candidate.parent.mkdir(parents=True, exist_ok=True)
    expected = candidate.parent.resolve() / candidate.name
    if candidate.is_symlink() or (candidate.exists() and candidate.resolve() != expected):
        raise PixelwrightError("path_error", f"Runtime directory must not be a symlink or mount redirect: {candidate}")
    directory = expected
    directory.mkdir(exist_ok=True)
    config = _local(directory / "pyvenv.cfg", directory)
    marker = _local(directory / CREATING, directory)
    executable_dir = _local(directory / ("Scripts" if os.name == "nt" else "bin"), directory)
    python = executable_dir / ("python.exe" if os.name == "nt" else "python")
    if any(entry.name != LOCK for entry in directory.iterdir()) and not (config.is_file() or marker.is_file()):
        raise PixelwrightError("environment_error", f"Existing {directory} is not a Python venv. Its contents were preserved.")
    pins = dict(line.split("==", 1) for line in REQUIREMENTS.read_text(encoding="utf-8").splitlines()
                if line.strip() and not line.lstrip().startswith("#"))
    with _setup_lock(directory, cancelled):
        if marker.exists() or not config.is_file():
            if not marker.exists() and any(entry.name != LOCK for entry in directory.iterdir()):
                raise PixelwrightError("environment_error", f"Existing {directory} is not a Python venv. Its contents were preserved.")
            marker.touch(exist_ok=True)
            _python(Path(sys.executable), ["-m", "venv", str(directory)], cwd=directory.parent, cancelled=cancelled)
            marker.unlink()
        if not python.is_file():
            raise PixelwrightError("environment_error", f"The existing virtual environment has no interpreter: {python}")
        settings = dict(tuple(part.strip().lower() for part in line.split("=", 1))
                        for line in config.read_text(encoding="utf-8").splitlines() if "=" in line)
        if settings.get("include-system-site-packages") != "false":
            raise PixelwrightError("environment_error", f"Use an isolated venv with include-system-site-packages = false: {directory}")
        probe = ["-c", _PROBE, str(directory), *pins]
        current = json.loads(_python(python, probe, cwd=directory.parent, capture=True, cancelled=cancelled))
        if current["versions"] == pins and current["usable"]:
            return python, scope
        if not current["has_pip"]:
            _python(python, ["-m", "ensurepip"], cwd=directory.parent, cancelled=cancelled)
        # CLI --python 优先级高于 pip.ini / pip.conf 中的解释器设置。
        pip = ["-m", "pip", "--python", str(python)]
        listing = _python(python, [*pip, "config", "list"], cwd=directory.parent, cancelled=cancelled, capture=True)
        settings = dict(line.split("=", 1) for line in listing.splitlines() if "=" in line)
        if ":env:.no-input" not in settings:
            raise PixelwrightError("environment_error", "Cannot verify pip's install destination. Check pip config list output.")
        for section in ("global", "install"):
            for option in ("target", "prefix", "root"):
                key = f"{section}.{option}"
                if settings.get(key, "''") not in ("''", '""'):
                    raise PixelwrightError("environment_error", f"Remove the {key} installation redirect from pip configuration to use {directory}.")
        install = [*pip, "install", "--require-virtualenv", "--no-user"]
        if current["versions"] == pins:
            install.append("--force-reinstall")
        _python(python, [*install, "-r", str(REQUIREMENTS)], cwd=directory.parent, cancelled=cancelled)
        current = json.loads(_python(python, probe, cwd=directory.parent, capture=True, cancelled=cancelled))
        if current["versions"] != pins or not current["usable"]:
            raise PixelwrightError("environment_error", f"The runtime environment could not load the packages in {REQUIREMENTS}.")
    return python, scope
