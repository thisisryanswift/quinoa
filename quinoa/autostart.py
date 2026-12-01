"""XDG autostart desktop entry management for launching Quinoa minimized on login."""

from __future__ import annotations

import logging
import os
import shlex
import shutil
import sys
from collections.abc import Mapping
from pathlib import Path

logger = logging.getLogger("quinoa")

AUTOSTART_DESKTOP_FILENAME = "quinoa.desktop"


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


def _default_exec_command() -> str:
    """Resolve the default command used in the autostart desktop entry."""
    quinoa_bin = shutil.which("quinoa")
    if quinoa_bin:
        return shlex.quote(quinoa_bin)
    return f"{shlex.quote(sys.executable)} -m quinoa.main"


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
