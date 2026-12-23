# Local Desktop Annotation App

Run this application on each annotator's workstation. It connects to the central annotation platform and opens assigned images in X-AnyLabeling. Automatic **Passed** marking requires launching the editor from the Local App's assignment workflow.

## Versions and prerequisites

| Component | Required / recommended setting |
|---|---|
| Local App | Use the same Git commit on every workstation; compare `git rev-parse HEAD` |
| Desktop Python | 3.10+; use **Python 3.12** for the setup below |
| Editor Python | 3.11+; use **Python 3.12**, in a separate environment |
| X-AnyLabeling | **x-anylabeling-cvhub[cpu]==4.3.4**, pinned in `requirements_editor.txt` |
| Client libraries | Install `requirements_agent.txt`: httpx >=0.27.0 and watchdog >=4.0 |
| Desktop toolkit | Tkinter for the Local App; PyQt6 installed by the editor package |
| Server | Reachable central platform, an annotator account, and an allocated assignment |
| Storage | Writable local SSD/HDD; at least 2 GiB free as a starting check, plus image batches, editor packages and models |
| Linux graphics | Logged-in graphical desktop with its real DISPLAY or WAYLAND_DISPLAY |

The editor's [4.3.4 package metadata](https://pypi.org/project/x-anylabeling-cvhub/4.3.4/) requires Python 3.11+. The Local App's lighter Python environment and the editor environment are separate. The client requirements are minimum versions, not a full dependency lock. Record the installed versions after a successful workstation acceptance test with `python -m pip freeze` in each environment.

Python 3.12 is the reference editor runtime used on the existing workstation. Windows/macOS commands below are setup instructions; these platforms have not been fully exercised in this checkout. A successful installation alone does not verify server submission or automatic review.

## What changes on every new device

1. Create new virtual environments on that device. **Do not copy `.venv` or the editor environment from another computer**: their executable paths are machine-specific.
2. Create a fresh `.env` from `.env.example`. Keep existing `.env` when updating a working workstation.
3. Set `SERVER_URL` to the central server reachable from that device. `localhost` refers to the annotator PC, unless the server runs there.
4. Set `ROOT` to a writable local folder. `~/nas_annotation_workspace` expands to the current user's home on Linux, Windows and macOS.
5. Set `XANYLABELING` to the **Python-installed 4.3.4 executable on that device**. Standalone packaged executables may open images but cannot supply the Python interpreter needed by the automatic review hook.
6. Set `ANNOTATION_NAS_ROOT` only if importing existing JSON labels from a mounted NAS. Mount it independently on each device. Another user's `/run/user/1000/gvfs/...` path is not portable.
7. Run the diagnostic and acceptance checks below. Crosshair preferences must also be set on each device.

Copy source code or clone the repository. Do not copy `.app_credentials.json`, another user's `.env`, tokens, or a live workspace database to set up a new user. Existing workstations must retain their own workspace and unsent work.

## Install on Linux

Install Python 3.12, its venv support, and Tk support using your distribution's package manager. On distributions providing these packages, the names are `python3.12`, `python3.12-venv` and `python3-tk`. If your Python comes from another provider, install its matching Tk component. Verify `python3.12 -c "import tkinter"` succeeds.

From the project folder:

```bash
python3.12 -m venv .venv
.venv/bin/python -m pip install --upgrade pip
.venv/bin/python -m pip install -r requirements_agent.txt
python3.12 -m venv "$HOME/xanylabeling-4.3.4"
"$HOME/xanylabeling-4.3.4/bin/python" -m pip install --upgrade pip
"$HOME/xanylabeling-4.3.4/bin/python" -m pip install -r requirements_editor.txt
"$HOME/xanylabeling-4.3.4/bin/xanylabeling" version
cp .env.example .env
```

Run `cp` only on a fresh installation. Edit `.env`:

```dotenv
SERVER_URL="http://YOUR_SERVER_IP:8080"
ROOT="~/nas_annotation_workspace"
XANYLABELING="~/xanylabeling-4.3.4/bin/xanylabeling"
# Optional, only if this mount exists on this PC:
# ANNOTATION_NAS_ROOT="/mnt/nas_data"
```

Then run:

```bash
.venv/bin/python -m annotator_agent.doctor
bash run_gui.sh
```

