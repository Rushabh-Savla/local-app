# Local Desktop Annotation App

Run this application on each annotator's workstation. It connects to the central annotation platform and opens assigned images in X-AnyLabeling. Automatic **Passed** marking requires launching the editor from the Local App's assignment workflow.

## Start here: current setup and Git branch

This checkout uses branch **`fix/local-cross-device-progress`**. It includes backend-authoritative progress, exact annotation revision receipts, and retained local work. Deploy the matching backend before using this client; an older server is not compatible.

On a new device, install Git and clone this branch first:

```bash
git clone --branch fix/local-cross-device-progress --single-branch https://github.com/Rushabh-Savla/local-app.git
cd local-app
git rev-parse HEAD
```

Then follow the Linux or Windows installation below, create that device's `.env`, run the diagnostic, and complete the two-device acceptance test. Use the same tested commit on all devices. Python packages need internet access during installation; normal use needs access to the configured central server and any server-side NAS services.

## Central server requirements

The backend is a separate project and must be deployed and migrated by its maintainer. Installing this repository does not install the server, database or NAS services. The matching backend must support:

- Login and stable user identity through `/api/v1/auth/me`.
- Assignment progress and protocol version **2** manifests, including ownership generation, original/rework eligibility and latest revision identifiers.
- Downloads selected by concrete file IDs, with annotations and a matching `_bundle_inventory.json`.
- Exact submissions through `/api/v1/submissions/revisions/bulk` and recovery through `/api/v1/submissions/revisions/reconcile`.
- Device enrollment through `/api/v1/users/devices/enroll` and the annotation activity API.

See [the client protocol and rollout notes](docs/implementation/local-cross-device-progress.md) for details. There is no fallback to old aggregate submissions. If the app reports **Backend progress unavailable**, missing protocol support or an invalid bundle inventory, confirm the deployed backend version and migrations with its maintainer before retrying. Doctor checks local configuration; it does not verify these endpoints.

Configure a server address reachable from every workstation, including its scheme and port. Use HTTPS for credentials outside a trusted local test setup. Any required VPN, firewall access and server-side NAS connection must be ready before the acceptance test. A client NAS mount is optional and does not replace the server's storage connection.

## Versions and prerequisites

| Component | Required / recommended setting |
|---|---|
| Local App | Use the same Git commit on every workstation; compare `git rev-parse HEAD` |
| Desktop Python | 3.10+; use **Python 3.12** for the setup below |
| Editor Python | 3.11+; use **Python 3.12**, in a separate environment |
| X-AnyLabeling | **x-anylabeling-cvhub[cpu]==4.3.4**, pinned in `requirements_editor.txt` |
| Client libraries | Install `requirements_agent.txt`: httpx >=0.27.0 and watchdog >=4.0 |
| Desktop toolkit | Tkinter for the Local App; PyQt6 installed by the editor package |
| Server | Matching migrated protocol v2 backend, reachable from each PC, an annotator account, and an allocated assignment |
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
6. Leave `ANNOTATION_NAS_ROOT` unset for normal protocol v2 downloads; labels arrive from the backend. A configured mount must exist independently on each device. Another user's `/run/user/1000/gvfs/...` path is not portable. See the NAS notes below.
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
| Existing labels absent | Confirm the server bundle includes its advertised annotation revisions; see the NAS notes below |
| Last image stays pending | Save and press **Ctrl+Alt+K** or select **Passed** under **Status** |
| Images marked Check Failed | Correct the flagged annotation and explicitly pass it; automatic review preserves failed status |
| Workspace permission denied | Set ROOT inside the current user's home, then restart |
| Out of disk space | Allow room for retained revisions and archives; automatic cleanup is disabled. Preserve work and backups |
| Progress differs between PCs | Refresh both against the same server/account/assignment; check stale, history-incomplete or conflict indicators |
| Submission outcome unknown after disconnection | Reconnect and retry; reconciliation uses the saved operation. Keep the local database and revision files |
| Ownership/base conflict or retained legacy work | Keep the files and request review; do not reset the cache or copy labels into a fresh context to bypass the conflict |
| Declare remaining as background is blocked | This aggregate workflow is disabled in the exact-revision client; use the supported image review/submission workflow |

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
10. On a second independently installed device, log in with the same test account and open the same test assignment. Refresh both devices. Confirm server totals agree, submitted images are excluded from remaining eligibility, and available labels match the server. Daily activity may differ because it is local to each device.
11. On disposable test work, disconnect during submission, reconnect and retry. Confirm no duplicate completion and that local files remain. Check that unsent edits on the first device are still local; they do not transfer automatically to the second device.

