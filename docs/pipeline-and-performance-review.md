# Local app: data pipeline, performance and exception review

Reviewed: 2026-12-24. Goal: reliable local annotation on limited workstation resources. This is a source review plus isolated local checks, not a production redesign or a measured hardware capacity certification. Application code was not changed.

## Evidence and limits

- Inspected the GUI workflow, agent modules, API calls, SQLite schemas, storage/recovery, editor hooks, launch/configuration scripts, diagnostics, existing tests and project documentation. Static GUI layout and shortcut setup are peripheral to the data path.
- `python3 -m pytest -q`: **149 passed, 2 failed, 10 skipped**, 1.55 seconds in this environment. The two failures are plaintext password persistence and HTTP configuration. Ten integration tests require the companion Web App checkout.
- The project `.venv/bin/python` does not contain pytest; the run above used the system `python3`. These results do not establish that every environment has identical installed versions.
- Isolated temporary-file probes reproduced deletion of a newer SSD revision by an older receipt, and selection of one image even when it exceeds the calculated memory budget. No configured server calls or real assignment submissions were made for these probes.
- No live GUI/editor session, server/NAS load test, real image workload benchmark, disk-full injection or power-loss test was performed. Server and NAS implementations are outside this repository. Their internal database/write pipeline cannot be verified here.
- The older `qa/production_readiness.md` is already locally modified and was left untouched. Its historical editor failures are not current failures in this test run.

## 1. Components and ownership

| Component | Responsibility | Main implementation |
|---|---|---|
| Launcher/configuration | Select Python, load device settings, start GUI | `run_gui.sh`, `run_gui.bat`, `workstation.py` |
| Desktop interface | Login, select assignment, download, launch, review, submit, show progress | `desktop_app.py` |
| Agent | Coordinate manifest, files, archive, editor and submissions | `annotator_agent/agent.py` |
| HTTP client | Authenticate and call central REST APIs | `annotator_agent/api_client.py` |
| Local cache | Manifest metadata and coarse download/submission states | `annotator_agent/local_cache.py` |
| Activity tracking | Watch JSON saves, record events, deliver events and display history | `activity.py`, `activity_view.py` |
| Durable storage | Draft JSON, Passed image/JSON pairs, recovery metadata | `storage.py` |
| Editor adapter | Compatibility conversion, save hooks, automatic review and SSD commits | `xany_checkpoint.py` |
| Review handoff | Label baselines, daily review counts and acknowledged cleanup | `review.py` |
| NAS status | Single status poller, last-known state and backoff | `nas_status.py` |

The central platform remains the authority for assignment ownership, lease generation, acceptance and reviewer decisions. The local database is a cache and recovery aid. A local Passed flag is distinct from a central reviewer approval. Activity-event synchronization is also distinct from submitting annotation JSON.

## 2. End-to-end data flow

```mermaid
flowchart TD
    A[Launcher and device configuration] --> B[Tkinter desktop and local agent]
    B --> C[Login to central API]
    C --> D[Assignments and manifest]
    D --> E[Stream image and label ZIP]
    E --> F[Active editing workspace]
    N[Optional mounted NAS labels] --> F
    F --> G[X-AnyLabeling editor]
    G --> H[JSON sidecar saves]
    H --> I[SSD draft archive]
    H --> J[Activity watcher and SQLite events]
    J --> K[Activity sync endpoint]
    G --> L[Passed checkpoint: SSD image and JSON pair]
    L --> M[Checked-image submission]
    H --> O[General saved-label submission]
    M --> P[Central submission API receipt]
    O --> P
    P --> Q[Local acknowledged state and cleanup]
    Q --> R[Next batch or completion request]
    D --> S[Returned images in reannotation workspace]
    S --> G
    I --> F
    L --> F
```

### Startup and authentication

1. `run_gui.sh` selects an available Python, preferring the project environment. It may install client dependencies at startup if imports fail; that can cause a long first launch. The Windows GUI launcher does not have the same installation check.
2. `workstation.load_environment()` loads `.env` into the process and expands paths. GUI editor configuration can also fall back to legacy `config.env`.
3. The app initializes Tkinter state, SQLite, archive directories, an HTTP client, activity workers, NAS polling and background prefetch.
4. Login posts username/password to `/api/v1/auth/login`. The token is written below ROOT in `state/agent_token.json`. The GUI also saves username/password in project-local `.app_credentials.json` as plaintext.
5. Activity scope is derived from server URL and username, with a check that the active token matches the saved session. Activity and editing paths are scoped to this identity. The older `local_items` and `cached_manifests` tables lack this scope in their primary keys.

