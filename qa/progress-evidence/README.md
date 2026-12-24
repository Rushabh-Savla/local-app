# Executed local-client validation

Date: 2026-12-24. Checkout: `fix/local-cross-device-progress` in
`/home/easemyai/local-app-progress-fix`.

| Check | Actual result | Evidence |
| --- | --- | --- |
| Local suite excluding the separately reported security checks | 178 passed, 11 skipped | [unit.xml](unit.xml) |
| Real HTTP handlers, migrated ephemeral PostgreSQL, temporary files, two independent local ROOTs | 10 passed, 16 dependency/runtime deprecation warnings | [backend.xml](backend.xml) |
| Final storage/protocol checks after retaining historical SSD pointer metadata | 22 passed (subset of the local suite) | [storage-final.xml](storage-final.xml) |
| Existing security checks | 2 failed | [security.xml](security.xml) |
| Python compilation, shell syntax, diff whitespace | Passed | `python3 -m py_compile`, `bash -n`, `git diff --check` |

The 11 skips are ten legacy companion-checkout integration tests and the new backend
test module's intentional host-only skip. The latter is executed separately, with all
ten real-backend cases passing in the disposable runner.

The security failures are the unchanged plaintext saved-password behavior and the
absence of an HTTPS configuration in this isolated checkout. Production `.env` and
credentials were deliberately not copied. The full test surface is therefore not
entirely green; these failures are not hidden by the feature-suite result.

The backend suite covers 2,000/200/1,800 across two ROOTs and the web API alias;
relogin and aged history; source bytes retained after exact receipts; durable lost
response reconciliation; A acknowledged while B changes in RAM/SSD; partial
validation and correction; repeated reviewer rejection against a newer base using
the same advertised work-round string; advancing explicit-ID downloads; full,
remaining, empty and failed refreshes; ownership/base conflicts; late receipt during
account/server switch; existing orphan sidecars; enrollment, duplicate activity
receipts and token rotation. Unit/UI checks add migration restartability, colliding
scope isolation, malformed receipts, bounded activity adaptation, historical
generation holds, stale UI callbacks and retained-work generation provenance.

Both source trees were mounted read-only in the test runner. The runner used an
internal Docker network and a tmpfs `test_local_annotation_progress` database, applied
migrations 0001–0009 there, and removed its containers/network afterward. No live
service, production database, NAS, real assignment #7 or existing workstation ROOT
was used as a fixture.

The original checkout's four pre-existing changed/untracked files were compared
against their starting SHA-256 hashes; all four remained byte-identical. The original
Git status also remained unchanged.

Outstanding: two actual workstation/editor smoke checks, production NAS and hardware
failure acceptance, review of ambiguous legacy work, and a future explicit retention
policy. Legacy aggregate background declaration is disabled in the new exact
submission workflow; there is no silent v1 fallback. No production rollout is claimed.
