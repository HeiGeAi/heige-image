import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PIL import Image

from scripts import edit, gen

# (module, core function name, batch function)
MODULES = ((gen, "_generate_core", gen.generate_batch), (edit, "_edit_core", edit.edit_batch))


class RetryDelayTests(unittest.TestCase):
    def test_jitter_stays_between_base_and_cap(self):
        for module in (gen, edit):
            with self.subTest(module=module.__name__):
                for attempt in range(1, 8):
                    base = min(2 ** attempt, module.RETRY_MAX_DELAY_SECONDS)
                    upper = min(base * (1 + module.DEFAULT_RETRY_JITTER),
                                module.RETRY_MAX_DELAY_SECONDS)

                    with mock.patch.object(module.random, "uniform", return_value=0.0):
                        self.assertAlmostEqual(module._retry_delay(attempt), base)
                    with mock.patch.object(module.random, "uniform",
                                           return_value=base * module.DEFAULT_RETRY_JITTER):
                        self.assertAlmostEqual(module._retry_delay(attempt), upper)

                    # 不 mock 随机源，抽 200 次确认永远落在 [base, upper] 内
                    for _ in range(200):
                        delay = module._retry_delay(attempt)
                        self.assertGreaterEqual(delay, base)
                        self.assertLessEqual(delay, upper)

    def test_zero_jitter_is_exact_backoff(self):
        for module in (gen, edit):
            with self.subTest(module=module.__name__):
                with mock.patch.object(module.random, "uniform",
                                       side_effect=AssertionError("jitter should not be sampled")):
                    self.assertEqual(module._retry_delay(3, 0), 8.0)
                    self.assertEqual(module._retry_delay(8, 0), 60.0)

    def test_core_retry_sleep_uses_jittered_delay(self):
        for module, core_name, _ in MODULES:
            with self.subTest(module=module.__name__), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                source = root / "source.png"
                Image.new("RGB", (4, 4)).save(source)

                kwargs = {
                    "prompt": "p",
                    "api_key": "fake",
                    "base_url": "https://example.test/v1",
                    "model": "gpt-image-2.6-sunburst",
                    "output_path": str(root / "out.png"),
                    "max_retries": 1,
                    "retry_jitter": 0.5,
                }
                if core_name == "_edit_core":
                    kwargs["input_image"] = str(source)

                core = getattr(module, core_name)
                with (
                    mock.patch.object(module, "_request_once",
                                      side_effect=module.httpx.ConnectTimeout("slow")),
                    mock.patch.object(module.time, "sleep") as sleep,
                    mock.patch.object(module.random, "uniform", return_value=0.5),
                ):
                    result = core(**kwargs)

                self.assertFalse(result["success"])
                sleep.assert_called_once()
                # 第一次重试：退避基数 2s，叠加 50% 抖动后落在 [2, 3]
                delay = sleep.call_args.args[0]
                self.assertGreaterEqual(delay, 2.0)
                self.assertLessEqual(delay, 3.0)


