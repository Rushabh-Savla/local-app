"""Portable workstation settings; usable before GUI dependencies are installed."""

import os
import shutil
from pathlib import Path

EDITOR_VERSION = "4.3.4"


def load_environment(project_root=None):
    """Read machine settings without executing shell code or unescaping Windows paths."""
    root = Path(project_root) if project_root else Path(__file__).resolve().parent.parent
    settings = {}
    for candidate in (root / ".env", Path.cwd() / ".env"):
        if not candidate.is_file():
            continue
        for line in candidate.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key, value = key.strip(), value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            else:
                value = value.split(" #", 1)[0].split("\t#", 1)[0].strip()
            if key:
                settings[key] = os.path.expanduser(os.path.expandvars(value)).strip()
                os.environ[key] = settings[key]
        break
    return settings


def find_editor(configured="xanylabeling"):
    """An explicit path must resolve; never silently substitute another installation."""
    configured = os.path.expanduser(os.path.expandvars(configured.strip().strip('\"\'')))
    found = shutil.which(configured)
    if found:
        return found
    if configured not in {"", "xanylabeling", "xanylabeling.exe"}:
        return None
    for name in ("xanylabeling-4.3.4", "xanylabeling-venv-new"):
        for relative in ("bin/xanylabeling", "Scripts/xanylabeling.exe"):
            found = shutil.which(str(Path.home() / name / relative))
            if found:
                return found
    return None


def editor_environment(executable):
    env = os.environ.copy()
    env.setdefault("QT_OPENGL", "software")
    if executable:
        env["PATH"] = str(Path(executable).parent) + os.pathsep + env.get("PATH", "")
    # Native Qt defaults select Windows/cocoa/xcb/Wayland for the actual session.
    # The override is intended for a workstation with a known Qt display issue.
    platform = env.get("XANYLABELING_QT_PLATFORM", "").strip()
    if platform:
        env["QT_QPA_PLATFORM"] = platform
    return env