### Assignment discovery and download

1. `/api/v1/assignments` supplies tasks; `/api/v1/datasets` supplies friendly names. Manifest requests supply assigned image IDs, relative paths, sizes, ownership generation and workflow information.
2. Manifest state is registered in activity tables and cached locally. Rejected work is separated into a reannotation workspace.
3. `fetch_batch()` recovers eligible durable work, calculates an approximate batch limit and requests `/assignments/{id}/bundle` with annotations and an original/rework queue selection.
4. ZIP bytes stream in 512 KiB chunks into a temporary bundle under the RAM root. This avoids loading the complete ZIP into a Python bytes object. The ZIP still occupies filesystem capacity, which is RAM on Linux's default workspace.
5. Extraction accepts only manifest-mapped member names, checks destination containment, stages each file and preserves existing local files. Imported labels are reset to unchecked. ZIP file sizes/counts are not independently constrained to the chosen batch or verified against manifest checksums.
6. If the bundle fails or leaves missing files, the agent attempts individual image requests. Those load a complete image into memory; their optional `X-File-Hash` header is checked. Individual writes are direct rather than atomically staged.
7. If configured, the NAS mount fills missing JSON labels. The editor's `imagePath` is normalized, baselines are captured, and images are hashed again to update local download state.

`fetch_batch()` returns total mapped images available in the workspace, not strictly the number newly downloaded. Some GUI messages describe that total as a newly downloaded count. Streaming progress is percentage-based but the GUI labels its arguments as image counts.

### Editing, saves and Passed checkpoints

1. The app launches the separately installed X-AnyLabeling process through `xany_checkpoint.py` for an authenticated assignment when its Python launcher is discoverable.
2. JSON annotations live beside images in the active workspace. Editor adapters convert legacy rectangles and preserve per-shape metadata.
3. Save hooks write a durable SSD draft with embedded `imageData` removed. They compute image checksums and update SQLite. Both a label-file hook and a widget-save hook may execute on a normal save.
4. Navigating forward can automatically pass the previous saved image. Explicit Passed is available for the current/final image. The adapter preserves failed review state in its normal eligibility checks.
5. Passing writes the original image and cleaned JSON to the SSD archive using temp files, fsync and rename, then records a Passed pair and changes the active sidecar's checked flag.
6. Activity workers observe stable JSON saves, derive metadata, record events and deliver batches of up to 200 events. Submission snapshots are compressed into SQLite separately. Routine activity observation records checksums/metadata/events; it is not a full-content backup of every intermediate draft.

Durable file writing is useful existing protection. Two individually atomic files plus a database transaction are not one atomic transaction across all three objects, so interrupted commits still need reconciliation.

### Submission, cleanup and rework

1. Checked handoff selects checked labels, prefers an SSD Passed JSON when available, snapshots the submitted bytes and creates local backup JSONs. General submission can submit saved sidecars without requiring checked=true.
2. Payloads include assignment/file identity, ownership generation, content hash and an idempotency key derived from annotation content and rework round.
3. Checked submissions are sent in chunks of 200. General submission builds one payload for all candidate annotations. Bulk receipts are checked against counts and validation failures.
4. General submission falls back to individual requests on any bulk exception. Checked submission stops and reports pending work. Server-side idempotency remains necessary if the server commits but the response is lost.
5. Accepted work updates cache/activity state and triggers cleanup of RAM pairs and SSD Passed pairs. There are revision-safety defects in this cleanup; see the priority findings below.
6. Completion approval is a separate API request. The local client cannot prove a NAS write occurred merely because a submission API returned success, despite some GUI success text claiming NAS synchronization.
7. Manifest polling detects rejected work and moves/restores it into the reannotation queue. New submissions include a rework-specific idempotency suffix.

### Restart and offline behavior

Activity events persist and retry with backoff; assignments can be reopened from locally registered metadata in some flows. SSD drafts and Passed pairs support recovery. Draft image bytes may need to be downloaded again, so draft restoration after loss of the RAM workspace is not fully offline.

General annotation submission is not a complete automatic offline outbox: `sync_queue` is defined but no enqueue/drain implementation uses it. Failed annotation submissions normally require a user retry. The GUI's shutdown stops workers but does not fully join/drain them or close the HTTP client, and it does not coordinate a still-running editor session.

