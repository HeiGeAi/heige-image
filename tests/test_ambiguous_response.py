"""Count complete image POSTs at a local server, including retries across batches."""
import base64
import io
import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import httpx

from PIL import Image

from scripts import edit, gen

APIS = ((gen, gen.generate_batch, "generations"), (edit, edit.edit_batch, "edits"))


class AmbiguousResponseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.input = root / "source.png"
        self.output = root / "result.png"
        image = io.BytesIO()
        Image.new("RGB", (4, 4)).save(image, "PNG")
        self.image = image.getvalue()
        self.input.write_bytes(self.image)

    def submit(self, module, batch, mode, **options):
        self.output.write_bytes(b"previous file")
        task = dict(prompt="solid square", input=str(self.input), output=str(self.output))
        payload = json.dumps({"data": [{"b64_json": base64.b64encode(self.image).decode()}]}).encode()
        received = []
        release = threading.Event()

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                size = int(self.headers["Content-Length"])
                data = self.rfile.read(size)
                if len(data) != size or b"solid square" not in data:
                    self.send_error(400)
                    return
                received.append(self.path)
                if mode == "disconnect":
                    self.close_connection = True
                    return
                if mode == "timeout" and len(received) == 1:
                    release.wait(timeout=5)
                    return
                if mode == "rate_limit" and len(received) == 1:
                    self.send_error(429)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload[:20] if mode == "truncated" and len(received) == 1 else payload)

            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            worker = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
            worker.start()
            try:
                url = f"http://127.0.0.1:{server.server_port}/v1"
                with (patch.dict(os.environ, {"NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"}),
                      patch.object(module, "TIMEOUT_SECONDS", 0.5 if mode == "timeout" else 5),
                      patch.object(module, "_retry_delay", return_value=0)):
                    result, = batch([task], "fake", url, "gpt-image-2.6-sunburst",
                                    workers=1, batch_cooldown=0, **options)
            finally:
                release.set()
                server.shutdown()
                worker.join()
        return result, received

    def check_uncertain(self, mode, **options):
        for module, batch, endpoint in APIS:
            with self.subTest(endpoint=endpoint):
                result, received = self.submit(module, batch, mode, **options)
                self.assertEqual(received, [f"/v1/images/{endpoint}"])
                self.assertFalse(result["success"], result)
                self.assertIn("结果待确认", result["error"])
                self.assertTrue(result["outcome_unknown"])
                self.assertFalse(result.get("batch_retryable"))
                self.assertEqual(self.output.read_bytes(), b"previous file")

    def test_disconnect_after_upload_never_resubmits_with_default_retry_counts(self):
        self.check_uncertain("disconnect")

    def test_incomplete_200_body_never_reenters_the_batch(self):
        self.check_uncertain("truncated", max_retries=0)

    def test_read_timeout_after_upload_never_resubmits(self):
        self.check_uncertain("timeout")

    def test_uncertain_transport_or_upstream_failure_stops_both_retry_loops(self):
        for module, batch, endpoint in APIS:
            for failure in (httpx.WriteError("private"), httpx.WriteTimeout("private"),
                            httpx.TimeoutException("private"), httpx.ReadError("private"),
                            httpx.Response(500), httpx.Response(502), httpx.Response(504)):
                with self.subTest(endpoint=endpoint, error=repr(failure)):
                    task = dict(prompt="square", input=str(self.input), output=str(self.output))
                    with (patch.object(module, "_request_once", side_effect=[failure]) as request,
                          patch.object(module, "_retry_delay", return_value=0)):
                        result, = batch([task], "fake", "https://example.test", "gpt-image-2.6-sunburst",
                                        workers=1, batch_cooldown=0)
                    self.assertEqual(request.call_count, 1)
                    self.assertFalse(result["success"])
                    self.assertFalse(result["batch_retryable"])
                    self.assertTrue(result["outcome_unknown"])
                    self.assertNotIn("private", result["error"])

    def test_connection_failures_before_sending_may_retry(self):
        for module, batch, endpoint in APIS:
            for error in (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout):
                with self.subTest(endpoint=endpoint, error=error):
                    task = dict(prompt="square", input=str(self.input), output=str(self.output))
                    ok = httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(self.image).decode()}]})
                    with (patch.object(module, "_request_once", side_effect=[error("busy"), ok]) as request,
                          patch.object(module, "_retry_delay", return_value=0)):
                        result, = batch([task], "fake", "https://example.test", "gpt-image-2.6-sunburst",
                                        workers=1, batch_cooldown=0)
                    self.assertEqual(request.call_count, 2)
                    self.assertTrue(result["success"])
                    self.assertEqual(self.output.read_bytes(), self.image)

    def test_explicit_rate_limit_still_allows_batch_retry(self):
        for module, batch, endpoint in APIS:
            with self.subTest(endpoint=endpoint):
                result, received = self.submit(module, batch, "rate_limit", max_retries=0)
                self.assertEqual(received, [f"/v1/images/{endpoint}"] * 2)
                self.assertTrue(result["success"], result)
                self.assertEqual(self.output.read_bytes(), self.image)
