"""Build the single-sheet QA inventory from reviewed client workflows."""
from collections import Counter
from pathlib import Path
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.utils import get_column_letter

OUT = Path(__file__).resolve().parents[1] / "Complete_Project_End_to_End_Test_Cases.xlsx"
HEADERS = ["Test Case ID", "Module Name", "Submodule Name", "Feature Name", "Test Scenario", "Test Case Title", "Test Objective", "Preconditions", "Test Data", "Execution Steps", "Expected Result", "Actual Result", "Test Type", "Priority", "Severity", "Execution Status", "Automation Status", "Related API Endpoint", "Related Component", "Dependencies", "Defect ID", "Remarks"]

# Each row gives a concrete trigger, observable outcome, and source location.
# Statuses reflect only the 2026-12-22 local test run or an explicit blocker.
CASES = [
 ("Editor", "Compatibility", "Rectangle import", "Read legacy two-point rectangle JSON", "Load a sidecar with a two-point rectangle and a named or unnamed stream", "Only the rectangle expands to four corners; other shapes and checked state are preserved", "FAIL", "DEF-001", "xany_checkpoint.py", "test_review_checkpoint.py::test_editor_expands_only_two_point_rectangles_when_reading"),
 ("Editor", "Review checkpoint", "Automatic pass", "Reject malformed or mismatched saved sidecars", "Call mark_saved_annotation_passed with absent, malformed, mismatched and failed-review JSON", "The function returns false and does not change invalid files", "FAIL", "DEF-002", "xany_checkpoint.py", "test_review_checkpoint.py::test_automatic_review_only_changes_a_matching_saved_annotation"),
 ("Authentication", "Credential storage", "Saved password", "Inspect persistence after successful GUI sign-in", "Call GUI credential save with disposable data in a temporary file; inspect stored JSON", "Password is not recoverable as plaintext from the file", "FAIL", "DEF-003", "desktop_app.py", "test_security_qa.py::test_saved_credentials_do_not_contain_plaintext_password"),
 ("Authentication", "Transport", "Login security", "Inspect configured transport for credential submission", "Load the workstation configuration and inspect the login URL scheme", "Configured authenticated transport uses HTTPS", "FAIL", "DEF-004", "api_client.py", "test_security_qa.py::test_configured_server_uses_https"),
 ("Authentication", "Login", "Valid credentials", "Authenticate an assigned annotator", "Submit a valid disposable annotator username and password", "Client stores the returned token and displays authorized assignments", "NOT EXECUTED", "", "POST /api/v1/auth/login", "Staging account required"),
 ("Authentication", "Login", "Invalid credentials", "Reject an incorrect password", "Submit valid username with an incorrect password", "Login fails, no new token is saved, and the GUI shows an actionable error", "NOT EXECUTED", "", "POST /api/v1/auth/login", "Staging account required"),
 ("Authentication", "Login", "Required fields", "Reject empty username and password", "Clear each login field in turn and press Login", "GUI prevents the request and shows a required-field message", "NOT EXECUTED", "", "desktop_app.py", "GUI fixture required"),
 ("Authentication", "Session", "401 handling", "Pause manifest sync after HTTP 401", "Return 401 to a manifest request under a fixed token", "Current session is marked rejected and later calls require sign-in", "PASS", "", "GET /api/v1/assignments/{id}/manifest", "test_session_authentication.py::test_manifest_401_pauses_sync_until_sign_in"),
 ("Authentication", "Session", "401 handling", "Keep non-401 failures distinct from session rejection", "Return a non-401 response followed by a valid response", "Session remains usable until an actual 401", "PASS", "", "api_client.py", "test_session_authentication.py::test_only_401_pauses_current_session"),
 ("Authentication", "Logout", "Token removal", "Remove saved session on logout", "Log in with a disposable account; click Logout; inspect local token state", "Token is removed and protected actions prompt for sign-in", "NOT EXECUTED", "", "desktop_app.py", "GUI fixture required"),
 ("Configuration", "Environment", "Server URL", "Reject a missing server URL", "Launch with SERVER_URL absent in isolated .env", "GUI reports missing URL and does not send requests to a fallback host", "NOT EXECUTED", "", "desktop_app.py", "Temporary configuration required"),
 ("Configuration", "Environment", "Workspace root", "Handle an unwritable workspace root", "Launch with ROOT set to a read-only temporary directory", "App reports a clear error without losing existing local data", "NOT EXECUTED", "", "desktop_app.py", "Temporary filesystem required"),
 ("Configuration", "Settings", "Save configuration", "Persist edited helper settings", "Edit REMOTE, DATASET and ROOT in legacy settings; save and reload", "Values persist without removing unrelated config entries", "NOT EXECUTED", "", "config.env", "GUI fixture required"),
 ("Configuration", "Launchers", "Linux start", "Launch GUI from desktop shortcut", "Invoke run_gui.sh from another working directory in an isolated display", "GUI starts using repository configuration and shows login/overview", "NOT EXECUTED", "", "run_gui.sh", "Display required"),
 ("Projects", "Assignment list", "Assigned records", "Display only current user's assignments", "Log in as two users with different assignments; refresh list", "Each user sees only their own assignment records and counts", "BLOCKED", "", "GET /api/v1/assignments", "Companion server and staging users required"),
 ("Projects", "Assignment list", "Empty state", "Display no assignments without crashing", "Return an empty assignment list to a signed-in client", "Projects screen shows a clear empty state and disables assignment actions", "NOT EXECUTED", "", "GET /api/v1/assignments", "Mocked GUI fixture required"),
 ("Projects", "Search", "Project filtering", "Filter project list by entered text", "Load multiple projects; type an exact and unmatched search term", "Only matching rows appear; unmatched query shows empty results", "NOT EXECUTED", "", "desktop_app.py", "GUI fixture required"),
 ("Projects", "Manifest", "Assignment selection", "Load selected assignment metadata", "Select a listed assignment and request its manifest", "Displayed ID, allocation and workspace path match returned manifest", "BLOCKED", "", "GET /api/v1/assignments/{id}/manifest", "Companion server required"),
 ("Projects", "Manifest", "Unauthorized assignment", "Reject another user's manifest", "Request a known assignment owned by a different test user", "Server denies access; client does not create a workspace for it", "BLOCKED", "", "GET /api/v1/assignments/{id}/manifest", "Companion server required"),
 ("Projects", "Datasets", "Friendly names", "Show dataset title when metadata exists", "Return dataset metadata for an assigned project", "Displayed title maps to the dataset ID; absent metadata falls back safely", "NOT EXECUTED", "", "GET /api/v1/datasets", "Mocked GUI fixture required"),
 ("NAS", "Status", "Connected state", "Show server-reported NAS connection", "Return connected=true with a checked timestamp", "Status indicator shows connected state and timestamp", "NOT EXECUTED", "", "GET /api/v1/nas/status", "Mocked GUI fixture required"),
 ("NAS", "Status", "Disconnect", "Show server-reported NAS outage", "Return connected=false and an error from NAS status", "UI shows disconnected state without treating the local disk as NAS", "NOT EXECUTED", "", "GET /api/v1/nas/status", "Mocked GUI fixture required"),
 ("NAS", "Import", "Missing labels", "Import JSON from mounted assignment when absent locally", "Prepare image plus matching NAS JSON; download assignment", "JSON is copied to workspace and initially remains pending review", "BLOCKED", "", "agent.py", "NAS fixture or companion server required"),
 ("NAS", "Import", "Local precedence", "Preserve local edits over NAS labels", "Prepare different local and NAS JSON for the same image; fetch again", "Local JSON bytes remain unchanged", "BLOCKED", "", "agent.py", "NAS fixture or companion server required"),
 ("NAS", "Import", "Missing mount", "Continue download without optional NAS import", "Point ANNOTATION_NAS_ROOT to an absent path and fetch images", "Images download; missing NAS labels are reported without deleting local labels", "NOT EXECUTED", "", "agent.py", "Isolated fixture required"),
 ("Download", "Bundle", "Successful fetch", "Download a complete assignment bundle", "Fetch a manifest and bundle with two assigned images", "Both images reach the correct workspace with matching hashes and cache rows", "BLOCKED", "", "GET /api/v1/assignments/{id}/bundle", "Companion server required"),
 ("Download", "Image", "Corrupt payload", "Reject a downloaded image with hash mismatch", "Return bytes different from the manifest hash", "Image is not marked downloaded and retry remains possible", "NOT EXECUTED", "", "GET /api/v1/assignments/{id}/images/{id}", "Mocked download fixture required"),
 ("Download", "Resume", "Interrupted transfer", "Resume after a failed mid-batch image request", "Fail one image request; restart the client and fetch again", "Already verified images remain; missing image is retried once", "NOT EXECUTED", "", "agent.py", "Isolated fixture required"),
 ("Download", "Prefetch", "Next batch", "Prefetch only when eligible and memory permits", "Prepare current/next batches with constrained RAM estimate", "Prefetch respects batch limit and does not overwrite current work", "NOT EXECUTED", "", "storage.py", "Controlled resource fixture required"),
 ("Local cache", "Manifest", "Persistence", "Restore cached assignment after restart", "Save a manifest in temporary SQLite; reopen cache", "Assignment and item state match committed values", "PASS", "", "local_cache.py", "test_local_cache_qa.py::test_manifest_and_state_survive_reopen"),
 ("Local cache", "State", "Downloaded and submitted", "Track per-image local state transitions", "Save manifest; mark image downloaded, annotated and submitted", "Item row reflects submitted state, hash and timestamp", "PASS", "", "local_cache.py", "test_local_cache_qa.py::test_manifest_and_state_survive_reopen"),
 ("Local cache", "Cleanup", "Assignment isolation", "Clear one assignment without deleting another", "Create two assignment rows; clear one assignment", "Other assignment rows remain intact", "PASS", "", "local_cache.py", "test_local_cache_qa.py::test_clear_one_assignment_keeps_another"),
 ("Editor", "Launch", "Installed editor", "Open selected assignment in X-AnyLabeling", "Configure X-AnyLabeling 4.3.4 and select a downloaded assignment", "Editor opens the selected workspace and can read its images", "NOT EXECUTED", "", "xany_checkpoint.py", "Editor and display required"),
 ("Editor", "Launch", "Missing executable", "Report absent X-AnyLabeling installation", "Configure a nonexistent editor executable and click Annotate", "Client reports missing editor and retains workspace", "NOT EXECUTED", "", "agent.py", "GUI fixture required"),
 ("Editor", "Shape metadata", "Auto annotation flags", "Preserve nonboolean per-shape metadata", "Load, edit and save sidecar with auto_annotated metadata", "Metadata survives round trip while editor boolean flags remain valid", "PASS", "", "xany_checkpoint.py", "test_review_checkpoint.py::test_relabel_auto_annotations_preserves_per_shape_metadata"),
 ("Editor", "Review checkpoint", "Automatic pass", "Pass a valid saved annotation on next image", "Save a valid sidecar then navigate to the next assigned image", "Previous image is marked checked and its review indicator turns green", "NOT EXECUTED", "", "xany_checkpoint.py", "Editor and display required"),
 ("Editor", "Review checkpoint", "Failed review", "Keep check-failed annotation flagged", "Set checked=failed and navigate to next image", "Failed item remains flagged and its content is unchanged", "NOT EXECUTED", "", "xany_checkpoint.py", "Editor fixture required"),
 ("Editor", "Review checkpoint", "Last image", "Explicitly pass final image", "Save final sidecar and invoke Passed command", "Final image becomes checked without requiring another image", "NOT EXECUTED", "", "xany_checkpoint.py", "Editor and display required"),
 ("Editor", "Launch", "Legacy assignment", "Open legacy cache lacking labels", "Prepare assignment manifest with no preexisting JSON and launch editor", "Editor opens assigned images and empty labels safely", "FAIL", "DEF-005", "agent.py", "test_review_checkpoint.py::test_assignment_launch_and_legacy_cache_without_preexisting_labels"),
 ("Editor", "Manifest", "Null project ID", "Use assignment dataset if project ID is null", "Prepare manifest with null project ID and valid dataset", "Workspace launch resolves dataset and does not crash", "PASS", "", "agent.py", "test_review_checkpoint.py::test_manifest_with_null_project_id_uses_assignment_dataset"),
 ("Activity", "Watcher", "JSON create/update", "Record sidecar revisions after valid edits", "Create then atomically replace an assigned sidecar", "Version and checksum advance; event queue records each valid change", "BLOCKED", "", "activity.py", "Companion integration suite skipped"),
 ("Activity", "Watcher", "Invalid JSON", "Ignore incomplete or malformed writes", "Write partial JSON then a valid atomic replacement", "Malformed content is not submitted; valid replacement is observed", "BLOCKED", "", "activity.py", "Companion integration suite skipped"),
 ("Activity", "Sync", "Offline retry", "Retain pending events during outage", "Disconnect server after a local edit; restart and reconnect", "Pending event persists and is acknowledged once after reconnection", "BLOCKED", "", "POST /api/v1/annotation-activity/sync", "Companion integration suite skipped"),
 ("Activity", "Sync", "Partial receipt", "Keep unacknowledged events queued", "Return receipt acknowledging only part of a bulk event payload", "Only acknowledged event IDs are cleared; remaining events retry", "BLOCKED", "", "POST /api/v1/annotation-activity/sync", "Companion integration suite skipped"),
 ("Activity", "Dashboard", "Assignment activity", "Show image versions and pending counts", "Open activity view for edited and submitted images", "Rows show correct version, review state and pending sync count", "NOT EXECUTED", "", "activity_view.py", "GUI and server fixture required"),
 ("Review", "Daily handoff", "Checked images", "Submit checked images without discarding unchecked files", "Prepare checked and unchecked sidecars; run handoff offline", "Checked copies are archived; unchecked files remain in workspace", "BLOCKED", "", "review.py", "Companion integration suite skipped"),
 ("Review", "Rework", "Rejected image", "Separate returned item from original assignment", "Return one rejected image among a larger original batch", "Rework opens separate workspace; original files remain intact", "BLOCKED", "", "agent.py", "Companion integration suite skipped"),
 ("Review", "Rework", "Server validation", "Reject locally valid but server-invalid submission", "Submit a sidecar violating server annotation rules", "Client reports rejection and preserves annotation for repair", "BLOCKED", "", "POST /api/v1/submissions/bulk", "Companion integration suite skipped"),
 ("Archive", "Draft", "Durable save", "Persist a draft atomically", "Write draft in temporary archive and reopen store", "Complete JSON is readable, embedded image bytes are stripped, and SQLite row persists", "PASS", "", "storage.py", "test_archive_qa.py::test_draft_survives_store_reopen_without_embedded_image_data"),
 ("Archive", "Passed pair", "Image and JSON", "Commit reviewed image/JSON pair together", "Commit a checked sidecar and matching image", "Both paths exist; checksums and SQLite row identify same pair", "PASS", "", "storage.py", "test_archive_qa.py::test_passed_pair_has_matching_image_checksum_and_removes_draft"),
 ("Archive", "Recovery", "Incomplete write", "Remove only incomplete temporary archive files", "Simulate interrupted archive write; invoke cleanup", "Incomplete temp files are removed; committed pairs remain", "NOT EXECUTED", "", "storage.py", "Temporary disk fixture required"),
 ("Submission", "Single", "Valid annotation", "Submit checked annotation with ownership data", "Send assigned file ID, generation, hash and valid annotation", "Server accepts once; client records returned receipt and submitted state", "BLOCKED", "", "POST /api/v1/submissions", "Companion server required"),
 ("Submission", "Single", "Duplicate idempotency key", "Prevent duplicate accepted submissions", "Repeat same submission with identical idempotency key", "Server returns same logical receipt and stores no duplicate annotation", "BLOCKED", "", "POST /api/v1/submissions", "Companion server/database required"),
 ("Submission", "Bulk", "Mixed valid and invalid", "Preserve atomicity when bulk payload has invalid item", "Submit one valid and one invalid annotation in same bulk request", "Server rejects request or returns explicit per-item outcomes; client state matches committed server rows", "BLOCKED", "", "POST /api/v1/submissions/bulk", "Companion server/database required"),
 ("Submission", "Bulk", "Network timeout", "Retry bulk submission without data loss", "Drop response after server accepts a bulk request; retry same payload", "No duplicate logical submission and local copies remain until receipt", "BLOCKED", "", "POST /api/v1/submissions/bulk", "Companion server/database required"),
 ("Submission", "Background", "Single image", "Declare assigned negative image", "Submit background reason for an assigned image with no annotation", "Server records background outcome; client does not invent a JSON label", "BLOCKED", "", "POST /api/v1/submissions/background", "Companion server required"),
 ("Submission", "Background", "Bulk images", "Declare multiple negative images", "Submit two assigned file IDs as background", "Both IDs receive outcomes and no unrelated image is changed", "BLOCKED", "", "POST /api/v1/submissions/background/bulk", "Companion server required"),
 ("Submission", "Completion", "Assignment submit", "Request completion after all required work", "Submit all images, then click assignment completion", "Server records completion request; GUI shows returned status", "BLOCKED", "", "POST /api/v1/assignments/{id}/submit-completion", "Companion server required"),
 ("Submission", "Completion", "Incomplete assignment", "Reject premature completion", "Leave one required image unsubmitted and request completion", "Server rejects; assignment remains open and missing image is identified", "BLOCKED", "", "POST /api/v1/assignments/{id}/submit-completion", "Companion server required"),
 ("Presence", "Heartbeat", "Lease", "Send current progress and device ID", "Run client with active assignment and inspect heartbeat payload", "Server accepts correct device and assignment progress", "BLOCKED", "", "POST /api/v1/heartbeat", "Companion server required"),
 ("Presence", "Heartbeat", "Lost lease", "Stop submission after ownership change", "Change assignment ownership generation on server before sync", "Submission is rejected and local work is retained for recovery", "BLOCKED", "", "POST /api/v1/heartbeat", "Companion server required"),
 ("Logs", "Viewer", "Log actions", "Copy and clear displayed logs", "Add diagnostic entry; copy logs; clear UI list", "Clipboard contains entry before clear; list is empty afterward", "NOT EXECUTED", "", "desktop_app.py", "GUI fixture required"),
 ("Logs", "Sensitive data", "Credential redaction", "Keep passwords and bearer tokens out of logs", "Log in and trigger HTTP error with disposable credentials", "Displayed/copied logs contain neither password nor bearer token", "NOT EXECUTED", "", "desktop_app.py", "Isolated GUI/server required"),
 ("Recovery", "Restart", "Offline workspace", "Reopen unfinished assignment offline", "Download and edit in test workspace; stop app and network; relaunch", "Manifest and edits remain available without server; no false submitted state", "NOT EXECUTED", "", "agent.py", "Isolated workspace required"),
 ("Recovery", "Disk full", "Atomic persistence", "Preserve previous archive on write failure", "Inject ENOSPC during draft or passed-pair replacement", "Previous complete revision remains readable and incomplete temp file is recoverable", "NOT EXECUTED", "", "storage.py", "Fault injection required"),
 ("Deployment", "Dependencies", "Package installation", "Install declared Python dependencies in clean environment", "Create clean venv; install requirements_agent.txt; import app modules", "Installation and imports succeed under supported Python version", "NOT EXECUTED", "", "requirements_agent.txt", "Clean environment required"),
 ("Deployment", "Backup", "Restore", "Restore local state from backup", "Back up isolated workspace and SQLite files; delete fixture; restore", "Manifest, drafts, archive and pending events remain consistent", "NOT EXECUTED", "", "local SQLite/workspace", "Backup procedure not documented"),
 ("Performance", "Large batch", "Activity sync", "Process thousands of image events within agreed limits", "Generate 3000 fixture images/events; capture CPU, memory, duration and queue drain", "No event loss; measurements meet release targets agreed with operations", "BLOCKED", "", "activity.py", "Targets and companion server required"),
 ("Accessibility", "Keyboard", "Primary workflow", "Complete login and assignment selection without mouse", "Navigate GUI using Tab, Shift+Tab, Enter and keyboard shortcuts", "Controls receive visible focus and workflow is operable by keyboard", "NOT EXECUTED", "", "desktop_app.py", "Display required"),
 ("UI", "Responsive", "Window resizing", "Keep primary actions visible at supported window sizes", "Resize desktop window to minimum and typical laptop resolutions", "Login, assignment and sync controls stay reachable without overlap", "NOT EXECUTED", "", "desktop_app.py", "Display required"),
 ("API client", "Authentication", "Login request", "Send valid credentials and retain returned token", "Mock POST login with a valid token response", "Request carries expected username/password and client stores token", "PASS", "", "POST /api/v1/auth/login", "test_api_client_qa.py::test_valid_login_stores_returned_token"),
 ("API client", "Authentication", "Login rejection", "Reject invalid login without replacing current token", "Mock POST login with HTTP 401", "Client raises login error and retains previous token until caller clears session", "PASS", "", "POST /api/v1/auth/login", "test_api_client_qa.py::test_invalid_login_does_not_replace_existing_token"),
 ("API client", "Datasets", "Unavailable server", "Return safe empty dataset list on HTTP 503", "Mock GET datasets with HTTP 503", "Client returns empty list without an uncaught exception", "PASS", "", "GET /api/v1/datasets", "test_api_client_qa.py::test_dataset_http_failure_returns_empty_list"),
 ("API client", "NAS status", "Unavailable server", "Report NAS disconnected on HTTP 503", "Mock GET NAS status with HTTP 503", "Client returns connected=false and an HTTP 503 error", "PASS", "", "GET /api/v1/nas/status", "test_api_client_qa.py::test_nas_http_failure_returns_disconnected"),
]