## 3. Where data is stored

| Location | Contents | Resource and recovery implications |
|---|---|---|
| `.env`, `config.env` | Device and legacy configuration | Two configuration paths can disagree |
| Project `.app_credentials.json` | Saved username/password | Plaintext password; excluded from review output |
| `ROOT/state/agent_token.json` | Saved token and identity | Keep private; current writes are not atomic |
| `ROOT/state/agent_cache.db` and WAL files | Cache, activity, review and archive metadata | Local SSD recommended; one SQLite DB shared by several threads/processes |
| `/dev/shm/nas_annotation_ram/workspaces/<scope>/<assignment>` | Active images and JSONs on Linux | Consumes RAM/tmpfs; lost on reboot |
| `/dev/shm/nas_annotation_ram/reannotation/<scope>/<assignment>` | Returned active work | Same RAM and restart considerations |
| `ROOT/ram_workspace/...` | Active workspace fallback on other platforms | Disk-backed despite its name |
| RAM-root `bundles/` | Download ZIPs | Coexists with extracted images during download |
| `ROOT/batches/ssd_archive/<scope>/.../drafts` | Durable draft sidecars | Images may need a server download during recovery |
| Same archive under `passed/` | Durable Passed images and JSONs | Current implementation removes them after acknowledgement |
| `ROOT/backups/<scope>/<assignment>/<image>/<hash>.json` | Submission/rework snapshots | No automatic retention policy found |
| SQLite submitted-copy and event tables | Compressed submissions, activity history and pending events | History grows over workstation lifetime |

## 4. Changes to prioritize

### P0: protect unsent work before performance tuning

| Finding and evidence | Required change | Validation |
|---|---|---|
| `agent.py:826` unconditionally deletes RAM files after acknowledgement, before `review.remove_submitted()` can perform its hash check. A save during an upload can be removed even though that newer save was never submitted. | Remove unconditional cleanup. Delete only the exact acknowledged revision after checking current content under coordinated ownership. Treat editing during upload explicitly. A Python thread lock alone cannot lock out the external editor process. | Block a mock upload, save a newer sidecar, release the old receipt; the newer revision must remain pending and recoverable. |
| `storage.py:306` accepts `revision_hash` but never checks it before deleting the current SSD pair. A temporary-file probe committed revision A, replaced it with B, then acknowledged A: B's JSON and row were both deleted. | Compare the acknowledged revision with the current stored revision before deleting. Serialize per-image archive writes and cleanup across the editor and desktop processes, or use immutable revision paths and conditional metadata transitions. | The exact A/B/old-receipt case must preserve B's files and database row. |
| `recover_assignment_state()` loads all unsubmitted Passed rows without applying the provided items filter, queue filter or resource budget. Archive table keys omit original/rework even though directories differ. | Filter recovery to current assigned IDs/queue; bound restored bytes; make queue/revision identity explicit. | Restore an assignment with both queues, changed allocation and an archive larger than the active budget. |
| Download exceptions are broadly caught; if old images remain, a failed refresh can still return a positive workspace count. Individual downloads write directly and trust existing file presence later. | Return newly fetched/existing/failed counts separately; atomically stage every download; verify size and checksum when available before marking downloaded. Surface partial failure. | Simulate interrupted individual writes, corrupt ZIP members and bundle errors with old images present. |
| Plaintext password storage and HTTP authentication are current failing tests. | Stop saving passwords or use an OS credential store; enable an actual TLS server endpoint before changing the URL to HTTPS. | Verify no persisted password and successful authenticated traffic with certificate validation. |

### P1: largest likely performance improvements

