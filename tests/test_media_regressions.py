import base64
import struct
import tempfile
import unittest
import unicodedata
import zlib
from pathlib import Path
from unittest.mock import patch

import httpx
from scripts import gen, edit


def png(value=0):
    def chunk(kind, data):
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(bytes([0, value, 0, 0]))) + chunk(b"IEND", b""))


class BatchRegressionTests(unittest.TestCase):
    def test_unicode_aliases_follow_destination_filesystem_before_requests(self):
        for module, batch in ((gen, gen.generate_batch), (edit, edit.edit_batch)):
            with self.subTest(module=module.__name__), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                names = ("é.png", unicodedata.normalize("NFD", "é.png"))
                probe = root / names[0]
                probe.write_bytes(b"probe")
                normalization_insensitive = (root / names[1]).exists()
                probe.unlink()
                source = root / "source.png"
                source.write_bytes(png())
                tasks = [{"prompt": "p", "input": str(source), "output": str(root / name)}
                         for name in names]
                response = httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(png()).decode()}]})
                with patch.object(module, "_request_once", return_value=response) as request:
                    results = batch(tasks, "fake", "https://example.test/v1", "fake", workers=1, max_retries=0)
                self.assertEqual(len(results), 2)
                if normalization_insensitive:
                    request.assert_not_called()
                    self.assertTrue(all(not result["success"] for result in results), results)
                    self.assertFalse((root / names[0]).exists())
                else:
                    self.assertEqual(request.call_count, 2)
                    self.assertTrue(all(result["success"] for result in results), results)
                    self.assertTrue(all((root / name).is_file() for name in names))
                self.assertEqual(list(root.glob(".heige-case-*")), [])

    def test_case_aliases_follow_destination_filesystem_before_requests(self):
        for module, batch in ((gen, gen.generate_batch), (edit, edit.edit_batch)):
            with self.subTest(module=module.__name__), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                probe = root / "CaseProbe"
                probe.write_bytes(b"probe")
                case_insensitive = (root / "cASEpROBE").exists()
                probe.unlink()
                source = root / "source.png"
                source.write_bytes(png())
                tasks = [{"prompt": "p", "input": str(source), "output": str(root / name)}
                         for name in ("A.png", "a.png")]
                response = httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(png()).decode()}]})
                with patch.object(module, "_request_once", return_value=response) as request:
                    results = batch(tasks, "fake", "https://example.test/v1", "fake", workers=1, max_retries=0)
                self.assertEqual(len(results), 2)
                if case_insensitive:
                    request.assert_not_called()
                    self.assertTrue(all(not result["success"] for result in results), results)
                    self.assertFalse((root / "A.png").exists())
                else:
                    self.assertEqual(request.call_count, 2)
                    self.assertTrue(all(result["success"] for result in results), results)
                    self.assertTrue(all((root / name).is_file() for name in ("A.png", "a.png")))
                self.assertEqual(list(root.glob(".heige-case-*")), [])

    def test_duplicate_and_aliased_outputs_make_no_requests(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "alias").symlink_to(root, target_is_directory=True)
            for second in (root / "out.png", root / "alias/out.png", root / "sub/../out.png"):
                for module, batch in ((gen, gen.generate_batch), (edit, edit.edit_batch)):
                    with self.subTest(second=second, module=module.__name__):
                        tasks = [{"prompt": "p", "input": "unused.png", "output": str(path)}
                                 for path in (root / "out.png", second)]
                        with patch.object(module, "_request_once") as request:
                            results = batch(tasks, "fake", "https://example.test/v1", "fake", max_retries=0)
                        request.assert_not_called()
                        self.assertEqual(len(results), 2)
                        self.assertTrue(all(not r["success"] for r in results))
                        self.assertFalse((root / "out.png").exists())

    def test_invalid_later_output_prevents_entire_batch(self):
        for module, batch in ((gen, gen.generate_batch), (edit, edit.edit_batch)):
            with tempfile.TemporaryDirectory() as tmp, patch.object(module, "_request_once") as request:
                tasks = [{"prompt": "p", "input": "unused.png", "output": str(Path(tmp) / name)}
                         for name in ("ok.png", "bad.jpg")]
                results = batch(tasks, "fake", "https://example.test", "fake")
                request.assert_not_called()
                self.assertTrue(all(not r["success"] for r in results))

    def test_distinct_outputs_preserve_both_images(self):
        for module, batch in ((gen, gen.generate_batch), (edit, edit.edit_batch)):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                source = root / "source.png"
                source.write_bytes(png())
                tasks = [{"prompt": "p", "input": str(source), "output": str(root / f"{i}.png")} for i in range(2)]
                responses = [httpx.Response(200, json={"data": [{"b64_json": base64.b64encode(png(i)).decode()}]})
                             for i in range(2)]
                with patch.object(module, "_request_once", side_effect=responses) as request:
                    results = batch(tasks, "fake", "https://example.test/v1", "fake", workers=1, max_retries=0)
                self.assertEqual(request.call_count, 2)
                self.assertTrue(all(r["success"] for r in results), results)
                self.assertEqual([Path(r["path"]).read_bytes() for r in results], [png(0), png(1)])

    def test_worker_exception_keeps_complete_batch_summary(self):
        for module, core_name, batch in ((gen, "_generate_core", gen.generate_batch), (edit, "_edit_core", edit.edit_batch)):
            with self.subTest(module=module.__name__), tempfile.TemporaryDirectory() as tmp:
                source = Path(tmp) / "source.png"
                source.write_bytes(png())
                tasks = [{"prompt": "p", "input": str(source), "output": str(Path(tmp).resolve() / f"{i}.png")} for i in range(2)]
                with patch.object(module, core_name, side_effect=[RuntimeError("bad worker"), {"success": True, "path": "ok.png"}]):
                    results = batch(tasks, "fake", "https://example.test/v1", "fake", workers=1)
                self.assertEqual([r["success"] for r in results], [False, True])
                self.assertEqual([r["index"] for r in results], [0, 1])

    def test_malformed_config_does_not_crash_resolvers(self):
        import os

        for module in (gen, edit):
            with self.subTest(module=module.__name__), tempfile.TemporaryDirectory() as tmp:
                cfg_file = Path(tmp) / "config.json"
                for raw in (b"[]", b"\xff\xfe", b'{"api_key": 123, "base_url": 456, "model": []}'):
                    cfg_file.write_bytes(raw)
                    with (
                        patch.object(module, "CONFIG_FILE", cfg_file),
                        patch.dict(os.environ, {}, clear=True),
                    ):
                        cfg = module._load_config()
                        self.assertIsInstance(cfg, dict)
                        self.assertEqual(module.resolve_base_url(None, cfg), module.DEFAULT_BASE_URL)
                        self.assertEqual(module.resolve_model(None, cfg), module.DEFAULT_MODEL)