For macOS, use the same environment commands with an installed Python 3.12 that includes Tk. Let Qt use its native macOS backend; leave `XANYLABELING_QT_PLATFORM` unset. On Linux, leave that setting unset initially too. Only add `XANYLABELING_QT_PLATFORM="xcb"` for a known X11/XWayland requirement. Do not invent a DISPLAY value or copy one from another PC.

## Install on Windows (PowerShell)

Install 64-bit Python 3.12 with Tcl/Tk support and the Python launcher. Open PowerShell in the project folder:

```powershell
py -3.12 -m venv .venv
& .\.venv\Scripts\python.exe -m pip install --upgrade pip
& .\.venv\Scripts\python.exe -m pip install -r requirements_agent.txt
py -3.12 -m venv "$HOME\xanylabeling-4.3.4"
& "$HOME\xanylabeling-4.3.4\Scripts\python.exe" -m pip install --upgrade pip
& "$HOME\xanylabeling-4.3.4\Scripts\python.exe" -m pip install -r requirements_editor.txt
& "$HOME\xanylabeling-4.3.4\Scripts\xanylabeling.exe" version
Copy-Item .env.example .env
```

Copy the example only for a fresh installation. Edit `.env` using your actual Windows username; forward slashes work in these paths:

```dotenv
SERVER_URL="http://YOUR_SERVER_IP:8080"
ROOT="~/nas_annotation_workspace"
XANYLABELING="C:/Users/YOUR_USER/xanylabeling-4.3.4/Scripts/xanylabeling.exe"
# Optional Windows NAS mount example:
# ANNOTATION_NAS_ROOT="Z:/nas_data"
```

Run checks and launch with the console visible while setting up:

```powershell
& .\.venv\Scripts\python.exe -m annotator_agent.doctor
& .\.venv\Scripts\python.exe desktop_app.py
```

Once verified, `run_gui.bat` is available for normal use. Activation is unnecessary when using these explicit Python paths. Leave `XANYLABELING_QT_PLATFORM` unset so Qt selects the Windows backend.

## Diagnose editor launch or missing automatic Passed status

Run `python -m annotator_agent.doctor` with the **Local App environment's Python**, using the explicit commands above. It checks the configured editor and its own interpreter, editor package version, PyQt6 availability, Tkinter, client dependencies, workspace permissions, disk headroom, configured NAS mount and Linux display variables. It exits nonzero when a check fails. It does not log in, download, submit, or change annotations; metadata checks do not establish successful Qt window startup.

| Symptom | Action |
|---|---|
| Editor path fails | Update `XANYLABELING` to the executable on this PC; an explicitly invalid path is not replaced by another installation |
| Copied venv / bad interpreter | Recreate both environments locally and reinstall their requirements |
| Editor opens but automatic Passed is missing | Check doctor reports editor **4.3.4**, PyQt6 and a Python entry point; close the editor and reopen the assignment from the Local App |
| Different editor version | Install `requirements_editor.txt` in the separate editor environment and update `XANYLABELING` |
| Qt `xcb` or platform plugin error | Use a graphical session; remove an inherited incorrect `QT_QPA_PLATFORM`; install missing OS Qt libraries identified by the error |
| Linux terminal has no display | Launch from the logged-in desktop; SSH/headless shells need an explicitly configured graphical environment |
| Existing labels absent | Confirm this device's NAS mount matches the assignment paths; see the import procedure below |
| Last image stays pending | Save and press **Ctrl+Alt+K** or select **Passed** under **Status** |
| Images marked Check Failed | Correct the flagged annotation and explicitly pass it; automatic review preserves failed status |
| Workspace permission denied | Set ROOT inside the current user's home, then restart |
| Out of disk space | Inspect Docker, Trash, package/model caches and workspace use; preserve unsent work and backups |

The app now uses the configured editor's directory in PATH and lets Qt select its native platform. It does not force the Linux xcb backend on Windows or macOS. A missing editor produces a setup error rather than trying a workstation-specific shell activation command.

If the assignment review wrapper cannot initialize, it exits with an error instead of opening an editor session without automatic review. An abnormal editor exit shows a setup/error message in the Local App and skips the normal submission prompt. Saved work remains available for inspection and retry.

## Acceptance test: download → editor → Passed → submission

