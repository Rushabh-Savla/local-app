# Local desktop annotation client: production readiness assessment

Assessment date: 2026-12-22. Scope: this repository only. The companion Web App, its database, server deployment, and NAS host were not available for verification. No production application files were changed during this assessment.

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

Latest `python -m pytest -q` on this checkout (confirmed on two runs): **139 passed, 4 failed, 10 skipped**. The ten skipped cases require the companion Web App checkout. The workbook records 208 scenarios across 19 QA groups and 95 feature labels (these counts include testing areas such as accessibility and deployment); a single automated test can cover more than one scenario, so its case totals differ from pytest's test-function totals. Each workbook row records either- the observed result or the specific reason it was blocked or not executed. The initial run reproduced a fifth failure from a persistent `/dev/shm` test directory. The test fixture now uses a temporary RAM root. It passes without changing application logic. Evidence: `qa/evidence/pytest.xml` and `pytest.txt`; a second run is recorded separately.

| Defect | Related case | Severity / priority | Evidence, reproduction, expected and actual | Suggested resolution / status |
|---|---|---|---|---|
| DEF-001 | QA-001 | High / High | Run `python -m pytest -q`. `test_editor_expands_only_two_point_rectangles_when_reading` raises `ValueError` for a `StringIO` source with no filename. Expected rectangle conversion without failure. | Guard missing `file.name` before `Path.with_suffix`; Open |
| DEF-002 | QA-002 | High / High | Same command. `test_automatic_review_only_changes_a_matching_saved_annotation` returns true for an invalid sidecar. Expected false and unchanged bytes. | Enforce required sidecar fields before mutation; Open |
| DEF-003 | QA-003 | Critical / High | Inspect `desktop_app.py` `_save_credentials`: password is serialized as plaintext JSON and restored at startup. Expected credentials to be protected or password persistence to require explicit secure storage. | Use OS credential store or avoid persisting passwords; Open |
| DEF-004 | QA-004 | Critical / High | Current `.env` uses an `http://` server URL, while login sends credentials and token over HTTP. Expected authenticated traffic over TLS. | Enforce HTTPS in deployment and test certificate validation; Open |
| DEF-005 | QA-039 | Medium / Medium | Run `python -m pytest -q` twice. `test_assignment_launch_and_legacy_cache_without_preexisting_labels` fails on the second run with `FileExistsError` because its scope-derived `/dev/shm/nas_annotation_ram/workspaces/.../52` directory persists. Expected repeatable isolated test execution. | Temporary RAM root patched in both agent-creating unit tests; Resolved in test code |

### What these problems mean in everyday use

- **DEF-001, editor import:** A saved label file can contain a rectangle described by two opposite corners. The compatibility loader tries to infer an image filename even when the input has no filename, then crashes. In practice, importing certain label data could stop the review workflow before the annotator sees the image. The failing test uses an in-memory stream; a real editor file path may avoid this exact trigger, so the field impact needs confirmation.
- **DEF-002, incorrect automatic pass:** The pass function accepts an empty JSON object and adds a `checked` flag. An incomplete or unrelated label file could therefore be treated as reviewed. This can make review counts appear better than the actual annotation quality. The fix should require valid annotation structure and a matching image before changing any file.
- **DEF-003, readable saved password:** The app writes the entered password into JSON. Someone who can read that workstation file can recover the password; restrictive file permissions reduce exposure but do not encrypt it. Store the secret in the operating system credential store or stop saving it.
- **DEF-004, unencrypted server connection:** This workstation's `SERVER_URL` starts with `http://`. Login credentials and bearer tokens sent to that server are not protected by TLS on the network. Configure and validate HTTPS for the server and workstation before real use.
- **DEF-005, repeated test run failure:** A test creates the same RAM workspace path on every run and leaves it behind. The next run stops with “file already exists.” This was a test isolation defect, not proven user data loss. It is now resolved by using a temporary RAM root for these unit tests.

### Proposed changes, separate from findings

