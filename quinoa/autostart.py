"""XDG autostart desktop entry management for launching Quinoa minimized on login."""

from __future__ import annotations

import logging
import os
import shlex
import shutil
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

logger = logging.getLogger("quinoa")

AUTOSTART_DESKTOP_FILENAME = "quinoa.desktop"
_DEFAULT_STANDARD_BIN_DIRS: tuple[str, ...] = ("/usr/local/bin", "/usr/bin")


def get_autostart_path(
    *,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> Path:
    """Return the XDG autostart desktop entry path for Quinoa.

    Uses ``$XDG_CONFIG_HOME/autostart/quinoa.desktop`` when ``XDG_CONFIG_HOME``
    is set and non-empty, otherwise ``~/.config/autostart/quinoa.desktop``.
    """
    resolved_env = env if env is not None else os.environ
    xdg_config_home = resolved_env.get("XDG_CONFIG_HOME", "").strip()
    if xdg_config_home:
        config_root = Path(xdg_config_home)
    else:
        base_home = home if home is not None else Path.home()
        config_root = base_home / ".config"
    return config_root / "autostart" / AUTOSTART_DESKTOP_FILENAME


def _is_transient_venv_path(candidate: Path, *, env: Mapping[str, str]) -> bool:
    """Return True if ``candidate`` lives inside a virtual environment or ephemeral worktree."""
    virtual_env = env.get("VIRTUAL_ENV", "").strip()
    if virtual_env:
        try:
            candidate.resolve().relative_to(Path(virtual_env).resolve())
            return True
        except ValueError:
            pass
    lower_parts = {part.lower() for part in candidate.parts}
    return bool(lower_parts & {".venv", "venv", "worktrees"})


def _is_executable_file(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def resolve_exec_command(
    *,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    executable: str | None = None,
    standard_bin_dirs: Sequence[str] | None = None,
) -> str:
    """Resolve the autostart ``Exec`` command, preferring a stable installed ``quinoa`` binary.

    Search order:
    1. Non-venv ``quinoa`` executable on ``PATH`` (e.g. ``~/.local/bin/quinoa``, ``/usr/bin/quinoa``).
    2. Standard user/system bin directories (``~/.local/bin``, ``/usr/local/bin``, ``/usr/bin``).
    3. Any ``quinoa`` executable on ``PATH`` (including inside the active venv).
    4. Fallback to ``<executable> -m quinoa.main``.
    """
    resolved_env = env if env is not None else os.environ
    base_home = home if home is not None else Path.home()
    path_entries = [p for p in resolved_env.get("PATH", "").split(os.pathsep) if p]

    venv_quinoa: Path | None = None
    for entry in path_entries:
        candidate = Path(entry) / "quinoa"
        if not _is_executable_file(candidate):
            continue
        if not _is_transient_venv_path(candidate, env=resolved_env):
            return shlex.quote(str(candidate))
        if venv_quinoa is None:
            venv_quinoa = candidate

    fallback_dirs: list[Path] = [base_home / ".local" / "bin"]
    bin_dirs = standard_bin_dirs if standard_bin_dirs is not None else _DEFAULT_STANDARD_BIN_DIRS
    fallback_dirs.extend(Path(d) for d in bin_dirs)
    for directory in fallback_dirs:
        candidate = directory / "quinoa"
        if _is_executable_file(candidate) and not _is_transient_venv_path(
            candidate, env=resolved_env
        ):
            return shlex.quote(str(candidate))

    if venv_quinoa is not None:
        return shlex.quote(str(venv_quinoa))

    if env is None:
        quinoa_bin = shutil.which("quinoa")
        if quinoa_bin:
            return shlex.quote(quinoa_bin)

    resolved_executable = executable if executable is not None else sys.executable
    return f"{shlex.quote(resolved_executable)} -m quinoa.main"


def _default_exec_command() -> str:
    """Resolve the default command used in the autostart desktop entry."""
    return resolve_exec_command()


def build_desktop_entry(exec_command: str | None = None) -> str:
    """Build the FreeDesktop autostart ``.desktop`` entry contents."""
    cmd = (exec_command or _default_exec_command()).strip()
    if "--minimized" not in cmd.split():
        cmd = f"{cmd} --minimized"
    return (
        "[Desktop Entry]\n"
        "Type=Application\n"
        "Name=Quinoa\n"
        "Comment=Meeting recording, transcription, and note-taking\n"
        f"Exec={cmd}\n"
        "Icon=quinoa\n"
        "Terminal=false\n"
        "Categories=AudioVideo;Office;\n"
        "X-GNOME-Autostart-enabled=true\n"
    )


def is_autostart_enabled(
    *,
    path: Path | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
) -> bool:
    """Return True if the Quinoa XDG autostart desktop entry is present and enabled."""
    target = path if path is not None else get_autostart_path(env=env, home=home)
    if not target.is_file():
        return False
    try:
        lines = target.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        logger.warning("Failed to read autostart entry %s: %s", target, exc)
        return False

    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        val = value.strip().lower()
        if key == "Hidden" and val == "true":
            return False
        if key == "X-GNOME-Autostart-enabled" and val == "false":
            return False
    return True


def set_autostart_enabled(
    enabled: bool,
    *,
    path: Path | None = None,
    env: Mapping[str, str] | None = None,
    home: Path | None = None,
    exec_command: str | None = None,
) -> Path:
    """Create or remove the Quinoa XDG autostart desktop entry."""
    target = path if path is not None else get_autostart_path(env=env, home=home)
    if enabled:
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(build_desktop_entry(exec_command=exec_command), encoding="utf-8")
        logger.info("Enabled autostart entry at %s", target)
    else:
        target.unlink(missing_ok=True)
        logger.info("Disabled autostart entry at %s", target)
    return target
