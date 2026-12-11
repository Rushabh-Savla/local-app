# Annotation Activity

Download an assignment and save its annotations in X-AnyLabeling. Open **Annotation Activity** in the desktop app and select the assignment. The dashboard shows the current annotator, project, allocated images, unique images worked on, versions, review status, and sync state. Use **Re-annotation queue** to filter returned images. Selecting a returned image displays the reviewer’s reason.

- [Activity synchronized to the Web App](annotation-activity-synced.png)
- [Re-annotation in progress with offline events queued](annotation-activity-rework-offline.png)

A successfully changed file advances its version. **JSON files created** and **JSON files modified** each count distinct files. **Modification events** counts changed saves, including multiple saves of one file. **Remaining images** counts images still due for submission, including returned items. The JSON and review columns show separate states. A reviewer’s recorded approval is required for **VALIDATED**.

## End-of-day review and resume

1. Open your assignment in the Local App, then open X-AnyLabeling from the workflow. Work through the assigned batch in order and save any labels you create or edit. Press **Ctrl+Alt+K** at a checkpoint to mark the current image and all earlier eligible images in the batch’s opening order. Corrected and unchanged labels both qualify. **Check Failed** and images without a usable saved annotation are skipped. The **Check Passed** menu action still marks one image.
2. When you close X-AnyLabeling, confirm **Submit Checked Images** in the Local App. The same button is available on the assignment screen if you want to retry later. A failed request leaves unsent work available. The summary counts only server-acknowledged submissions as sent for validation.
3. The next day, select the same assignment and click **Resume X-AnyLabeling**. Acknowledged images with unchanged local files are released from the editing workspace. Finish the downloaded remainder before downloading the next batch.

For an allocation of 3,000, if you check 1,500 of the 2,000 downloaded images and correct 100 sets of labels, the daily report shows 1,500 checked, 100 labels changed or added, 1,400 accepted as-is, and 1,500 sent for validation after acknowledgment. The remaining 1,500 are 500 on the workstation and 1,000 still to download. **Annotation Activity** keeps the daily counts separate from JSON save activity and reviewer approval.

Review downloads include matching existing label JSONs. The app starts downloaded labels as unchecked and compares later labels with the downloaded baseline, excluding check marks and other editor metadata. The workstation persists review baselines and daily handoff records in the `review_baselines` and `review_daily_images` tables in its existing SQLite database. The Web App keeps the assignment in progress until the final images are submitted.

## Returned images

A reviewer rejection adds a separate **Re-annotation** task to **Assigned Tasks** for the same original assignment. Select **Assignment** to keep working on the original queue, or select **Re-annotation** to download returned images and see the reviewer’s note. The app stores corrections in their own workspace and sends them through the same original image record and version history.

For example, submitting 20 of 100 images leaves **80 original images remaining**. If the reviewer returns one of the 20, **Re-annotation** shows **1 returned image** and the original count stays at 80. The app removes accepted submissions from their editable workspace after the server acknowledges them and retains their annotation backups. When a returned image is downloaded, the previously submitted annotation is restored as a starting point.

## Monitoring and storage

The desktop worker matches images to the current user's assignment manifest and watches the corresponding X-AnyLabeling JSON sidecar paths. Native Watchdog notifications capture atomic replacements and file-close events where supported. A reconciliation scan also handles startup, missed events, and platforms with fewer write notifications. File signatures and a before-and-after read check identify a stable candidate, and SHA-256 suppresses unchanged saves. Intermediate content overwritten before it can be read cannot be reconstructed. [Watchdog API documentation](https://python-watchdog.readthedocs.io/en/stable/api.html)

The current task type is X-AnyLabeling object annotation. A ready sidecar has a nonempty shape list with labels and finite coordinate pairs. When the sidecar includes an image name, it must match the assigned image. Empty, malformed, and unsupported sidecars can appear as JSON activity and will not become ready. Intentional negatives use the existing background submission option.

New local downloads live under `<ROOT>/batches/workspaces/<account-and-server-scope>/<assignment-id>`. Existing image/JSON pairs in `<ROOT>/current` are moved into the appropriate assignment workspace when the cached download hash matches. Unmatched files stay in the legacy workspace. The app can reopen cached assignments after an offline restart. NAS paths and X-AnyLabeling file formats are unchanged.

The workstation adds `activity_device`, `activity_assignments`, `activity_images`, `activity_versions`, `activity_submitted_copies`, and `activity_events` to `<ROOT>/state/agent_cache.db`. Observed versions and their outbox events are written together. The version history keeps metadata for each observed change and the exact bytes of submission snapshots. Submitted copies live outside the editable workspace and survive cleanup. The downloader restores the last accepted copy when a returned image has no local sidecar.

## Web App API

