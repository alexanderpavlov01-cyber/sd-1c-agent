from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import sd_client
import setup_agent as setup


class SetupTests(unittest.TestCase):
    def test_setup_and_read_only(self):
        answers = ["https://example.org", "Demo, Test", "Agent", "9, 10", "", "", "", "", "", ""]
        with tempfile.TemporaryDirectory() as d, patch.object(setup, "PROFILE", Path(d)/"profile.json"), \
                patch("sys.stdin.isatty", return_value=True), patch("builtins.input", side_effect=answers), \
                patch("getpass.getpass", side_effect=["dummy-read", "dummy-write"]), patch("builtins.print"):
            p = setup.profile()
            self.assertNotIn("dummy-", setup.PROFILE.read_text(encoding="utf8"))
            self.assertEqual(p["groups"], ["Demo", "Test"])
            _, cfg = setup.connect(p)
            self.assertEqual(cfg["api_key"], "dummy-read")
            self.assertNotIn("notes_api_key", cfg)
            self.assertEqual(setup.connect(p, write=True)[1]["notes_api_key"], "dummy-write")
            self.assertEqual(setup.profile(), p)

    def test_scope(self):
        for url in ("http://example.org", "https://user:@example.org", "https://example.org/?x=1"):
            with self.assertRaises(ValueError):
                setup.https(url, origin=True)
        for path in ("//example.org", "/api/v3/requests/../admin", "/api/v3/requests/1?x"):
            with self.assertRaises(ValueError):
                sd_client.safe_url("https://example.org", path)

    def test_conversation(self):
        api = Mock()
        api.get.side_effect = [{"request": {"id": "1"}},
                               {"conversations": [{"content_url": "/api/v3/requests/1/notes/2"}],
                                "list_info": {"has_more_rows": False}}, {"note": {"id": "2"}}]
        self.assertEqual(sd_client.export(api, "1")["events"][0]["detail"]["note"]["id"], "2")