Use a small disposable assignment with at least two valid images and a test annotator account on a test server.

1. Run doctor and resolve failed checks. Confirm the editor executable's `version` command reports **4.3.4**.
2. Start the Local App, set the correct server URL, and log in. Confirm the expected assignment and NAS availability.
3. Download assigned images. Confirm expected image files and any existing labels open in the assigned workspace.
4. Open X-AnyLabeling **from the assignment inside the Local App**. Launching the editor separately bypasses the automatic review wrapper.
5. Open the first image, create or review valid labels, save, then navigate to the second image. Confirm the first becomes **Passed** with a green review dot, and its JSON sidecar contains `"checked": true`. A server reviewer approval is a separate state.
6. Save and explicitly pass the last image with **Ctrl+Alt+K** / **Status → Passed**. Check Failed items must remain flagged until corrected.
7. Close the editor, inspect the daily summary, and select **Submit Checked Images**. Confirm the server acknowledges the expected count. Failed submissions must leave work available for retry.
8. Open **Annotation Activity** and confirm the expected records and synchronization. Verify the same images and labels on the test server; local success messages alone are insufficient.
9. Restart the app, log in again if needed, and reopen the assignment. Confirm acknowledged work and remaining work are consistent. Test returned-image/re-annotation flow separately if your team uses it.

The companion Web App must provide the annotation activity API and migrations described in [docs/annotation-activity.md](docs/annotation-activity.md). There is no server implementation or server release number in this repository. Match the client API contract to your deployed server before rollout. Remote-device GUI behavior and real server submission require this acceptance test; local unit tests cannot guarantee an issue-free deployment.

## Existing NAS labels

`ANNOTATION_NAS_ROOT` is the local mount containing the assignment paths reported by the server. For a reported assignment `ai_data_collection/dogs/assignment_74` mounted at `/mnt/nas_data/ai_data_collection/dogs/assignment_74`, set `ANNOTATION_NAS_ROOT="/mnt/nas_data"`.

Restart the Local App and download the assignment again. Missing JSONs can be imported from its mounted `images` folder, including nested paths. Existing local labels take precedence. Imported labels begin unchecked. The setting is optional when the server download already supplies the labels.

## Update a working workstation

Save labels, close the editor and Local App, and back up the workstation ROOT folder while the app is stopped. Preserve `.env` and unsent annotations. Update the existing checkout to your team's chosen release/commit; compare `git rev-parse HEAD` across workstations. Then:

```bash
.venv/bin/python -m pip install -r requirements_agent.txt
.venv/bin/python -m annotator_agent.doctor
bash run_gui.sh
```

On Windows use `.venv\Scripts\python.exe` and `run_gui.bat`. Keep the editor at 4.3.4. Reinstall `requirements_editor.txt` only when its environment is missing or wrong. Repeat the two-image test before returning to production work. Retain the previous release identifier for rollback; do not reset local databases or delete pending work during upgrades.

## Crosshair, shortcuts and local configuration

- In X-AnyLabeling: **Settings → Canvas → Interaction → Crosshair**, enable **Show Crosshair**, set color `#00FF00`, and apply. This preference is per device.
- Optional desktop shortcut: `bash setup_desktop.sh` on Linux; `setup_desktop.bat` on Windows. Recreate shortcuts if the project moves.
- `.env` is the machine-specific central application configuration. It overrides ambient variables and is excluded from Git. Restart the app after editing it.
- `config.env` contains legacy NAS workflow defaults and may supply a fallback editor path when XANYLABELING is absent from `.env`. Set XANYLABELING explicitly to avoid that ambiguity. Legacy helper scripts referenced by some controls are not included in this checkout.
- Keep downloaded data on local SSD/HDD via ROOT. The app uses `/dev/shm/nas_annotation_ram` on Linux for active RAM workspaces when available; other platforms use a workspace fallback. SSD archives, backups and SQLite state live below ROOT.
- The current application saves login credentials locally in `.app_credentials.json`; do not distribute this file to other PCs.

## Local checks

```bash
python -m pip install -r requirements_qa.txt
python -m pytest -q
```

The prior assessment in [qa/production_readiness.md](qa/production_readiness.md) records known failures and unavailable server/GUI checks. It is a historical QA report, not a certification of this update. Do not infer complete end-to-end verification from fixture-based passes.
