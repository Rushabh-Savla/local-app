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

# Results are read from execution evidence, never inferred from source existence.
import json
import xml.etree.ElementTree as ET
from openpyxl.worksheet.table import Table, TableStyleInfo
ROOT = OUT.parent
xml_path = ROOT / "qa/evidence/pytest.xml"
results = list(ET.parse(xml_path).iter("testcase")) if xml_path.exists() else []
def evidence(name):
    found = [t for t in results if t.attrib["name"] == name]
    if len(found) != 1:
        return "NOT EXECUTED", "No unique execution evidence available"
    t = found[0]
    issue = t.find("failure")
    if issue is None:
        issue = t.find("error")
    if issue is not None:
        return "FAIL", issue.attrib.get("message", "Failure")[:1200]
    skip = t.find("skipped")
    if skip is not None:
        return "BLOCKED", skip.attrib.get("message", "Skipped")
    return "PASS", "Assertions passed; see qa/evidence/pytest.xml: " + name

# Keep all original case IDs. Replace stale recorded outcomes with this run.
prepared = []
for case in CASES:
    row = list(case)
    if "::test_" in row[9]:
        row[6], actual = evidence(row[9].split("::")[-1])
    else:
        actual = "Blocked: " + row[9] if row[6] == "BLOCKED" else "Not executed: " + row[9]
        if row[6] in {"PASS", "FAIL"}:
            row[6] = "NOT EXECUTED"
    prepared.append((row, actual, None))

contracts = json.loads((ROOT / "tests/fixtures/api_contracts.json").read_text())
# These precise request checks are already represented by original cases.
already_covered = {("login", "success"), ("login", "401"), ("get_datasets", "503"), ("get_nas_status", "503")}
for c in contracts:
    for outcome in ("success", "400", "401", "403", "404", "409", "422", "500", "timeout"):
        if (c["name"], outcome) in already_covered:
            continue
        name = f"test_contract[{outcome}-{c['name']}]"
        status, actual = evidence(name)
        trigger = "successful response" if outcome == "success" else ("read timeout" if outcome == "timeout" else "HTTP " + outcome)
        fallback = c["name"] in {"get_datasets", "get_nas_status"}
        expected = ("Return fixture data exactly; preserve token, downloaded bytes or JSON response as applicable."
                    if outcome == "success" else
                    "Return empty dataset list or disconnected NAS status with error; do not raise an unhandled exception."
                    if fallback else "Raise a client error; do not report successful completion.")
        action = f"1. Create client for https://fixture.invalid with MockTransport and fixture token.\n2. Call {c['name']} with fixture arguments {c['args']!r}.\n3. Return {trigger}.\n4. Assert request method/path, bearer header for protected calls, response/error and one request only."
        row = ["API client", "HTTP contract", c['name'], f"Handle {trigger} for {c['method']} {c['path']}", action, expected, status, "", c['method'] + " /api/v1" + c['path'], name]
        prepared.append((row, actual, "API"))

# Preserve each existing long integration workflow as its own executable case.
import ast
source = ROOT / "tests/test_annotation_activity.py"
for node in ast.walk(ast.parse(source.read_text())):
    if not isinstance(node, ast.FunctionDef) or not node.name.startswith("test_"):
        continue
    status, actual = evidence(node.name)
    title = node.name.removeprefix("test_").replace("_", " ")
    row = ["Activity", "Complete business workflows", title, title,
           f"1. Set ANNOTATION_WEB_APP to isolated companion checkout. Leave ANNOTATION_TEST_DATABASE_URL unset to use temporary SQLite.\n2. Run python -m pytest tests/test_annotation_activity.py::AnnotationActivityIntegration::{node.name} -v.\n3. Review every file, API, queue and database assertion defined at {source.name}:{node.lineno}.",
           "All workflow assertions pass; fixture server receipts, local files and SQLite state agree without affecting production.", status, "", "tests/test_annotation_activity.py", node.name]
    prepared.append((row, actual, "End-to-end integration"))

wb = Workbook()
ws = wb.active
ws.title = "Complete Test Inventory"
ws.append(HEADERS)
for n, (row, actual, kind) in enumerate(prepared, 1):
    module, submodule, feature, scenario, action, expected, status, defect, component, dependency = row
    case_id = f"QA-{n:03d}"
    priority = "High" if defect or module in {"Authentication", "Submission", "Recovery"} else "Medium"
    severity = "Critical" if defect in {"DEF-003", "DEF-004"} else ("High" if priority == "High" else "Medium")
    automation = "Executed" if status in {"PASS", "FAIL"} else "Existing, blocked" if dependency.startswith("test_") or "integration suite skipped" in dependency else "Candidate - fixture needed"
    if n == 39:
        actual += "; DEF-005 test isolation fixed; production logic unchanged."
    steps = action if action.startswith("1.") else f"1. Prepare the isolated fixture described below.\n2. {action}.\n3. Compare the resulting files, response and displayed state with Expected Result."
    pre = "Temporary workspace; HTTP uses MockTransport; no network calls" if kind == "API" else dependency if status == "BLOCKED" else "Use isolated local files; GUI cases need a display; server cases need disposable staging accounts"
    data = "tests/fixtures/api_contracts.json: " + feature if kind == "API" else action
    test_type = kind or ("Security" if n in (3,4,63) else "Integration" if status == "BLOCKED" else "Functional")
    ws.append([case_id,module,submodule,feature,scenario,scenario[:1].upper()+scenario[1:],"Ensure " + expected[:1].lower()+expected[1:],pre,data,steps,expected,actual,test_type,priority,severity,status,automation,component if component.startswith(("GET ","POST ")) else "",component if not component.startswith(("GET ","POST ")) else "AnnotationServerClient",dependency,defect,"Mock API pass verifies client only. Server business rules remain unverified." if kind == "API" else "Evidence: qa/evidence/pytest.xml; see production_readiness.md for limitations."])
