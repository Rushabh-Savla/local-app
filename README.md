# Local Desktop Annotation App

This project is a local desktop annotation workstation for annotators. It runs on each annotator's laptop or PC, connects to the central server, and stores local work in a machine-specific workspace.

This app is designed to be run locally on a workstation and is not a Dockerized service.

---

## Prerequisites

- Python 3.10 or newer is recommended
- Tkinter support for the desktop GUI
- [X-AnyLabeling 4.3.4](#x-anylabeling-setup) for editing labels and marking review checkpoints
- Access to the central annotation platform running at a known server URL
- Local folder permissions for the workspace storage path

> Different PCs may use different Python versions and folder layouts. That is why the project uses a local virtual environment and a per-machine `.env` file.

---

## Project Structure

```text
local-app/
├── README.md
├── .env.example
├── .env                     # local machine config; not committed to Git
├── .gitignore              # excludes local secrets and virtualenvs
├── config.env              # NAS/dataset workflow configuration
├── requirements_agent.txt
├── desktop_app.py          # main GUI application
├── run_gui.sh              # Linux/macOS launcher
├── run_gui.bat             # Windows launcher
├── run_agent.sh            # Linux CLI launcher
├── run_agent.ps1           # Windows PowerShell launcher
├── annotator_agent/
│   ├── __init__.py
│   ├── agent.py
│   ├── api_client.py
│   └── local_cache.py
├── docs/
└── tests/
```

---

## What each config file is for

1. `.env` — machine-specific runtime config for the desktop app
   - `SERVER_URL` = central platform URL for this PC
   - `ROOT` = local working directory for downloaded annotation data
   - `XANYLABELING` = optional path to the editor executable

2. `.env.example` — template for new machines
   - copy it to `.env` and customize for the current PC

3. `config.env` — helper/NAS workflow settings
   - used for dataset and NAS-related workflows
   - not for the app login URL

---

## Setup on Your Machine

### 1) Create a virtual environment

#### Linux / macOS
```bash
cd local-app
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements_agent.txt
```

#### Windows PowerShell
```powershell
cd local-app
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements_agent.txt
```

#### Windows CMD
```cmd
cd local-app
py -3.11 -m venv .venv
.venv\Scripts\activate.bat
python -m pip install --upgrade pip
pip install -r requirements_agent.txt
```

> If your PC uses Python 3.12 instead, replace `3.11` with your installed version. The important part is to keep the environment local to that machine.

### 2) Create the local app env file
```bash
cp .env.example .env
```

Then edit `.env` for your machine:

```bash
SERVER_URL="http://<SERVER_IP>:8080"
ROOT="$HOME/nas_annotation_workspace"
```

Example on Linux:
```bash
SERVER_URL="http://192.168.1.10:8080"
ROOT="/home/easemyai/nas_annotation_workspace"
# Or conveniently:
# ROOT="$HOME/nas_annotation_workspace"
```

Example on Windows:
```bash
SERVER_URL="http://192.168.1.103:8080"
ROOT="C:\\nas_annotation_workspace"
```

> **PermissionError Troubleshooting (`Permission denied: '/home/annotator'`):**
> If you encounter:
> ```text
> PermissionError: [Errno 13] Permission denied: '/home/annotator'
> ```
> This occurs because `.env` is set to `/home/annotator/nas_annotation_workspace`, but your Linux username is different (e.g. `easemyai`). Linux users do not have permissions to create new folders directly in `/home/`.
> **Fix:** Change `ROOT` in `.env` to point inside your actual user directory, e.g.:
> `ROOT="$HOME/nas_annotation_workspace"` or `ROOT="/home/<your_username>/nas_annotation_workspace"`.

### 3) Run the app

#### Linux / macOS

From the `local-app` directory, run:

```bash
./run_gui.sh
```

From its parent directory, run:

```bash
./local-app/run_gui.sh
```

#### Windows
```cmd
cd local-app
.venv\Scripts\activate.bat
run_gui.bat
```

### 3.3 Install 1-Click Desktop Icon
To create a branded launcher icon directly on your Desktop and Applications/Start Menu:
- **Linux / macOS:**
  ```bash
  ./setup_desktop.sh
  ```
- **Windows:** Double-click `setup_desktop.bat` or run:
  ```cmd
  setup_desktop.bat
  ```
This creates a desktop shortcut with full icon branding and path auto-discovery that launches the application properly from anywhere.

---

## Runtime Configuration Notes

- Each PC should have its own `.env` file.
- Do not commit `.env` to Git.
- Keep `SERVER_URL` and `ROOT` local to the machine.
- `config.env` is separate and may be used by NAS helper scripts.

Example `config.env` for a dataset workflow:

```bash
REMOTE="nas_data_annotation"
DATASET="ai_data_collection/data_automation/fire-smoke-dataset-61ba"
ROOT="$HOME/nas_annotation_workspace"
```

Do not put the server URL into `config.env` unless a helper script specifically expects it.

---

## Login and Usage

1. Launch the desktop app.
2. Enter the annotator username and password.
3. The latest username and password are saved locally on that PC.
4. When the app restarts, the last-entered credentials are restored automatically.
5. The app fetches assigned batches from the central platform and uploads completed work.

### Load existing NAS labels when a download only contains images

Set `ANNOTATION_NAS_ROOT` in the workstation's `.env` to the local mount that contains the assignment paths shown in the app. For example, if the server reports `ai_data_collection/dogs/assignment_74` and the folder is mounted at `/mnt/nas_data/ai_data_collection/dogs/assignment_74`, set `ANNOTATION_NAS_ROOT="/mnt/nas_data"`.

Restart the Local App and click **Download Assigned Images** for the assignment again. The app fills in missing JSON labels from the mounted assignment's `images` folder, including nested paths. Existing local labels take precedence. Imported labels start as **Pending** in X-AnyLabeling.

---

## Production-Ready Notes

- Keep `.env` out of source control.
- Keep the Python environment inside the repo or local workstation folder, not system-wide.
- Each annotator machine should have its own `ROOT` path and `SERVER_URL` values.
- Use the same repo codebase but different local runtime settings per machine.

This keeps the project portable across different laptops and PCs while remaining easy to run and safe for GitHub-based collaboration.

---

## X-AnyLabeling Setup

> **Required version:** Use only the existing Python installation of **X-AnyLabeling 4.3.4** for this workflow. Keep that version when updating the Local App. The review indicators and **Ctrl+Alt+K** checkpoint workflow were verified with this version on Linux. Avoid switching to another version or a standalone build.

### Use the existing installation or set up a new PC

On Linux, check the version using the editor executable you intend to configure. If it already reports `4.3.4`, reuse that installation.

```bash
"$HOME/xanylabeling-venv-new/bin/xanylabeling" version
```

If the other PC needs an installation, create a separate environment and install the pinned CPU package. The package requires Python 3.11 or newer. These commands use Python 3.12, which is the version used by the verified workstation. [X-AnyLabeling 4.3.4 on PyPI](https://pypi.org/project/x-anylabeling-cvhub/4.3.4/)

```bash
python3.12 -m venv "$HOME/xanylabeling-4.3.4"
"$HOME/xanylabeling-4.3.4/bin/python" -m pip install 'x-anylabeling-cvhub[cpu]==4.3.4'
"$HOME/xanylabeling-4.3.4/bin/xanylabeling" version
```

In the Local App's `.env`, set `XANYLABELING` to the executable that reported `4.3.4`. For an existing workstation, use its verified executable path. This example uses the new environment above.

```bash
XANYLABELING="$HOME/xanylabeling-4.3.4/bin/xanylabeling"
```

### Update the Local App

Save your labels and close X-AnyLabeling and the Local App. From the existing Local App checkout on Linux, run:

```bash
git switch main
git pull --ff-only origin main
.venv/bin/python -m pip install -r requirements_agent.txt
./run_gui.sh
```

Keep your existing `.env` and workspace. Update the desktop dependencies in `.venv` and keep the editor at **4.3.4** in its separate environment. After restarting, open an assignment from the Local App and verify the green crosshair, the **Passed** status dot, and **Ctrl+Alt+K** on a test batch.

### Show the green crosshair on a new workstation

1. Open your assignment in the Local App and launch X-AnyLabeling from the assignment workflow.
2. In X-AnyLabeling, open **Settings → Canvas → Interaction → Crosshair**.
3. Enable **Show Crosshair**, set **Crosshair Color** to `#00FF00`, and apply the settings. Move your cursor over the image to see the green guides.

X-AnyLabeling saves this preference on each workstation. Repeat these steps on each PC that needs the guides.

### Mark an image as passed

Open an image, save its labels, then select **Passed** under **Status**. The status dot beside its filename turns green. Freshly downloaded labels start as **Pending**. To mark the current image and earlier eligible images in the batch, press **Ctrl+Alt+K** after launching the Python installation of X-AnyLabeling from the Local App.

## Annotation Activity

Open **Annotation Activity** from the desktop sidebar to see per-image JSON versions, review status, the re-annotation queue, and pending synchronization. Sync and reviewer re-annotation require the companion Web App API and database migration. See the [integration and verification guide](docs/annotation-activity.md) for setup, the event format, and screenshots.
