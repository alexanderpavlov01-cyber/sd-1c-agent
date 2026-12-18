import unittest
from unittest.mock import Mock, patch

import sd_images as images
import sd_worker


ROOT = "/api/v3/requests/1"
ORIGIN = "https://example.org"


def sample():
    return {
        "raw_request": {"request": {
            "id": "1", "description": f'<img src="{ROOT}/images/1">',
            "resolution": {"content": f'<img src="{ROOT}/images/2">'},
            "attachments": [{"name": "error.png", "content_url": ROOT + "/attachments/3/_download"},
                            {"name": "data.csv", "content_url": ROOT + "/attachments/4/download"}]}},
        "events": [{"detail": {"note": {"id": "5", "description":
                    f'<img src="{ORIGIN}{ROOT}/notes/5/images/6"><img src="{ROOT}/images/1">'}}},
                   {"detail": {"notification": {"id": "7", "description":
                    f'<img src="{ROOT}/notifications/7/images/8">'}}}],
        "errors": [], "coverage": {"attachments": "metadata_only"},
    }


class ImageTests(unittest.TestCase):
    def setUp(self):
        self.api = Mock(cfg={"base_url": ORIGIN})

    def test_only_current_ticket(self):
        for url in ("https://example.com" + ROOT + "/images/1", "//example.org" + ROOT + "/images/1",
                    "/api/v3/requests/2/images/3", ROOT + "/../2/images/3", ROOT + "/images/1?url=x",
                    ROOT + "/images/1#x", ROOT + "/notes/5", "file:///test.png", "data:image/png,x", None):
            with self.subTest(url=url):
                self.assertIsNone(images.image_path(url, "1", ORIGIN))
        with self.assertRaises(ValueError):
            images.collect_images(self.api, "2", sample())
        self.api.read_bytes.assert_not_called()

    def test_sources_and_duplicates(self):
        self.api.read_bytes.return_value = (b"same content", None)
        with patch.object(images, "recognize", return_value={"status": "ok", "text": "test"}) as ocr:
            context = sd_worker.analysis_context(self.api, "1", sample())
        entries = context["screenshot_ocr"]["items"]
        self.assertEqual({e["source"] for e in entries}, {"request", "resolution", "note/5", "notification/7"})
        self.assertEqual(self.api.read_bytes.call_count, 5)
        self.assertEqual(entries[0]["text"], "test")
        self.assertTrue(all(e["original"] == entries[0]["path"] for e in entries[1:]))
        ocr.assert_called_once()

    def test_failures_and_limits(self):
        self.api.read_bytes.side_effect = [OSError("private details"), (b"<html>", None),
                                           (b"BMbad data", None), (b"BMother", None)]
        with patch.object(images, "MAX_REQUESTS", 4), patch.object(images.subprocess, "run",
                side_effect=[TimeoutError(), Mock(stdout=b'{"status":"ok","texts":{"ru":"hello"}}')]):
            result = images.collect_images(self.api, "1", sample())
        self.assertEqual([e["status"] for e in result["items"]],
                         ["download_failed", "unsupported", "ocr_failed", "ok"])
        self.assertEqual(result["over_limit"], 1)
        self.assertNotIn("private details", str(result))

    def test_no_image_fetch_in_check_mode(self):
        with patch.object(sd_worker, "candidates", return_value=[{"id": "1"}]), \
                patch.object(sd_worker, "has_agent_note", return_value=False):
            sd_worker.poll(self.api, 0, True, None, {}, {"groups": ["test"], "author": "A", "closed": []}, {})
        self.api.read_bytes.assert_not_called()