1. Validate sidecar structure and image identity before auto passing; add cases for empty, malformed, and mismatched JSON.
2. Guard the optional input filename in the rectangle loader; preserve the original JSON when a filename is unavailable.
3. Replace plaintext password persistence with an OS credential store or password reentry. Migrate or remove existing saved plaintext credentials safely.
4. Configure a TLS endpoint and reject or clearly flag insecure authenticated URLs in production configuration.
5. Completed in test code: isolate the RAM fixture. Both reruns give 139 passed, 4 failed and 10 skipped.

No application logic fixes were made. The requested restriction requires separate approval for application-code changes. The added QA tests use temporary files or mocked HTTP responses and never submit data to the configured server.

## Security, performance, and release decision

**NOT PRODUCTION READY.** The two failing review tests concern annotation integrity. Plaintext password persistence and an HTTP authentication endpoint are critical security blockers. The companion server, server database, role enforcement, backup/restore, load capacity, deployment monitoring, and end-to-end business flows could not be verified. The local test run is insufficient to establish production readiness. No destructive tests or production data changes were made.

Before release: resolve DEF-001 through DEF-004; run the integration suite with an isolated companion Web App and database; execute the workbook's remaining cases against a controlled staging environment; verify backup restore, authorization, load, NAS disconnect/reconnect, and telemetry. Application fixes require separate approval under the request's restrictions.

## Coverage limits

The workbook contains executable client-side scenarios and server contract scenarios derived from calls in this repository. It does not assert that the server implements undocumented rules. UI automation was not added because this run had no isolated display/editor fixture; API and activity integration automation already exists but requires the companion checkout. Cross browser testing is not applicable to this Tkinter client. No case is marked passed solely from code inspection.


## How to use the deliverables

- Open `Complete_Project_End_to_End_Test_Cases.xlsx`. It contains exactly one worksheet and 208 cases. Filter by module, priority or execution status. Seven secondary columns are hidden to keep the initial view simpler; unhide them to see all 22 requested fields. The summary is below the table.
- PASS means a check ran and its assertions passed. BLOCKED means required infrastructure is missing. NOT EXECUTED means the scenario has not been run. A mock API pass proves client handling only.
- The workbook has 138 PASS, 4 FAIL, 34 BLOCKED and 32 NOT EXECUTED rows. Pytest has 139 PASS, 4 FAIL and 10 skipped functions/parameter combinations. Counts differ because one case can map to multiple checks, and manual/server scenarios are additional rows.
- Existing QA-001 through QA-074 IDs are preserved. Every original automated test is represented either in those rows or as a named integration workflow. Original test assertions were retained.
- The module and feature totals are inventory labels, not a claim that 19 independent application services exist. This is one desktop application with supporting Python modules.

## Scope and phase record

The repository structure, source entry points, function inventory, configuration formats, API client, local schemas, launchers, existing tests and documentation were inspected before adding the HTTP matrix. See `qa/evidence/source_inventory.json` for source file/function locations. Binary icons and screenshots are documentation assets; virtual environments and Git internals are not application modules. A backup `agent.py.bak_nas_optimization_20261120_162331` is not an entry point.

Existing scenarios were retained, expanded with endpoint error checks and named business workflows, and rendered into a single worksheet. The existing workbook was present at the start. Execution evidence now replaces historical hard-coded pass/fail results when the workbook is rebuilt. This work improves the available client assessment; it does not complete missing staging execution.

The server is not implemented here. Registration, account verification, web pages, server roles and migrations cannot be inventoried fully from this checkout. The client documents annotator use; integration fixtures refer to ANNOTATOR and MANAGER. Their production authorization is unverified. Browser compatibility is not applicable to this Tkinter client. External payment and email features were not found.

## Detailed functionality and dependency map

Inputs, validations and behavior below describe implementation, not a successful runtime certification. The workbook provides success, failure and recovery scenarios. Each row is a family of related operations, with source functions providing the exact implementation boundary.

