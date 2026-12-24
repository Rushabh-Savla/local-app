# Local client: cross-device progress and exact revision submission

Implementation checkout: `/home/easemyai/local-app-progress-fix`, branch
`fix/local-cross-device-progress`. Original checkout:
`/home/easemyai/local-app`, branch `dev_v1_1`. The original dirty files and
untracked files were copied into the isolated checkout before implementation;
the original checkout and its credentials/workspaces were not changed.

Backend contract: `/home/easemyai/datanexus-progress-fix/docs/implementation/cross-device-annotation-progress.md`,
branch `fix/cross-device-progress`. Backend source is not modified by this change.

## Changed files

| Files | Purpose |
| --- | --- |
| `annotator_agent/revisions.py` | Additive scoped journal, migration inventory, frozen operations/receipts and workspace context |
| `annotator_agent/workflow.py` | Exact submission/reconciliation and inventory-verified concrete-ID downloads |
| `annotator_agent/activity_delivery.py` | Enrolled-device activity adaptation and per-event receipts |
| `annotator_agent/agent.py`, `api_client.py` | Stable identity, captured sessions, backend protocol integration |
| `annotator_agent/storage.py`, `xany_checkpoint.py` | Retained source/Passed revisions and non-destructive acknowledgment |
| `annotator_agent/activity.py`, `activity_view.py`, `review.py` | Retained-work monitoring, generation provenance, backend counters and separate daily counts |
| `annotator_agent/local_cache.py` | Private database permissions; legacy tables remain intact |
| `desktop_app.py` | Backend progress, stale/conflict display, guarded callbacks and retention controls |
| `tests/test_revision_protocol.py`, `test_progress_ui.py`, `test_progress_backend.py` | New preservation, protocol, UI and real-backend tests |
| `tests/test_review_checkpoint.py` | Update stable-user-ID and nullable-project contract fixtures |
| `scripts/test_progress_backend.sh`, `qa/progress-evidence/` | Reproducible disposable runner and evidence |

The pre-existing single-editor guard, QA report edits, pipeline review and editor
guard tests were carried forward. They are not newly authored changes for this task.

## Safety and persistence

All annotation submission now uses `/api/v1/submissions/revisions/bulk` and
`/api/v1/submissions/revisions/reconcile`. There is no fallback to v1 aggregate
annotation writes. Aggregate counts, item states, manifests and activity delivery
cannot acknowledge an annotation snapshot.

`RevisionJournal` adds scoped tables to the existing local SQLite database:

- Immutable source bytes, source SHA-256 and client revision IDs.
- Finalized outgoing annotation UTF-8, its SHA-256, immutable operation ID,
  generation, queue, work round and base revision.
- Validated per-operation receipts and unresolved/conflict outcomes.
- Current membership, eligibility and backend progress as separate records.
- Workspace versions and original download/base/generation bindings.
- Original-event-to-frozen-wire activity delivery records and enrolled devices.
- Restartable legacy inventory and migration markers.

Compatibility transformations, including task-type repair and removal of embedded
image data, happen before freezing the outgoing representation. Source bytes remain
unchanged and retain their relationship to that representation. SQLite transactions
finish before any HTTP submission. Retries load the saved operation, not a newly
serialized copy of a mutable sidecar.

Only `stored_exact` or `duplicate_exact` with matching operation/client revision,
assignment/file, ownership generation, work round and submitted/stored digest can
acknowledge that operation. A valid server revision and persistence timestamp are
also required. Duplicate/missing/malformed receipt entries remain unresolved.

Reconciliation runs before selecting current workable images. It therefore finds
operations whose files disappeared from the remaining manifest. An unknown lookup
does not generate a replacement operation; retries use the same item and ID.
Conflicts remain durable and visible as errors; no automatic rebase occurs.

No successful receipt unlinks RAM files or SSD archives. `mark_submitted(hash)`
updates only a matching SSD revision and never deletes files. New Passed archives
use revision-specific JSON paths, content-addressed images and a retained revision
index. An older receipt cannot change or unlink the newer Passed pair. Legacy
drafts are retained before replacement, and source snapshots are captured by the
editor hooks and activity watcher. File-suffix cleanup cannot delete another
writer's staged file.

Manual cache reset/workspace cleanup and automatic legacy workspace moves are
disabled. Backups, legacy sync queues and original activity payloads remain intact.
Disk usage grows: automatic archive eviction is deliberately not part of this release.

## Identity, migration and retained work

Authoritative cache identity uses normalized configured server URL plus stable user
ID, not username. Each operation captures the server, user scope, authentication
epoch and bearer credential; later account/server changes cannot redirect it.
Late exact receipts can be recorded only in the original scope, and guarded UI
callbacks discard results from an older session. Login responses are checked
against the login epoch before activating credentials.

Migration is additive and idempotent. Old unscoped manifests/items/queues are
inventoried without changing the original rows. They do not become authoritative
progress. Existing username-scoped activity/workspaces and annotation files remain
in their original locations; ambiguous ownership/base information is not invented.
The login log calls attention to retained legacy records requiring review. This is
preservation, not automatic conversion of every legacy workspace into writable v2
work. Verify retained legacy folders before returning an existing workstation to use.

