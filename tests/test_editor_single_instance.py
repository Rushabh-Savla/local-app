"""Editor launch lifecycle checks without opening Tk or the external editor."""

import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from desktop_app import AnnotationDesktopApp


@pytest.fixture
def editor_app():
    with tempfile.TemporaryDirectory() as directory:
        process = Mock(pid=123)
        process.poll.return_value = None
        app = SimpleNamespace(
            agent=SimpleNamespace(
                display_assignment_id=52,
                display_rework=False,
                workspace_for=Mock(return_value=Path(directory)),
                launch_xanylabeling=Mock(return_value=process),
            ),
            selected_assignment={"id": 52},
            _xany_process=None,
            _xany_launch_in_progress=False,
            central_log=Mock(),
            safe_after=Mock(),
        )
        app._launch_xany = lambda: AnnotationDesktopApp._launch_xany(app)
        with patch("desktop_app.threading.Thread"), \
                patch("desktop_app.messagebox.showinfo") as notice, \
                patch("desktop_app.messagebox.showerror"):
            yield app, process, notice


def test_second_click_shows_notice_without_launching_again(editor_app):
    app, process, notice = editor_app
    AnnotationDesktopApp.central_launch_xany(app)
    # The guard also applies if another assignment is selected meanwhile.
    app.selected_assignment = {"id": 99}
    AnnotationDesktopApp.central_launch_xany(app)
    app.agent.launch_xanylabeling.assert_called_once_with(52, rework=False)
    assert app._xany_process is process
    notice.assert_called_once_with("X-AnyLabeling", "X-AnyLabeling is already open.")


def test_editor_can_be_reopened_after_it_exits(editor_app):
    app, process, notice = editor_app
    AnnotationDesktopApp.central_launch_xany(app)
    process.poll.return_value = 0
    replacement = Mock(pid=456)
    app.agent.launch_xanylabeling.return_value = replacement
    AnnotationDesktopApp.central_launch_xany(app)
    assert app.agent.launch_xanylabeling.call_count == 2
    assert app._xany_process is replacement
    notice.assert_not_called()


def test_click_during_launch_is_blocked(editor_app):
    app, _, notice = editor_app
    # Simulate a second callback while the first launch is preparing files.
    app.central_log.side_effect = lambda _: AnnotationDesktopApp.central_launch_xany(app)
    AnnotationDesktopApp.central_launch_xany(app)
    app.agent.launch_xanylabeling.assert_called_once()
    assert notice.called
    assert not app._xany_launch_in_progress


@pytest.mark.parametrize("failure", [OSError("missing editor"), None])
def test_failed_launch_allows_retry(editor_app, failure):
    app, process, notice = editor_app
    if failure:
        app.agent.launch_xanylabeling.side_effect = failure
    else:
        app.agent.launch_xanylabeling.return_value = None
    AnnotationDesktopApp.central_launch_xany(app)
    assert not app._xany_launch_in_progress
    app.agent.launch_xanylabeling.side_effect = None
    app.agent.launch_xanylabeling.return_value = process
    AnnotationDesktopApp.central_launch_xany(app)
    assert app._xany_process is process
    notice.assert_not_called()