| Area / purpose | User action and inputs | Validation / business rules | API, storage and connected behavior | Failure and edge cases / release risk |
|---|---|---|---|---|
| Startup and configuration: prepare workstation | Launch GUI/CLI; URL, ROOT, editor executable, batch limit | Environment parsing expands home/variables; GUI validates configuration; CLI has its own parser | `desktop_app._load_env_file`, `validate_config`; `agent.main`; shell/PowerShell/batch launchers | Missing URL, invalid root, permissions, quoted paths, conflicting environment files; cross-OS startup unverified |
| Shortcuts: make app discoverable | Run setup scripts; desktop/app directory and icon paths | Locate app and Python; register app path | `setup_desktop_icon.py`; desktop entries and user configuration | Installation changes workstation files; not executed; Windows/macOS not available |
| Login: establish annotator session | Username, password, server URL; visibility toggle | GUI rejects missing fields; client expects `access_token` | `/auth/login`; saved credentials and token JSON | Incorrect credentials, malformed JSON/token response, offline, repeated click; plaintext password and HTTP are confirmed blockers |
| Session and account boundaries: preserve correct identity | Restart, logout, reauthenticate, change server | Activity scope binds server, username and saved token; 401 guard is used by assignments, manifest and activity sync | `_save_token`, `activity_scope`, `_request_for_session`; logout deletes token | Other API methods use direct HTTP calls, so shared 401 pause is not universal; account-switch UI and concurrent session changes need staging checks |
| Overview: understand workstation progress | Refresh counts, status and selected assignment | Recomputes state from assignment metadata and local files | `central_refresh_status`, `_update_workflow_state`, `_refresh_workstation_metrics` | Offline/stale server counts and local counts may differ; need reconciliation checks |
| Projects: find allocated work | Refresh, search and select assignment | Filters displayed project rows; maps dataset friendly names | `/assignments`, `/datasets`, manifest; `assignment_metadata` | Empty assignments, null project ID, unfamiliar status, unauthorized assignment; server filtering unknown |
| Download: obtain allocated images | Select original/rework queue and batch limit | Eligibility excludes accepted work; RAM estimate caps chunk at 250; ZIP members matched to assigned paths; destination containment checked | Manifest, bundle, individual image endpoints; RAM workspace and `local_items` | Bundle failure falls back to images; hash check is optional and uses response header for individual image; ZIP extraction does not validate manifest hashes; disk/RAM exhaustion unverified |
| NAS imports: recover existing labels | Configure mount and download assignment | Import only missing sidecars with shape list; preserve local file; normalize imagePath; reset checked=false | `_import_mounted_annotations`; mounted assignment images folder | Missing/invalid mount, nested paths, duplicate names, editor save race, hard-link support; actual NAS unavailable |
| NAS indicator: show server health | Automatic poll or refresh | Accepts status/state or connected; unknown/malformed data represented as status | `CentralNasStatusService`; snapshot, subscriber callbacks, backoff and stop event | Timeout, stale status, disconnected/reconnect, callback exception; full polling lifecycle not yet automated |
| Editor launch: open the right workspace | Annotate selected assignment | Discover editor executable; create runner and pass assignment/database/scope | `launch_xanylabeling`, `assigned_review_items`; external X-AnyLabeling 4.3.4 | Missing executable, spaces, empty assignments, null metadata; actual display/editor session unavailable |
| Editor compatibility: preserve labels | Open/save two-point rectangles, per-shape flags and metadata | Rectangle adapter converts legacy geometry; shape adapter separates boolean flags from other metadata | `install_rectangle_compatibility`, `install_shape_flag_compatibility` | Nameless input stream currently crashes; metadata round-trip unit check passes |
| Review checkpoint: approve inspected work | Save and advance; Passed shortcut; last image | Automatic review preserves failed state; writes checked field and commits reviewed pair | `mark_saved_annotation_passed`, `install_automatic_review`; SSD pair store | Empty object incorrectly accepted by helper; real editor behavior requires GUI verification |
| Local cache: remember progress | Fetch, mark downloaded/annotated/submitted, clear selected cache | Composite assignment/file keys; SQL parameters; manifest upsert preserves existing item state | `LocalAgentCache`; cached_manifests, local_items, sync_queue | Manifest removal/reassignment, stale states and reset consistency need checks; sync_queue schema exists but does not prove a working submission outbox |
| Activity watcher: record actual work | Edit, atomically replace or delete sidecar | Stable reads and checksum deduplication; valid ready shape requires labels and finite coordinates; optional image name must match | `observe_batch`, watcher and scanner; activity versions/events in one transaction | Partial writes, unsupported JSON, unchanged save, rename, path mapping collisions, observer shutdown; integration suite blocked |
| Activity synchronization: deliver history | Background delivery and reconnect | Up to 200 events; only sent event IDs processed in receipts; rejected events retained | `/annotation-activity/sync`; persistent outbox; snapshots stored as BLOBs | Partial receipt, duplicate replay, rejection, timeout, malformed receipt, token switch; real server idempotency not proven locally |
| Activity dashboard: explain progress | Select assignment and re-annotation filter; select rejection reason | Renders image versions, review status, counts and daily summary | `AnnotationActivityView`; local activity tables and datasets | Empty data, large data, long reasons, refresh races and count accuracy need display/staging |
| Daily review: hand off checked work | Inspect summary; confirm daily handoff or close editor | Baselines compare label signatures; one review per image/day; submitted date prevents duplicate daily counting | `ReviewHandoff`; review_baselines, review_daily_images; checked-only sync | Offline handoff must retain work; timezone/day rollover, unchanged labels, stale receipts and mid-edit cleanup need integration tests |
| Rework: repair returned labels | Open returned image and read rejection reason | Rejected items separated from original workspace; restore accepted copy if label missing | `sync_manifest_rework`, `_separate_returned_files`, `_restore_rework`; separate reannotation folder | Original batch preservation, repeat rejection, approval and rework round key handling unverified against server |
| SSD draft/archive: protect local work | Save draft, pass image, reopen/recover | Strip imageData; atomic fsync/replace; passed pair records image checksum and revision | `SsdArchiveStore`; ssd_drafts and ssd_passed_pairs | Local happy-path persistence passes; power loss, interrupted multi-file commit, full disk, corruption and stale archive revision need fault injection |
| Submission: upload annotations | Confirm sync; file ID, generation, key, content hash, JSON | Back up before send; bulk receipt count/error IDs checked; individual fallback for ordinary sync; checked handoff stops on failure | Single/bulk submissions; cache, archive and activity state updated after receipt | Stale ownership, invalid shapes, unknown receipt, ambiguous timeout; server transactions and replay remain unknown |
| Background declaration: intentional negatives | Explicit confirmation and reason; remaining IDs | Avoid treating existing annotation files as negatives; bulk request with single fallback | Background single/bulk APIs | Accidental empty-label negative, duplicate IDs, mixed ownership and partial failure require server tests |
| Completion: request manager approval | Finish batch after submission | Completion is separate from upload; returned result drives refresh | `/assignments/{id}/submit-completion` | Notification failure can follow a successful upload; UI success messaging must be checked against server/NAS evidence |
| Presence: maintain assignment lease | Heartbeat with device, active assignment and progress | Server is authority for lease generation | `/heartbeat`; no central lease DB here | Expired lease and ownership change require server tests; presence API existence does not prove a continuously running scheduler |
| Recovery and prefetch: continue work | Restart offline, recover drafts/pairs, fetch next eligible images | Scope and queue isolation; RAM sizing; restore archived images where available | `recover_assignment_state`, `maybe_prefetch_next_batch`, `BackgroundPrefetchWorker` | Shared `/dev/shm` root, multiple app instances, memory pressure, interrupted restoration and restart durability need controlled tests |
| Cleanup/reset: free workstation space | Confirm Clean Workspace or Reset Local Downloads | Delegates to `clean_workspace` with assignment/rework scope | Workspace files, local cache, archive cleanup flags and activity state | Confirmation does not establish unsent work is safe; test cleanup only in fixtures; concurrency and accidental discard remain risks |
| Logs/settings: troubleshoot and configure | View/copy/clear logs; change central or legacy values; open config | File parsing and config validation; legacy helpers dispatch scripts | Local logs, clipboard, config files; `manager_runner` / `run_script` | Legacy helper scripts are not in this checkout; those actions may fail. Redaction, long messages and clipboard behavior unverified |

