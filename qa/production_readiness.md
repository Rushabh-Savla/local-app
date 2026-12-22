# Local desktop annotation client: production readiness assessment

Assessment date: 2026-12-22. Scope: this repository only. The companion Web App, its database, server deployment, and NAS host were not available for verification. Existing staged edits in `activity.py`, `agent.py`, and `xany_checkpoint.py` were left intact.

## Architecture and inventory

Entry points are `desktop_app.py` (Tkinter GUI), `annotator_agent.agent` (CLI), and the shell, PowerShell, and batch launchers. `AnnotationDesktopApp` owns login, overview, projects, assignment workflow, activity view, logs, and settings. `AnnotatorAgent` coordinates server calls, download, workspace recovery, editor launch, submission, rework, and cleanup. `AnnotationServerClient` calls the companion REST service. `LocalAgentCache`, `AnnotationActivityStore`, `SsdArchiveStore`, and `ReviewHandoff` use local SQLite and workspace files. `CentralNasStatusService` polls server NAS status. `xany_checkpoint.py` adapts X-AnyLabeling review behavior. `watchdog` detects sidecar changes. The server's database schema and authorization rules are outside this repository.

| Module | Features and purpose | Inputs and validation | API / persistence | Dependencies and material risks |
|---|---|---|---|---|
| Configuration and launch | Parse `.env` and `config.env`; validate paths and launch editor/client | URL, root, remote, dataset, editor path; local config validation | Local files | Machine specific paths; deployment consistency unverified |
| Authentication | Login, saved session, logout, 401 pause | Username/password; required by GUI | `POST /auth/login`; token and credentials JSON | Plaintext saved password; HTTP server URL |
| Overview and projects | Status, assignment list, dataset labels, selection/search | Assignment ID and search text | `GET /assignments`, `/datasets`, `/manifest` | Server response and role filtering unverified |
| NAS and download | NAS status, bundle/image download, import missing labels, prefetch | Mount root, assignment path, hashes, free memory | `GET /nas/status`, `/bundle`, `/images/{id}`; local cache/workspace | GVFS path configured; mount and permissions unverified |
| Annotation editor and review | Launch X-AnyLabeling, pass checked sidecars, failed review, daily handoff | JSON sidecars, imagePath, shapes, checked state | Workspace, SQLite review tables | Two current unit failures; editor GUI unavailable |
| Archive and recovery | Drafts, passed pairs, atomic writes, resume, cleanup | Assignment scope and revision hashes | SQLite and SSD archive | Disk full/power loss not exercised |
| Activity | Watch JSON changes, version, queue, sync, dashboard, rework | Sidecar JSON and server receipts | `POST /annotation-activity/sync`; SQLite activity tables | Ten integration tests skipped without Web App |
| Submission | Single/bulk annotations, background declarations, completion | Ownership generation, file IDs, hashes, idempotency keys | `POST /submissions`, `/submissions/bulk`, `/submissions/background`, `/submissions/background/bulk`, `/assignments/{id}/submit-completion` | Atomicity and authorization require server verification |
| Presence | Assignment heartbeat and lease | Device identifier, assignment and progress | `POST /heartbeat` | Server lease policy unverified |
| Logs and settings | Display/copy/clear logs; edit central and legacy configuration | User entered configuration | Local files | Sensitive information in logs unverified |

Local SQLite tables: `cached_manifests`, `local_items`, `sync_queue`, `activity_device`, `activity_assignments`, `activity_images`, `activity_versions`, `activity_submitted_copies`, `activity_events`, `review_baselines`, `review_daily_images`, `ssd_drafts`, and `ssd_passed_pairs`. Relationships are generally keyed by scope, assignment ID, and image ID; the central database is not in this checkout.

## Workflows

1. Launch reads machine configuration, creates local agent state, and checks server/NAS status. Login sends credentials to the server and saves a token. The GUI also saves the password locally.
2. The annotator selects an assigned project, fetches its manifest and bundle/images, and stores a local workspace and manifest cache. Missing JSON labels may be imported from the configured NAS mount; local labels take precedence.
3. X-AnyLabeling edits sidecars. Passing an image updates its review flag. The file watcher records versions and activity events; archives preserve drafts and passed image/JSON pairs.
4. Sync submits checked annotations or background declarations with assignment ownership data. Server receipts drive local submitted state. Activity events can be retried after offline periods. Completion is a separate API call.
5. Rejected items return to a separate rework workspace. Daily review handoff and restoration preserve prior submissions where possible. Logout removes the saved token; the saved password path needs separate review.

## Evidence and defects

Latest `python -m pytest -q` on this checkout: **12 passed, 5 failed, 10 skipped**. The ten skipped cases require the companion Web App checkout. The workbook records 74 distinct scenarios; a single automated test can cover more than one scenario, so its case totals differ from pytest's test-function totals. Each workbook row records either the observed result or the specific reason it was blocked or not executed. A prior run had 5 passed, 2 failed, and 10 skipped; the additional workspace failure appeared when a test reused a persistent `/dev/shm` directory from the prior run.

