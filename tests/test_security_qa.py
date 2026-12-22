"""Security checks against isolated files and current local configuration."""
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

from desktop_app import AnnotationDesktopApp, _load_env_file


class SecurityQATests(unittest.TestCase):
    def test_saved_credentials_do_not_contain_plaintext_password(self):
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "credentials.json"
            fake_app = SimpleNamespace(credentials_file=target)
            AnnotationDesktopApp._save_credentials(fake_app, "annotator", "fixture-password")
            data = json.loads(target.read_text(encoding="utf-8"))
            self.assertNotEqual(data.get("password"), "fixture-password")
            self.assertNotIn("fixture-password", target.read_text(encoding="utf-8"))

    def test_configured_server_uses_https(self):
        config = _load_env_file()
        url = config.get("SERVER_URL", "")
        self.assertEqual(urlparse(url).scheme, "https")