A local annotation with no verified download generation/base is retained for review
and is not automatically submitted. Likewise, an existing orphan sidecar is not
silently based on a newly downloaded server revision.

Volatile workspaces include a ROOT-derived workstation component so separate ROOTs
on the same OS do not share `/dev/shm` files. New ownership/base contexts use fresh
workspace views. Previous views stay registered and monitored, including unsent
alternatives no longer in remaining eligibility. Their activity keeps the original
known generation; missing historical generations are held rather than filled in.

## Progress and refreshes

Desktop overview/task selection/activity use backend `assignment.progress`:
current allocation, lifetime first submissions, current-member first submissions,
original remaining and rework remaining. The percentage denominator uses current
membership, not historical lifetime membership. Current `completed_count`, accepted
and pending-review counters retain their existing current-state meaning. Daily
reports are explicitly local-device/day measures.

History coverage and status contradictions are shown. Failed refreshes keep the
last known counters and mark the overview stale. Missing progress does not become
zero. Metadata requests are serialized to prevent older in-flight client responses
from overwriting a newer local refresh. No assignment, including #7, is repaired.

Remaining manifests update eligibility without deallocating omitted records.
Complete full-current-membership responses can change current membership after
validation; records and local revisions still remain. Neither response acknowledges
content. Local batch counts exclude retained acknowledged/ineligible files, while
retained files remain on disk.

## Downloads and activity

Downloads select concrete missing IDs and send repeated `file_ids`, the explicit
original/rework queue and annotation inclusion. The client validates bundle inventory
assignment, generation, queue, selected IDs and latest revision IDs before publishing.
Images are streamed through SSD staging and published without replacing existing
files. Server annotations are retained separately; unsent sidecars are never replaced.
New view/context records allow repeated corrections against a newer server base
without modifying the older editor's files.

Activity is a separate metadata protocol. A per-user/server device identifier is
enrolled under `/api/v1/users/devices/enroll`; its token is sent as `X-Device-Token`.
403 invalidates the cached credential for explicit re-enrollment while frozen wire
events keep their IDs/bytes. Delivery batches are capped at 50 events and below
512 KiB. They include known generation, checksum, supported event names and
annotation metadata. `file_checksum` describes observed sidecar bytes and is not
used as a submission receipt.

Per-event accepted/duplicate/rejected results retain reason and expected version.
Missing results remain pending. Rejected streams are held for explicit version
reconciliation rather than renumbered. Unsupported lifecycle events and events
without trustworthy historical generations stay retained with a reason. No activity
outcome authorizes annotation cleanup or changes lifetime submission facts.

## Compatibility limits

- Requires the documented migrated backend; old servers do not get a silent v1
  submission fallback.
- Legacy bulk "declare all remaining as background" is blocked in this workflow:
  an aggregate declaration cannot acknowledge exact local content. Local files are
  retained and the UI reports the restriction. A separately reviewed exact-negative
  workflow is future work.
- Ambiguous legacy annotations/queues and rejected activity streams need explicit
  review; this release does not fabricate base revisions, ownership or versions.
- Retained workspaces/archives consume disk/RAM. Configure adequate workspace space;
  no automatic deletion/retention schedule is enabled.
- The existing plaintext saved-password behavior remains outside this task. The
  existing security tests still expose that behavior and the requirement to configure
  an HTTPS endpoint. No production URL or credentials were copied into this checkout.
- Real GUI/editor behavior, production NAS fault handling and two-device hardware
  acceptance are not certified by headless tests.

## Validation and rollout

Use `scripts/test_progress_backend.sh`. It creates an **internal Docker network**, a
tmpfs PostgreSQL `test_local_annotation_progress` database, and an ephemeral runner.
It applies backend migrations to that disposable database, mounts both source trees
read-only, blocks access to production services and removes its containers/network
on exit. Dependencies are installed only inside the ephemeral runner. Results are
written to `qa/progress-evidence/` in this isolated checkout.

Headless regressions run with:

```bash
python3 -m pytest -q -p no:cacheprovider --ignore=tests/test_security_qa.py \
  --junitxml=qa/progress-evidence/unit.xml
bash scripts/test_progress_backend.sh
```

See `qa/progress-evidence/unit.xml` and `backend.xml` for executed results. Tests check
source/file bytes, scoped journal records, immutable operation replay and backend
database facts, not only UI strings. The legacy ten-test companion-checkout suite is
not the new backend integration suite; its original external checkout is unavailable.

Before rollout:

1. Keep a stopped-app backup of each existing ROOT and the current client version.
2. Deploy backend migration/build as documented by its owner; this task performs no
   production migration, restart, submission or NAS operation.
3. Test this client on disposable staging accounts/workspaces before connecting real
   users. Preserve each workstation's own configuration; do not distribute secrets.
4. Review legacy retained work before enabling new submissions from that workstation.
5. On **two real workstations**, verify editor launch/save/Passed/close, retained A/B
   revisions, 2,000/200/1,800 counts, correction labels, reconnect and restart.
6. Do not run an old client concurrently against an upgraded ROOT, or downgrade it
   without review. Keep additive tables, receipts and all revision files on rollback.

The feature is not a completed rollout until both real workstation/editor smoke
checks pass. Assignment #7 and unknown historical work must remain unmodified.