class BatchCooldownTests(unittest.TestCase):
    @staticmethod
    def _tasks(root: Path, count: int = 3) -> list:
        source = root / "source.png"
        Image.new("RGB", (4, 4)).save(source)
        return [
            {"prompt": "p", "input": str(source), "output": str(root / f"{i}.png")}
            for i in range(count)
        ]

    def test_cooldown_retries_only_failed_tasks(self):
        for module, core_name, batch in MODULES:
            with self.subTest(module=module.__name__), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                tasks = self._tasks(root)
                outcomes = [
                    {"success": False, "error": "HTTP 503", "batch_retryable": True},
                    {"success": True, "path": tasks[1]["output"]},
                    {"success": True, "path": tasks[2]["output"]},
                    {"success": True, "path": tasks[0]["output"]},
                ]
                core = getattr(module, core_name)
                with (
                    mock.patch.object(module, core_name, side_effect=outcomes) as mocked,
                    mock.patch.object(module.time, "sleep") as sleep,
                ):
                    results = batch(
                        tasks, "fake", "https://example.test/v1", "fake",
                        workers=1, max_retries=0,
                        batch_cooldown=1,
                        batch_failure_threshold=0.2,
                        max_rounds=2,
                    )

                self.assertEqual([r["success"] for r in results], [True, True, True])
                # 首轮 3 个任务 + 第二轮只重跑失败的那个，共 4 次
                self.assertEqual(mocked.call_count, 4)
                self.assertEqual(
                    [call.kwargs["task_label"] for call in mocked.call_args_list],
                    ["#1", "#2", "#3", "#1"],
                )
                sleep.assert_called_once_with(1)

    def test_failures_below_threshold_stop_without_cooldown(self):
        for module, core_name, batch in MODULES:
            with self.subTest(module=module.__name__), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                tasks = self._tasks(root)
                outcomes = [
                    {"success": False, "error": "HTTP 503", "batch_retryable": True},
                    {"success": True, "path": tasks[1]["output"]},
                    {"success": True, "path": tasks[2]["output"]},
                ]
                with (
                    mock.patch.object(module, core_name, side_effect=outcomes) as mocked,
                    mock.patch.object(module.time, "sleep") as sleep,
                ):
                    results = batch(
                        tasks, "fake", "https://example.test/v1", "fake",
                        workers=1, max_retries=0,
                        batch_cooldown=5,
                        batch_failure_threshold=0.5,
                        max_rounds=3,
                    )

                self.assertEqual([r["success"] for r in results], [False, True, True])
                self.assertEqual(mocked.call_count, 3)
                sleep.assert_not_called()

    def test_round_cap_stops_and_reports(self):
        for module, core_name, batch in MODULES:
            with self.subTest(module=module.__name__), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                tasks = self._tasks(root, count=2)
                with (
                    mock.patch.object(module, core_name,
                                      side_effect=lambda **_: {"success": False, "error": "HTTP 503", "batch_retryable": True}) as mocked,
                    mock.patch.object(module.time, "sleep") as sleep,
                ):
                    results = batch(
                        tasks, "fake", "https://example.test/v1", "fake",
                        workers=1, max_retries=0,
                        batch_cooldown=5,
                        batch_failure_threshold=0.5,
                        max_rounds=2,
                    )

                # 首轮 2 个 + 第二轮 2 个，之后到顶停止，不再重跑
                self.assertEqual(mocked.call_count, 4)
                sleep.assert_called_once_with(5)
                self.assertTrue(all(not r["success"] for r in results))
                self.assertTrue(all(r["batch_rounds"] == 2 for r in results), results)
                self.assertTrue(all("批级重跑已达上限 2 轮" in r["error"] for r in results), results)

    def test_single_round_disables_batch_rerun(self):
        for module, core_name, batch in MODULES:
            with self.subTest(module=module.__name__), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp).resolve()
                tasks = self._tasks(root, count=2)
                with (
                    mock.patch.object(module, core_name,
                                      side_effect=lambda **_: {"success": False, "error": "HTTP 503", "batch_retryable": True}) as mocked,
                    mock.patch.object(module.time, "sleep") as sleep,
                ):
                    results = batch(
                        tasks, "fake", "https://example.test/v1", "fake",
                        workers=1, max_retries=0,
                        batch_cooldown=5,
                        batch_failure_threshold=0.5,
                        max_rounds=1,
                    )

                self.assertEqual(mocked.call_count, 2)
                sleep.assert_not_called()
                self.assertTrue(all("批级重跑已达上限 1 轮" in r["error"] for r in results), results)


class RetryCliTests(unittest.TestCase):
    @staticmethod
    def _run(script: str, *args: str) -> subprocess.CompletedProcess:
        root = Path(__file__).resolve().parents[1]
        return subprocess.run(
            [sys.executable, str(root / "scripts" / script), *args],
            capture_output=True, text=True, encoding="utf-8", timeout=10,
        )

    def test_help_lists_backoff_flags(self):
        flags = ("--retry-jitter", "--batch-cooldown",
                 "--batch-failure-threshold", "--max-rounds")
        for script in ("gen.py", "edit.py"):
            with self.subTest(script=script):
                result = self._run(script, "--help")
                self.assertEqual(result.returncode, 0)
                for flag in flags:
                    self.assertIn(flag, result.stdout)

    def test_rejects_out_of_range_jitter(self):
        with tempfile.TemporaryDirectory() as tmp:
            batch = Path(tmp) / "tasks.json"
            batch.write_text("[]", encoding="utf-8")
            for script in ("gen.py", "edit.py"):
                with self.subTest(script=script):
                    result = self._run(
                        script, "--batch", str(batch),
                        "--api-key", "unused", "--base-url", "http://127.0.0.1:1/v1",
                        "--retry-jitter", "0.8",
                    )
                    self.assertEqual(result.returncode, 2)
                    self.assertIn("--retry-jitter", result.stderr)

    def test_rejects_zero_rounds(self):
        with tempfile.TemporaryDirectory() as tmp:
            batch = Path(tmp) / "tasks.json"
            batch.write_text("[]", encoding="utf-8")
            for script in ("gen.py", "edit.py"):
                with self.subTest(script=script):
                    result = self._run(
                        script, "--batch", str(batch),
                        "--api-key", "unused", "--base-url", "http://127.0.0.1:1/v1",
                        "--max-rounds", "0",
                    )
                    self.assertEqual(result.returncode, 2)
                    self.assertIn("--max-rounds", result.stderr)


if __name__ == "__main__":
    unittest.main()