| Defect | Related case | Severity / priority | Evidence, reproduction, expected and actual | Suggested resolution / status |
|---|---|---|---|---|
| DEF-001 | QA-001 | High / High | Run `python -m pytest -q`. `test_editor_expands_only_two_point_rectangles_when_reading` raises `ValueError` for a `StringIO` source with no filename. Expected rectangle conversion without failure. | Guard missing `file.name` before `Path.with_suffix`; Open |
| DEF-002 | QA-002 | High / High | Same command. `test_automatic_review_only_changes_a_matching_saved_annotation` returns true for an invalid sidecar. Expected false and unchanged bytes. | Enforce required sidecar fields before mutation; Open |
| DEF-003 | QA-003 | Critical / High | Inspect `desktop_app.py` `_save_credentials`: password is serialized as plaintext JSON and restored at startup. Expected credentials to be protected or password persistence to require explicit secure storage. | Use OS credential store or avoid persisting passwords; Open |
| DEF-004 | QA-004 | Critical / High | Current `.env` uses an `http://` server URL, while login sends credentials and token over HTTP. Expected authenticated traffic over TLS. | Enforce HTTPS in deployment and test certificate validation; Open |
| DEF-005 | QA-039 | Medium / Medium | Run `python -m pytest -q` twice. `test_assignment_launch_and_legacy_cache_without_preexisting_labels` fails on the second run with `FileExistsError` because its scope-derived `/dev/shm/nas_annotation_ram/workspaces/.../52` directory persists. Expected repeatable isolated test execution. | Give the test a unique scope or clean its own fixture workspace; Open |

### What these problems mean in everyday use

- **DEF-001, editor import:** A saved label file can contain a rectangle described by two opposite corners. The compatibility loader tries to infer an image filename even when the input has no filename, then crashes. In practice, importing certain label data could stop the review workflow before the annotator sees the image. The failing test uses an in-memory stream; a real editor file path may avoid this exact trigger, so the field impact needs confirmation.
- **DEF-002, incorrect automatic pass:** The pass function accepts an empty JSON object and adds a `checked` flag. An incomplete or unrelated label file could therefore be treated as reviewed. This can make review counts appear better than the actual annotation quality. The fix should require valid annotation structure and a matching image before changing any file.
- **DEF-003, readable saved password:** The app writes the entered password into JSON. Someone who can read that workstation file can recover the password; restrictive file permissions reduce exposure but do not encrypt it. Store the secret in the operating system credential store or stop saving it.
- **DEF-004, unencrypted server connection:** This workstation's `SERVER_URL` starts with `http://`. Login credentials and bearer tokens sent to that server are not protected by TLS on the network. Configure and validate HTTPS for the server and workstation before real use.
- **DEF-005, repeated test run failure:** A test creates the same RAM workspace path on every run and leaves it behind. The next run stops with “file already exists.” This is a test isolation defect, not proven user data loss. Give each test a unique scope and clean only its own fixture.

### Proposed changes, separate from findings

1. Validate sidecar structure and image identity before auto passing; add cases for empty, malformed, and mismatched JSON.
2. Guard the optional input filename in the rectangle loader; preserve the original JSON when a filename is unavailable.
3. Replace plaintext password persistence with an OS credential store or password reentry. Migrate or remove existing saved plaintext credentials safely.
4. Configure a TLS endpoint and reject or clearly flag insecure authenticated URLs in production configuration.
5. Isolate the `/dev/shm` test fixture and clean it after each run. Add a repeated-run check.

No application logic fixes were made. The requested restriction requires separate approval for application-code changes. The added QA tests use temporary files or mocked HTTP responses and never submit data to the configured server.

## Security, performance, and release decision

**NOT PRODUCTION READY.** The two failing review tests concern annotation integrity. Plaintext password persistence and an HTTP authentication endpoint are critical security blockers. The companion server, server database, role enforcement, backup/restore, load capacity, deployment monitoring, and end-to-end business flows could not be verified. The local test run is insufficient to establish production readiness. No destructive tests or production data changes were made.

Before release: resolve DEF-001 through DEF-004; run the integration suite with an isolated companion Web App and database; execute the workbook's remaining cases against a controlled staging environment; verify backup restore, authorization, load, NAS disconnect/reconnect, and telemetry. Application fixes require separate approval under the request's restrictions.

## Coverage limits

The workbook contains executable client-side scenarios and server contract scenarios derived from calls in this repository. It does not assert that the server implements undocumented rules. UI automation was not added because this run had no isolated display/editor fixture; API and activity integration automation already exists but requires the companion checkout. Cross browser testing is not applicable to this Tkinter client. No case is marked passed solely from code inspection.
