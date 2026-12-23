import os
import io
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from annotator_agent.workstation import editor_environment, find_editor, load_environment
from annotator_agent.xany_checkpoint import installed_editor_runner


class WorkstationTests(unittest.TestCase):
    def test_machine_env_preserves_windows_paths_and_quoted_hash(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {}, clear=True):
            Path(directory, '.env').write_text(
                '\ufeffROOT="~/nas_annotation_workspace"\n'
                'XANYLABELING="C:/Users/Test User/Editor/Scripts/xanylabeling.exe"\n'
                'QUOTED="folder # one"\nPLAIN=value # comment\n', encoding='utf-8')
            values = load_environment(directory)
            self.assertEqual(str(Path.home() / 'nas_annotation_workspace'), values['ROOT'])
            self.assertEqual('C:/Users/Test User/Editor/Scripts/xanylabeling.exe', values['XANYLABELING'])
            self.assertEqual('folder # one', values['QUOTED'])
            self.assertEqual('value', values['PLAIN'])

    def test_invalid_explicit_editor_does_not_select_different_installation(self):
        with patch('annotator_agent.workstation.shutil.which', return_value=None) as which:
            self.assertIsNone(find_editor('/other-device/editor/xanylabeling'))
            which.assert_called_once_with('/other-device/editor/xanylabeling')

    def test_discovers_pinned_environment_in_current_users_home(self):
        expected = str(Path.home() / 'xanylabeling-4.3.4/bin/xanylabeling')
        with patch('annotator_agent.workstation.shutil.which', side_effect=lambda p: p if p == expected else None):
            self.assertEqual(expected, find_editor())

    def test_native_display_and_existing_environment_are_preserved(self):
        with patch.dict(os.environ, {'PATH': 'original', 'WAYLAND_DISPLAY': 'wayland-0'}, clear=True):
            env = editor_environment('/editor/bin/xanylabeling')
        self.assertNotIn('DISPLAY', env)
        self.assertNotIn('QT_QPA_PLATFORM', env)
        self.assertEqual('wayland-0', env['WAYLAND_DISPLAY'])
        self.assertEqual('/editor/bin' + os.pathsep + 'original', env['PATH'])

    def test_explicit_qt_override(self):
        with patch.dict(os.environ, {'XANYLABELING_QT_PLATFORM': 'xcb'}, clear=True):
            self.assertEqual('xcb', editor_environment(None)['QT_QPA_PLATFORM'])

    def test_windows_entry_point_uses_adjacent_python(self):
        with tempfile.TemporaryDirectory() as directory:
            launcher = Path(directory, 'xanylabeling.exe')
            python = Path(directory, 'python.exe')
            launcher.touch()
            python.touch()
            self.assertEqual([str(python)], installed_editor_runner(str(launcher)))

    def test_failed_editor_exit_does_not_offer_normal_handoff(self):
        from desktop_app import AnnotationDesktopApp

        app = SimpleNamespace(
            central_log=Mock(), central_refresh_status=Mock(), central_review_handoff=Mock(),
        )
        with patch('desktop_app.messagebox.showerror') as show_error:
            AnnotationDesktopApp._on_xanylabeling_closed(app, 52, False, 1)
        app.central_review_handoff.assert_not_called()
        show_error.assert_called_once()

    def test_missing_editor_import_fails_without_silent_fallback(self):
        from annotator_agent.xany_checkpoint import main

        arguments = ['checkpoint', '--workspace', '.', '--database', 'unused.db',
                     '--scope', 'fixture', '--assignment', '52', '--editor', 'missing-editor']
        with patch('sys.argv', arguments), patch.dict('sys.modules', {'anylabeling.app': None}), \
                patch('os.execv') as fallback, redirect_stderr(io.StringIO()):
            self.assertEqual(1, main())
        fallback.assert_not_called()