wb = Workbook()
ws = wb.active
ws.title = "Complete Test Inventory"
ws.append(HEADERS)
for n, (module, submodule, feature, scenario, action, expected, status, defect, component, dependency) in enumerate(CASES, 1):
    case_id = f"QA-{n:03d}"
    priority = "High" if status == "FAIL" or defect or module in {"Authentication", "Submission", "Recovery"} else "Medium"
    severity = "Critical" if defect in {"DEF-003", "DEF-004"} else ("High" if priority == "High" else "Medium")
    automation = "Executed" if status in {"PASS", "FAIL"} else ("Existing, blocked" if status == "BLOCKED" and "integration suite skipped" in dependency else "Candidate")
    actual = {"QA-001": "ValueError: PosixPath('.') has an empty name", "QA-002": "Invalid sidecar was changed and function returned true", "QA-003": "Disposable password was readable in temporary credentials.json", "QA-004": "Current SERVER_URL scheme is http, not https", "QA-039": "FileExistsError: shared /dev/shm workspace persisted from previous test run"}.get(case_id)
    if actual is None:
        if status == "PASS":
            actual = f"Automated check passed: {dependency}"
        elif status == "BLOCKED":
            actual = f"Blocked before execution: {dependency}"
        else:
            actual = f"Not executed: {dependency}"
    ws.append([case_id, module, submodule, feature, scenario, f"Verify {scenario[0].lower() + scenario[1:]}", scenario, "Use disposable account and isolated workspace where server interaction is needed", "Fixture described in steps; no production data", f"1. Prepare isolated fixture and preconditions.\n2. {action}.\n3. Inspect GUI response, local files/SQLite, and server receipt where applicable.", expected, actual, "Integration" if status == "BLOCKED" else "Functional", priority, severity, status, automation, component if component.startswith(("GET ", "POST ")) else "", component if not component.startswith(("GET ", "POST ")) else "AnnotationServerClient", dependency, defect, "Current checkout; do not run against production"])

