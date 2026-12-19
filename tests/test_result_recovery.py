"""An accepted image job must never be resubmitted to recover its output."""
import base64
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from PIL import Image

from scripts import edit, gen

APIS = ((gen, gen.generate_batch), (edit, edit.edit_batch))


class ResultRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        data = io.BytesIO()
        Image.new("RGB", (2, 2)).save(data, format="PNG")
        self.image = data.getvalue()
        self.source = self.root / "source.png"
        self.source.write_bytes(self.image)
        self.ok = httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(self.image).decode()}]},
                                 headers={"X-Request-Id": "job-12"})
        self.url = httpx.Response(200, json={"data": [{"url": "https://example.org/a.png"}]})

    def run_batch(self, batch, count=1):
        tasks = [{"prompt": str(i), "input": str(self.source), "output": str(self.root / f"{i}.png")}
                 for i in range(count)]
        return batch(tasks, "fake", "https://example.test/v1", "gpt-image-2.6-sunburst",
                     max_retries=0, workers=1, batch_cooldown=0, batch_failure_threshold=0,
                     max_rounds=3)

    def test_transient_write_error_reuses_the_same_bytes(self):
        for module, batch in APIS:
            with self.subTest(module=module.__name__):
                write = module.atomic_write_image
                attempts = []

                def flaky(path, data, **options):
                    attempts.append(data)
                    if len(attempts) == 1:
                        raise OSError("temporarily busy")
                    return write(path, data, **options)

                with (patch.object(module, "_request_once", return_value=self.ok) as request,
                      patch.object(module, "atomic_write_image", side_effect=flaky)):
                    result, = self.run_batch(batch)
                self.assertTrue(result["success"], result)
                self.assertEqual(Path(result["path"]).read_bytes(), self.image)
                self.assertEqual(attempts, [self.image, self.image])
                self.assertEqual(request.call_count, 1)

    def test_permanent_disk_error_stops_without_charging_again(self):
        for module, batch in APIS:
            with (self.subTest(module=module.__name__),
                  patch.object(module, "_request_once", return_value=self.ok) as request,
                  patch.object(module, "atomic_write_image", side_effect=OSError("disk full")) as write):
                result, = self.run_batch(batch)
                self.assertFalse(result["success"])
                self.assertEqual(request.call_count, 1)
                self.assertEqual(write.call_count, 2)
                self.assertIn("disk full", result["error"])
                self.assertEqual(result["request_id"], "job-12")
                self.assertNotIn("batch_rounds", result)

    def test_download_timeout_retries_only_the_same_url(self):
        for module, batch in APIS:
            with (self.subTest(module=module.__name__),
                  patch.object(module, "_request_once", return_value=self.url) as request,
                  patch.object(module, "download_image_bytes",
                               side_effect=[httpx.ReadTimeout("slow"), self.image]) as download):
                result, = self.run_batch(batch)
                self.assertTrue(result["success"], result)
                self.assertEqual(request.call_count, 1)
                self.assertEqual([call.args[0] for call in download.call_args_list],
                                 ["https://example.org/a.png"] * 2)

    def test_only_transient_requests_reenter_a_mixed_batch(self):
        for module, batch in APIS:
            responses = [httpx.Response(200, json={"data": []}), httpx.Response(400, text="invalid"),
                         self.url, httpx.Response(429), httpx.Response(503), self.ok, self.ok]
            with (self.subTest(module=module.__name__),
                  patch.object(module, "_request_once", side_effect=responses) as request,
                  patch.object(module, "download_image_bytes", side_effect=httpx.ReadTimeout("slow"))):
                results = self.run_batch(batch, 5)
                self.assertEqual([r["success"] for r in results], [False, False, False, True, True])
                self.assertEqual(request.call_count, 7)
                self.assertEqual([r["index"] for r in results], list(range(5)))

    def test_unclassified_worker_errors_do_not_trigger_another_request(self):
        for module, batch in APIS:
            with (self.subTest(module=module.__name__),
                  patch.object(module, "_request_once", return_value=self.ok) as request,
                  patch.object(module, "atomic_write_image", side_effect=RuntimeError("unexpected"))):
                result, = self.run_batch(batch)
                self.assertFalse(result["success"])
                self.assertEqual(request.call_count, 1)