1. **Default to an SSD editing workspace on low-memory devices.** `ram_root_dir()` always chooses writable `/dev/shm` on Linux. Add an explicit workspace mode and capacity-based fallback. A RAM disk competes with image decoding and model memory; its speed benefit must be measured against an SSD. Keep durable SSD drafts either way.
2. **Apply one global active-byte budget.** `compute_ram_batch_limit()` caps an incoming chunk at 250, uses compressed image bytes times three, and always allows at least one image. This does not cap all resident assignments or repeated prefetch. A probe with 1 MiB available and a 100 MiB image still returns one. Reserve ZIP/staging capacity, current workspace bytes, decoded image buffers, editor/model RSS and OS headroom. Return an insufficient-capacity result or switch to SSD when one image cannot fit. A 6000×4000 RGB decode alone is about 68.7 MiB regardless of JPEG file size; real editor buffers can add more.
3. **Use one download scheduler.** Background downloader polls every 15 seconds; the GUI separately starts prefetch every 30 seconds; manual fetch is another path. Their locks are independent and same-assignment bundles share a filename. Add one shared operation coordinator with per-assignment/queue exclusion, unique temp names and cancellation. `step_size=100` is stored but unused; it does not constrain the actual prefetch size.
4. **Reduce continuous scanning.** Activity reconciliation enumerates registered assignments and mapped files every 0.5 seconds despite native watchdog events. Keep native events as the fast path, debounce changed paths, cache mapping metadata, and use slower reconciliation that backs off when idle. A starting experiment is 10–30 seconds for active reconciliation and 30–60 seconds when idle; retain polling fallback for unsupported filesystems.
5. **Remove expensive work from GUI threads.** Editor launch/recovery and general submit enumeration run synchronously in Tk callbacks; recovery may download draft images. Fallback assignment lookup can also make HTTP calls in Tk callbacks. In the Qt process, save/pass/navigation hooks hash whole images and perform fsync/SQLite synchronously. These are direct sources of visible pauses. Use bounded workers for heavy preparation and archive work, preserve immediate label snapshots, and only show Passed/durably saved after the durable commit succeeds. Keep Tk/Qt widget updates on their owning UI threads.
6. **Avoid duplicate image work.** Two save hooks can hash the same immutable image and persist the same draft. Cache a verified image checksum by stable identity and file signature; route each annotation revision through one durable-save operation. `commit_passed_pair()` reads the entire image into memory and rewrites it on repeated passes; stream file copying/hashing and reuse already verified immutable archive images. Keep fsync for durability.
7. **Bound uploads by serialized bytes as well as item count.** General submission currently buffers all annotations into one payload; 200 checked polygon JSONs can also be large. Build small batches incrementally. Avoid per-file network fallback for permanent validation/authentication failures, and use bounded retries only for transient failures.
8. **Coalesce manifest/status refresh.** Assignment refresh fetches a manifest for each task; rework worker repeats all registered tasks every 30 seconds; both prefetch paths fetch manifests, with fetch requesting one again. Cache manifests briefly, prioritize the active task, coalesce in-flight requests and stop polling completed tasks. Use conditional requests/deltas only if the server supports them.

### P2: keep long-running workstations responsive

- Scope the legacy cache by server/user, reconcile removed manifest items, and batch local receipt updates into a transaction rather than opening multiple connections per accepted image. Keep WAL on local storage. Measure actual query plans before adding indexes; likely candidates are pending items ordered by assignment/state/ordinal.
- Add pagination or windowing to activity rows. The view currently queries and loops over every allocated row every two seconds while visible. It already avoids updating unchanged tree rows, which is useful; the full query/render loop still scales with assignment size and event history.
- Add bounded log text and rotating diagnostic files. Two GUI text widgets append indefinitely; `central_log()` also calls `update_idletasks()` on every message. Batch UI log updates and throttle download progress to avoid callback floods.
- Add an explicit retention policy for acknowledged events and redundant backup versions. Preserve pending/rejected events, unsent revisions and recovery dependencies; do not simply delete old files by age. Schedule maintenance while idle.
- Replace peak app-only RSS and load-average-derived CPU labels with actual current workstation measurements. Current metrics omit editor/model RAM and tmpfs usage; load average is not process CPU percentage, and `ru_maxrss` is peak rather than current RSS. On Linux the displayed free space may be tmpfs free space rather than SSD archive headroom.
- Install dependencies during setup, not normal launch. Pin a tested client dependency set and verify the chosen Python/environment. Keep the editor in its separate environment; a GUI framework rewrite is not needed for these improvements.
- Resolve or hide legacy controls referencing scripts absent from this checkout. Use one configuration loader for GUI/CLI/launchers; do not suggest `BATCH_SIZE` or workspace environment toggles as working GUI fixes before wiring them into agent construction.
- `send_heartbeat()` exists but no caller was found. If the server requires heartbeat renewal for assignment leases, implement a lightweight renewable heartbeat with the actual server policy; otherwise remove misleading assumptions about automatic lease maintenance.

## 5. Exception handling and recovery contract