## Database integrity assessment

There are 13 local tables listed above. Cache keys use assignment/file IDs; activity, review and archive keys generally also include account/server scope. No central user, assignment or annotation authority is stored locally. SQLite WAL is enabled by the cache connector. Activity version/outbox changes are transactional. SQL in reviewed persistence methods uses bound values.

No declared foreign keys were found in these local table definitions. Logical relationships must therefore be maintained by code; orphan cleanup and cross-account collisions need explicit tests. `local_items` and `cached_manifests` do not carry the activity scope, so account-switch behavior requires careful validation. Existing persistence tests demonstrate reopen and selected-assignment clearing only, not complete crash consistency, migration compatibility or concurrent writer capacity.

## Automation, execution and reproducibility

The new `tests/test_api_contract_matrix.py` uses pytest parametrization, `httpx.MockTransport` and separate JSON fixtures. It covers all 14 client operations with success, 400, 401, 403, 404, 409, 422, 500 and read-timeout responses: 126 executed checks. These assert paths, methods, headers, basic payload identity, response values/error propagation and request count. They do not assert that a server validates every payload field.

Existing unittest tests remain runnable through pytest. The only existing-test change isolates RAM directories in two unit tests. No business logic was changed. Tests create temporary files; the API matrix never reaches a network server. The companion integration class is skipped because its checkout is absent.