The companion Web App must provide the annotation activity API and migrations described in [docs/annotation-activity.md](docs/annotation-activity.md). There is no server implementation or server release number in this repository. Match the client API contract to your deployed server before rollout. Remote-device GUI behavior and real server submission require this acceptance test; local unit tests cannot guarantee an issue-free deployment.

## Cross-device progress and local data

Each workstation keeps its own ROOT, database, editor preferences and unsent files. Progress comes from the backend and is shared after refresh for the same server/user/assignment. Copying a workspace or sharing ROOT over NAS is not the setup procedure. Work saved only on device A is not available on device B until successfully submitted and supplied by the backend.

The app distinguishes current allocation, lifetime submitted images, original remaining work and corrections. Local daily reports are separate. A stale display retains the last known counters; missing progress is not zero. Incomplete history and status conflicts require review.

Successful submission records an acknowledgment of the exact revision. NAS upload is tracked separately. A local Passed marker, activity event or aggregate counter is not proof that the server stored the annotation. Unknown outcomes are reconciled using saved operation IDs; ownership/base conflicts remain available for review.

Submitted files, source revisions, backups and previous workspace views are retained. Manual cache reset and workspace cleanup are disabled, and no automatic archive eviction is enabled. Plan disk/RAM capacity accordingly. Do not delete the database, archives or unsent files to repair progress.

## Existing NAS labels

Normal protocol v2 downloads obtain existing labels from the backend bundle and validate their revision identifiers. A local NAS mount is not required for that flow. The legacy mounted-label helper remains in the code, but the current exact-download path does **not** invoke it; setting `ANNOTATION_NAS_ROOT` alone does not import labels.

If labels exist only on NAS, have the backend maintainer make them available through the supported server revision/download flow. Existing local or legacy sidecars with unknown ownership or base revision are retained for explicit review and are not automatically submitted.

For legacy mount diagnostics, `ANNOTATION_NAS_ROOT` is the local mount containing the assignment paths reported by the server. For example, if the assignment is `ai_data_collection/dogs/assignment_74` and the mount is `/mnt/nas_data/ai_data_collection/dogs/assignment_74`, the mount root is `/mnt/nas_data`. Configure the path separately on each device.

## Update a working workstation

Save labels, close the editor and Local App, and back up the workstation ROOT folder while the app is stopped. Preserve `.env` and unsent annotations. Update the existing checkout to your team's chosen release/commit; compare `git rev-parse HEAD` across workstations. Do not run the previous client against an upgraded ROOT or downgrade it without reviewing compatibility. Legacy records are inventoried and retained; ambiguous older work needs review before submission.

For a checkout already on this branch, update it with a fast-forward pull. Keep local changes committed or otherwise preserved before updating:

```bash
git switch fix/local-cross-device-progress
git pull --ff-only origin fix/local-cross-device-progress
git rev-parse HEAD
```

Then:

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
- Keep downloaded data on local SSD/HDD via ROOT. The app uses workstation-scoped directories beneath `/dev/shm/nas_annotation_ram` on Linux for active RAM workspaces when available; other platforms use a workspace fallback. RAM storage is volatile, so save, close the editor and verify retained SSD work before shutting down. SSD archives, backups and SQLite state live below ROOT.
- The current application saves login credentials, including a plaintext password, locally in `.app_credentials.json`; do not distribute this file to other PCs.

## Local checks

```bash
.venv/bin/python -m pip install -r requirements_qa.txt
.venv/bin/python -m pytest -q
```

The prior assessment in [qa/production_readiness.md](qa/production_readiness.md) records known failures and unavailable server/GUI checks. It is a historical QA report, not a certification of this update. Do not infer complete end-to-end verification from fixture-based passes.

On Windows, substitute `.venv\Scripts\python.exe`. QA dependencies are not required for normal annotator use. The full suite includes security checks for plaintext saved credentials and HTTPS configuration; these can fail with the current credential storage and a local HTTP `.env`. Some backend tests skip unless their separate disposable backend is available.

Recorded results and remaining hardware checks are in [qa/progress-evidence/README.md](qa/progress-evidence/README.md). Developers can run the isolated backend suite with Docker, a matching backend checkout, and the locally built `unified_platform-api` image:

```bash
ANNOTATION_BACKEND_CHECKOUT=/absolute/path/to/matching-backend-repository bash scripts/test_progress_backend.sh
```

That checkout must contain `backend/`. The runner needs `python3` with pip, Docker access, and the `postgres:16-alpine` image (downloaded if absent); it creates a disposable database, applies migrations there and writes results under `qa/progress-evidence/`. This is a development check, not an annotator installation step.