Existing strengths: finite HTTP timeouts, optional image-hash verification, ZIP member allowlisting/path containment, stable-file observation, SQLite transactions/WAL, atomic durable archive writes, content-based idempotency keys, bulk receipt checks, activity delivery backoff, NAS status backoff and visible editor abnormal-exit handling.

| Failure | Current behavior / limitation | Target local behavior |
|---|---|---|
| Network down or timeout | Activity retries automatically; submissions normally need manual retry; broad bulk fallback may multiply requests | Keep exact revision pending; bounded exponential backoff with jitter for transient errors; show retry state and support cancel |
| Expired token | Shared 401 rejection guard is used by assignments, manifests and activity, but many API methods and NAS polling bypass it | Route authenticated calls through one session-aware request layer; pause all affected work and request sign-in once |
| Account/server changes during work | Activity delivery snapshots credentials; general fetch/submission paths do not consistently do so | Bind every operation to immutable session/assignment identity; discard stale UI results and stop before subsequent writes under a changed session |
| Disk or tmpfs full | No complete preflight or capacity reservation; some hook errors only print warnings | Keep previous good revision, report whether the latest save is durable, release staged files, and resume safely after space is restored |
| Invalid JSON or geometry | Parsing exists; activity metadata validation is stricter than the basic Passed helper; unchecked saved labels can use the general path | Apply consistent task-aware validation before pass/submission; report offending file; represent intentional empty/background work explicitly |
| SQLite contention | Connections can wait up to 30 seconds; multiple writers include editor process | Bound writes and transactions, avoid UI-thread DB waits, retry only transient lock errors and preserve pending work |
| Crash or power loss | SSD drafts/pairs help; RAM vanishes; multi-file/DB commits can be interrupted | Startup reconciliation validates hashes, completes/rolls back interrupted commits, and restores a bounded active set |
| App closed during editor/upload | Worker stop is incomplete; daemon threads may be abandoned; editor can outlive the app | Cancel new work, finish or record durable snapshots, drain acknowledgements, join workers and close HTTP/DB resources within a bounded shutdown flow |
| NAS unavailable | Status/backoff exists; some GUI paths block operations using the indicator | Preserve local editing; let submission follow the actual API/storage contract; distinguish API receipt from confirmed NAS persistence |
| Completion request fails | Some paths log and still show success for the upload | Track uploaded and completion-requested states independently; retry the pending completion transition |

Catch expected errors at the operation boundary with a specific recovery action. Retain broad catches only around long-lived worker loops, with logging and visible degraded state. Unhandled Tk callback errors also need a central diagnostic handler. Exception suppression should never imply the latest edit was durably saved.

## 6. Small implementation sequence and acceptance measurements

1. **Data safety:** revision-aware RAM/SSD cleanup, archive identity/recovery filtering, atomic verified downloads and cross-session guards. Add focused race/recovery regression tests.
2. **Resource control:** SSD default/mode selection, one prefetch coordinator, global byte budget, bounded upload batches and capacity failure handling.
3. **Responsiveness:** move blocking Tk work out of callbacks; consolidate Qt save/archive hooks without weakening durability; event-first monitoring and coalesced requests.
4. **Long-running stability:** scoped cache, retention, paginated activity, bounded logs, consistent request policy, graceful shutdown and accurate metrics.

Before/after measurements should use the same target low-spec workstation, real image dimensions/formats and representative label complexity. Include manual annotation with no model, and a separate run with the actual auto-labeling model if used. Package type alone does not establish model resource consumption.

Record cold/warm launch to usable UI; download time/bytes and request count; image-open/navigation/save/pass p50 and p95 latency; Tk/Qt event-loop delays; current desktop/editor/model RSS; tmpfs high-water use; SSD archive/free space; idle and active CPU; submission latency; and pending queue growth during offline operation.

Suggested acceptance targets to agree and validate, not measured claims: no multi-second UI stalls from client I/O; common UI feedback within 100 ms; no new full-workspace scan storm while idle; active storage stays within the configured budget; and zero loss of a newer unsent revision in timeout, retry, concurrent-save, disk-full and restart tests. Set image-open/model latency targets only after baseline measurements on the actual workload. No architecture can guarantee zero image-loading delay on every device.

The changes fit the existing Tkinter + Python + SQLite architecture. A local Redis service, message broker, container stack or replacement UI framework is unnecessary for this goal.
