"""Run with the app's Python: python -m annotator_agent.doctor."""

import importlib.metadata
import json
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from urllib.parse import urlsplit

from annotator_agent.workstation import EDITOR_VERSION, find_editor, load_environment
from annotator_agent.xany_checkpoint import installed_editor_runner


def main():
    load_environment()
    errors = []

    def report(ok, label, detail):
        print(f"{'PASS' if ok else 'FAIL'} {label}: {detail}")
        if not ok:
            errors.append(label)

    print(f"Workstation: {platform.system()} | Python {platform.python_version()} | {sys.executable}")
    report(sys.version_info >= (3, 10), "Python", "3.12 recommended; desktop requires 3.10+")
    for package in ("httpx", "watchdog"):
        try:
            report(True, package, importlib.metadata.version(package))
        except importlib.metadata.PackageNotFoundError:
            report(False, package, "install requirements_agent.txt using this Python")
    try:
        import tkinter
        report(True, "Tkinter", f"Tk {tkinter.TkVersion}; opening a window still requires a desktop session")
    except ImportError:
        report(False, "Tkinter", "install Python's Tk support (Ubuntu: python3-tk)")
    try:
        parsed = urlsplit(os.getenv("SERVER_URL", ""))
        valid_url = parsed.scheme in {"http", "https"} and bool(parsed.hostname) and parsed.port != 0 and "<" not in parsed.netloc
    except ValueError:
        valid_url = False
    report(valid_url, "SERVER_URL", "configured; connectivity/login require a live check" if valid_url else "set http(s)://server:port in .env")

    root = Path(os.path.expandvars(os.path.expanduser(os.getenv("ROOT") or "~/nas_annotation_workspace")))
    ancestor = root
    while not ancestor.exists() and ancestor != ancestor.parent:
        ancestor = ancestor.parent
    report(root.is_absolute() and ancestor.is_dir() and os.access(ancestor, os.W_OK | os.X_OK),
           "Workspace", str(root) + " (must be local SSD/HDD)")
    try:
        free = shutil.disk_usage(ancestor).free
        report(free >= 2 * 1024**3, "Disk headroom", f"{free / 1024**3:.2f} GiB free; allow at least 2 GiB plus batch/model space")
    except OSError as exc:
        report(False, "Disk headroom", str(exc))
    mount = os.getenv("ANNOTATION_NAS_ROOT", "").strip()
    if mount:
        report(Path(mount).is_dir() and os.access(mount, os.R_OK | os.X_OK), "NAS label mount", mount)
    else:
        print("INFO NAS label mount: unset; optional, needed only for importing mounted labels")
    if sys.platform.startswith("linux"):
        report(bool(os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY")), "Desktop session", "DISPLAY or WAYLAND_DISPLAY must belong to the logged-in desktop")
    executable = find_editor(os.getenv("XANYLABELING") or "xanylabeling")
    report(bool(executable), "Editor executable", executable or "set XANYLABELING to this device's Python-installed editor")
    runner = installed_editor_runner(executable) if executable else None
    if executable:
        report(bool(runner), "Automatic review launcher", "Python entry point required for automatic Passed status")
    if runner:
        script = (
            "import importlib.metadata as m, importlib.util as u, json, sys; "
            "print(json.dumps({'version':m.version('x-anylabeling-cvhub'),"
            "'python':list(sys.version_info[:2]),'qt':u.find_spec('PyQt6') is not None}))"
        )
        try:
            probe = subprocess.run([*runner, "-E", "-c", script], capture_output=True, text=True, timeout=20)
            data = json.loads(probe.stdout)
            report(probe.returncode == 0 and data.get("version") == EDITOR_VERSION
                   and data.get("python", []) >= [3, 11] and data.get("qt") is True,
                   "Editor runtime", f"version={data.get('version')}, Python={data.get('python')}, PyQt6={data.get('qt')}; required editor={EDITOR_VERSION}")
        except (OSError, ValueError, subprocess.TimeoutExpired):
            report(False, "Editor runtime", "cannot verify Python package; recreate the editor environment on this device")
    print("\nDiagnostic complete. Server, NAS operations, Qt window startup and submission still require the README acceptance checks.")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