last = len(CASES) + 1
ws.auto_filter.ref = f"A1:V{last}"
ws.freeze_panes = "A2"
ws.sheet_view.showGridLines = False
ws.row_dimensions[1].height = 30
for cell in ws[1]:
    cell.fill = PatternFill("solid", fgColor="17365D")
    cell.font = Font(color="FFFFFF", bold=True, size=10)
    cell.alignment = Alignment(vertical="center", wrap_text=True)
for row in ws.iter_rows(min_row=2, max_row=last):
    ws.row_dimensions[row[0].row].height = 70
    for cell in row:
        cell.alignment = Alignment(vertical="top", wrap_text=True)
        cell.font = Font(name="Aptos", size=10)
        if cell.row % 2 == 0:
            cell.fill = PatternFill("solid", fgColor="EDF3F8")
widths = [15, 18, 20, 24, 42, 42, 42, 42, 25, 70, 65, 30, 16, 12, 12, 18, 20, 42, 28, 40, 14, 36]
for i, width in enumerate(widths, 1):
    ws.column_dimensions[get_column_letter(i)].width = width
for col, choices in [(14, 'High,Medium,Low'), (16, 'PASS,FAIL,BLOCKED,NOT EXECUTED,NOT APPLICABLE')]:
    dv = DataValidation(type="list", formula1=f'"{choices}"')
    ws.add_data_validation(dv)
    dv.add(f"{get_column_letter(col)}2:{get_column_letter(col)}{last}")

