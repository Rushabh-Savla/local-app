from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx

from desktop_app import AnnotationDesktopApp
from test_revision_protocol import agent, manifest, progress  # noqa: F401


class Variable:
    def __init__(self, value=""):
        self.value = value

    def set(self, value):
        self.value = value

    def get(self):
        return self.value


class InlineThread:
    def __init__(self, target, **kwargs):
        self.target = target

    def start(self):
        self.target()


def desktop(agent):
    app = SimpleNamespace(agent=agent, selected_assignment={"id": 52, "status": "IN_PROGRESS"}, last_sync_success=False)
    for name in ("central_user_var", "central_auth_status_var", "connection_pill_var", "wf_workspace_var", "wf_annotate_count_var"):
        setattr(app, name, Variable("previous"))
    app.sidebar_user_lbl = Mock()
    app.sidebar_status_lbl = Mock()
    app._show_sign_in_required = Mock()
    app._update_workflow_state = Mock()
    app.safe_after = lambda ms, callback, *args: callback(*args)
    app.session_after = lambda ctx, callback, *args: AnnotationDesktopApp.session_after(app, ctx, callback, *args)
    return app


def test_overview_uses_backend_counts_without_local_submitted_rows(agent):
    agent._register_manifest(manifest(), agent.activity_scope)
    app = desktop(agent)
    response = {"id": 52, "status": "IN_PROGRESS", "progress": progress(), "completed_count": 198}
    with patch.object(agent.client, "get_assignment", return_value=response), patch("desktop_app.threading.Thread", InlineThread):
        AnnotationDesktopApp.central_refresh_status(app, check_rework=False)
    text = app.wf_annotate_count_var.get()
    assert "2000 assigned" in text and "200 lifetime submitted" in text and "1800 original remaining" in text
    assert "198 current review-complete" in text


def test_failed_refresh_retains_last_known_counts_and_marks_stale(agent):
    agent._register_manifest(manifest(), agent.activity_scope)
    app = desktop(agent)
    with patch.object(agent.client, "get_assignment", side_effect=httpx.ConnectError("offline")), patch("desktop_app.threading.Thread", InlineThread):
        AnnotationDesktopApp.central_refresh_status(app)
    assert "200 lifetime submitted" in app.wf_annotate_count_var.get()
    assert "stale" in app.wf_annotate_count_var.get()


def test_old_session_response_cannot_update_current_ui(agent):
    agent._register_manifest(manifest(), agent.activity_scope)
    app = desktop(agent)
    def change_session(*args, **kwargs):
        agent._session_epoch += 1
        return {"id": 52, "status": "IN_PROGRESS", "progress": progress()}
    with patch.object(agent.client, "get_assignment", side_effect=change_session), patch("desktop_app.threading.Thread", InlineThread):
        AnnotationDesktopApp.central_refresh_status(app)
    assert app.wf_annotate_count_var.get() == "previous"
    assert app.connection_pill_var.get() == "previous"


def test_historical_membership_is_not_subtracted_from_current_allocation(agent):
    p = progress()
    p.update(lifetime_submitted_count=2100, submitted_ever_current_count=2000, original_remaining_count=0,
             history_coverage="partial", history_unknown_count=1, status_inconsistent=True, work_available=False)
    app = desktop(agent)
    with patch.object(agent.client, "get_assignment", return_value={"id": 52, "progress": p}), patch("desktop_app.threading.Thread", InlineThread):
        AnnotationDesktopApp.central_refresh_status(app, check_rework=False)
    text = app.wf_annotate_count_var.get()
    assert "2100 lifetime submitted" in text and "0 original remaining" in text
    assert "history incomplete" in text and "status conflict" in text