The companion Web App adds `POST /api/v1/annotation-activity/sync` and persists accepted metadata in `annotation_activity_events`. Each authenticated batch contains up to 200 events. The server checks assignment ownership, image allocation, and project ID. Event IDs are unique, and a retry with the same ID and payload receives an acknowledgment without a duplicate row. A conflicting reuse or unauthorized event is reported separately in `rejected_event_ids` and stays visible in the local activity history.

```json
{
  "events": [{
    "event_id": "347f8a08-4ed0-4cd1-bb58-4220c46e8798",
    "event_type": "JSON_UPDATED",
    "image_id": 101,
    "project_id": 8,
    "assignment_id": 52,
    "annotator_id": 7,
    "device_id": "46d19705-09f6-4f9f-bae9-2a21d41f4374",
    "annotation_version": 3,
    "checksum": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    "event_timestamp": "2026-12-10T06:30:00Z",
    "json_filename": "frame.json",
    "file_size": 375,
    "shape_count": 2,
    "task_type": "xanylabeling"
  }]
}
```

```json
{
  "acknowledged_event_ids": ["347f8a08-4ed0-4cd1-bb58-4220c46e8798"],
  "rejected_event_ids": {},
  "received_at": "2026-12-10T06:30:01Z"
}
```

Event types are `JSON_CREATED`, `JSON_UPDATED`, `JSON_DELETED`, `ANNOTATION_READY`, `SUBMITTED`, `REANNOTATION_IN_PROGRESS`, and `REANNOTATION_SUBMITTED`. Deletion refers to the last known version. A background submission may have version `0` and null checksum, size, and shape count.

Full annotation JSON travels through the existing explicit submission endpoints. The activity worker sends metadata and retries delivery after transient failures. The assignment manifest supplies review states, rejection reasons, and explicit approval. In the Web App’s assignment details, a manager or admin can request re-annotation for an uploaded image awaiting approval.

## Run and verify

From the Web App checkout, activate its Python environment, point it at the intended database, and apply the migration before restarting the API.

```bash
python -m pip install -r requirements.txt
python -m alembic upgrade head
python -m uvicorn controller.app.main:app
```

From the Local App checkout, with its server URL configured for that API, install the client dependencies and start the desktop app.

```bash
python -m pip install -r requirements_agent.txt
python desktop_app.py
```

For the integration tests, install both dependency sets into the test environment. The tests start the real Web App on a loopback port and use temporary SQLite by default. A PostgreSQL run accepts `ANNOTATION_TEST_DATABASE_URL` pointing to a dedicated, empty test database.

```bash
python -m pip install -r requirements_agent.txt -r ../platform-test/web-app/requirements.txt
ANNOTATION_WEB_APP=../platform-test/web-app python -m unittest discover -s tests -v
```

The tests cover the 3,000-image scenario, checked-submission retry, bundle download, JSON creation, five changed saves of one image, unchanged replacement, invalid and empty JSON, deletion, assignment switching, concurrent assignment workspaces, legacy workspace migration, offline/restart recovery, idempotent replay, a 252-event backlog, and reviewer-requested re-annotation and approval. The integration suite uses an isolated Web App and staged fixture sidecars. The 3,000-image test marks a checkpoint at image 1,500 and verifies the submission and next-day resume. The installed X-AnyLabeling 4.3.4 was also tested with Ctrl+Alt+K at image 50. The desktop startup and screenshots were also checked with the assignment API temporarily unavailable.

On a deployed server, PostgreSQL can verify that the last saves arrived and count distinct images worked on for an assignment.

```sql
SELECT COUNT(DISTINCT payload->>'image_id') AS images_worked_on,
       COUNT(*) AS create_and_update_events,
       MAX(received_at) AS last_receipt
FROM annotation_activity_events
WHERE payload->>'assignment_id' = '52'
  AND payload->>'event_type' IN ('JSON_CREATED', 'JSON_UPDATED');
```

## Files changed

| Checkout | Files |
| --- | --- |
| Local App | `annotator_agent/activity.py`, `annotator_agent/activity_view.py`, `annotator_agent/agent.py`, `annotator_agent/api_client.py`, `annotator_agent/local_cache.py`, `annotator_agent/nas_status.py`, `annotator_agent/review.py`, `annotator_agent/xany_checkpoint.py`, `desktop_app.py` |
| Local App setup and verification | `.env.example`, `config.env`, `requirements_agent.txt`, `run_gui.sh`, `tests/test_annotation_activity.py`, `tests/test_review_checkpoint.py`, `README.md`, and this guide with the two screenshots |
| Companion Web App | `controller/app/main.py`, `controller/app/models.py`, `controller/app/schemas.py`, `controller/app/routers/annotation_activity.py`, `controller/app/routers/assignments.py`, `controller/app/routers/images.py`, `alembic/versions/0003_annotation_activity.py` |
| Companion Web App reviewer UI | `controller/app/static/js/app.js`, `controller/app/templates/assignment_detail.html` |