From the repository directory:

```bash
python -m pip install -r requirements_qa.txt
python -m pytest -q --junitxml=qa/evidence/pytest.xml
python qa/build_workbook.py
```

The test command currently returns nonzero because four defects remain open; the workbook build must still be run as a separate command. Installation log: `qa/evidence/qa_install.txt`. For a second run, change the XML filename to `pytest-repeat.xml`. To run the integration suite, follow `docs/annotation-activity.md` using a disposable companion checkout and temporary database; do not supply a production database URL.

## Security and performance: verified versus missing

Confirmed: fixture-based password exposure and configured non-TLS URL fail their checks. Session rejection/relogin and mocked endpoint error handling pass their assertions. Local path checks and parameterized SQL were inspected; inspection does not prove safety under all inputs. No cryptographic attack or real credential traffic was performed.

Not verified: server authorization, rate limiting, token revocation and expiry, secret-file permissions on every OS, log redaction, TLS/certificate deployment, path/symlink races, archive resource limits, dependency vulnerability scan, workstation installer trust and central database permissions. Requirements have lower bounds rather than a reproducible lock file. No dependency vulnerability verdict is given.

Performance remains unverified. Short unit-test duration is not a workload benchmark. The existing 3,000-image integration test is blocked. No supported concurrency, latency, queue-drain, memory or NAS throughput release targets were supplied. Agree measurable targets before load/stress acceptance. Use disposable data to measure client memory, UI responsiveness, backlog recovery, disk growth and server p95 latency under expected users; do not load the configured live service.

Operational checks still needed: clean install on supported OS/Python versions, tested deployment rollback, SQLite/workspace backup and restore, NAS outage recovery, editor crash/power-loss recovery, monitoring alerts and data retention. No CI workflow, formal recovery objective or tested backup procedure was found in the inspected project files.

## Final decision and remaining work

**NOT PRODUCTION READY** on current evidence. This is not a completed full-system certification. Four confirmed local checks fail, and important connected workflows remain blocked.

Release blockers are DEF-001 through DEF-004, followed by successful real-editor annotation/review, isolated client/server submission and rework workflows, server authorization and database-integrity checks, NAS reconnect/recovery, backup restoration and agreed capacity/monitoring gates. DEF-005 is resolved in test fixtures. Application fixes remain proposals requiring separate approval, as requested.

There is no claim of exhaustive dynamic coverage: 66 workbook scenarios remain blocked or unexecuted, and the companion implementation was unavailable. New findings during staging should extend the same worksheet and preserve existing case IDs.