summary_start = last + 3
ws.cell(summary_start, 1, "PROJECT LEVEL PRODUCTION READINESS SUMMARY")
ws.cell(summary_start, 1).font = Font(bold=True, color="FFFFFF")
ws.cell(summary_start, 1).fill = PatternFill("solid", fgColor="17365D")
counts = Counter(row[6] for row in CASES)
summary = [
    ("Total identified modules", len(set(row[0] for row in CASES))),
    ("Total identified features", len(set((row[0], row[2]) for row in CASES))),
    ("Total test cases", len(CASES)),
    ("Total high-priority test cases", sum(1 for row in ws.iter_rows(min_row=2, max_row=last, values_only=True) if row[13] == "High")),
    ("Total critical test cases", sum(1 for row in ws.iter_rows(min_row=2, max_row=last, values_only=True) if row[14] == "Critical")),
    ("Total passed test cases", counts["PASS"]),
    ("Total failed test cases", counts["FAIL"]),
    ("Total blocked test cases", counts["BLOCKED"]),
    ("Total not-executed test cases", counts["NOT EXECUTED"]),
    ("Total automation-ready test cases", sum(1 for row in ws.iter_rows(min_row=2, max_row=last, values_only=True) if row[16] in {"Candidate", "Existing, blocked"})),
    ("Overall testing progress", f"{(counts['PASS']+counts['FAIL'])/len(CASES):.1%}"),
    ("Identified blockers", "3 failing unit tests on latest run; companion Web App absent; isolated GUI/editor fixture absent"),
    ("Critical production risks", "Plaintext saved password; HTTP authenticated traffic; unverified server, backup and load"),
    ("Final production readiness assessment", "NOT PRODUCTION READY"),
]
for offset, (label, value) in enumerate(summary, 1):
    ws.cell(summary_start + offset, 1, label)
    ws.cell(summary_start + offset, 2, value)
    ws.cell(summary_start + offset, 2).alignment = Alignment(wrap_text=True, vertical="top")
    ws.row_dimensions[summary_start + offset].height = 28
wb.save(OUT)
print(f"Created {OUT} with {len(CASES)} cases and one worksheet")