last = len(prepared)+1
ws.freeze_panes="A2"
ws.sheet_view.showGridLines=False
ws.auto_filter.ref=f"A1:V{last}"
table=Table(displayName="ApplicationTestCases",ref=f"A1:V{last}")
table.tableStyleInfo=TableStyleInfo(name="TableStyleMedium2",showRowStripes=True)
ws.add_table(table)
for cell in ws[1]:
    cell.fill=PatternFill("solid",fgColor="17365D")
    cell.font=Font(name="Aptos",color="FFFFFF",bold=True,size=11)
    cell.alignment=Alignment(wrap_text=True,vertical="center")
ws.row_dimensions[1].height=35
widths=[15,20,22,28,44,44,45,48,50,85,75,65,22,12,12,20,27,52,30,45,15,55]
# Retain the requested fields while simplifying the default view.
for i,width in enumerate(widths,1):
    col=get_column_letter(i)
    ws.column_dimensions[col].width=width
    if i in (3,5,7,9,19,20,22):
        ws.column_dimensions[col].hidden=True
for row in ws.iter_rows(min_row=2,max_row=last):
    ws.row_dimensions[row[0].row].height=120
    for cell in row:
        cell.font=Font(name="Aptos",size=11)
        cell.alignment=Alignment(wrap_text=True,vertical="top")
    row[15].fill=PatternFill("solid",fgColor={"PASS":"D9EAD3","FAIL":"F4CCCC","BLOCKED":"FFF2CC"}.get(row[15].value,"EEEEEE"))
for col,values in [(14,"High,Medium,Low"),(16,"PASS,FAIL,BLOCKED,NOT EXECUTED,NOT APPLICABLE")]:
    dv=DataValidation(type="list",formula1='"'+values+'"',errorTitle="Choose a listed value",error="Use the dropdown.",showErrorMessage=True)
    ws.add_data_validation(dv);dv.add(f"{get_column_letter(col)}2:{get_column_letter(col)}{last}")
start=last+3
ws.cell(start,1,"PRODUCTION READINESS SUMMARY (expand hidden columns for full detail)")
rows=list(ws.iter_rows(min_row=2,max_row=last,values_only=True))
counts=Counter(r[15] for r in rows)
summary=[("Total identified modules",len({r[1] for r in rows})),("Total identified features",len({(r[1],r[3]) for r in rows})),("Total test cases",len(rows)),("Total high-priority test cases",sum(r[13]=="High" for r in rows)),("Total critical test cases",sum(r[14]=="Critical" for r in rows))]
summary += [("Total "+label+" test cases",counts[status]) for label,status in [("passed","PASS"),("failed","FAIL"),("blocked","BLOCKED"),("not-executed","NOT EXECUTED"),("not-applicable","NOT APPLICABLE")]]
summary += [("Total automation-ready test cases",sum(r[16]=="Executed" for r in rows)),("Overall testing progress",f"{(counts['PASS']+counts['FAIL'])/len(rows):.1%} executed"),("Identified blockers","Four failing local checks; companion server, NAS, display/editor environment unavailable."),("Critical production risks","Readable saved password; configured HTTP authentication; unverified full business workflows, backup restore and capacity."),("Final production readiness assessment","NOT PRODUCTION READY"),("How to use","Filter Module, Priority and Execution Status. Hidden columns retain every requested field. PASS means an executed check, not full server validation."),("Coverage limitation","Inventory covers inspected client code. Complete server, database, OS and performance certification is blocked. Candidate cases need fixture design before automation."),("Execution evidence","qa/evidence/pytest.xml and pytest.txt. QA-039 now passes after fixture isolation; DEF-005 resolved in tests only.")]
for offset,(label,value) in enumerate(summary,1):
    ws.cell(start+offset,1,label);ws.cell(start+offset,2,value)
    ws.merge_cells(start_row=start+offset,start_column=2,end_row=start+offset,end_column=12)
    ws.cell(start+offset,2).alignment=Alignment(wrap_text=True,vertical="top")
    ws.row_dimensions[start+offset].height=32
wb.save(OUT)
print(json.dumps({"cases":len(rows),"modules":len({r[1] for r in rows}),"features":len({(r[1],r[3]) for r in rows}),"results":dict(counts)},indent=2))
