"""GIF 输出路径的单元测试（离线，不调用外部 API）。"""
import base64
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from PIL import Image

from scripts import gen, edit, image_output as output
from scripts import model_profiles as profiles


def make_gif(width=512, height=512, frames=4, duration=100, loop=0):
    images = []
    for index in range(frames):
        frame = Image.new("P", (width, height), index * 40 % 256)
        images.append(frame)
    buffer = io.BytesIO()
    images[0].save(
        buffer,
        format="GIF",
        save_all=True,
        append_images=images[1:],
        duration=duration,
        loop=loop,
    )
    return buffer.getvalue()


def png_bytes():
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), "red").save(buffer, format="PNG")
    return buffer.getvalue()


class GifValidationTests(unittest.TestCase):
    def test_accepts_matching_animation(self):
        data = make_gif(frames=4, duration=100)
        self.assertEqual(
            output.validate_image_bytes(
                data,
                image_format="gif",
                expected_frames=4,
                expected_size=(512, 512),
                expected_delay_ms=100,
            ),
            data,
        )

    def test_rejects_wrong_frame_count(self):
        with self.assertRaisesRegex(output.ImageResponseError, "帧数"):
            output.validate_image_bytes(
                make_gif(frames=4), image_format="gif", expected_frames=9
            )

    def test_rejects_wrong_frame_duration(self):
        with self.assertRaisesRegex(output.ImageResponseError, "时长"):
            output.validate_image_bytes(
                make_gif(frames=2, duration=100),
                image_format="gif",
                expected_frames=2,
                expected_delay_ms=200,
            )

    def test_rejects_wrong_canvas_size(self):
        with self.assertRaisesRegex(output.ImageResponseError, "画布"):
            output.validate_image_bytes(
                make_gif(frames=2), image_format="gif", expected_size=(896, 512)
            )

    def test_rejects_single_frame_gif(self):
        buffer = io.BytesIO()
        Image.new("P", (64, 64), 1).save(buffer, format="GIF")
        with self.assertRaisesRegex(output.ImageResponseError, "动图"):
            output.validate_image_bytes(buffer.getvalue(), image_format="gif")

    def test_rejects_png_disguised_as_gif(self):
        with self.assertRaisesRegex(output.ImageResponseError, "GIF"):
            output.validate_image_bytes(png_bytes(), image_format="gif")

    def test_rejects_truncated_and_trailing_data(self):
        data = make_gif(frames=2)
        for broken in (data[:-8], data + b"junk"):
            with self.subTest(length=len(broken)):
                with self.assertRaises(output.ImageResponseError):
                    output.validate_image_bytes(broken, image_format="gif")

    def test_rejects_wrong_content_type(self):
        response = httpx.Response(
            200, headers={"Content-Type": "image/png"}, content=make_gif(frames=2)
        )
        with self.assertRaisesRegex(output.ImageResponseError, "Content-Type"):
            output.validate_image_response(response, image_format="gif")

    def test_base64_gif_round_trip(self):
        data = make_gif(frames=2)
        self.assertEqual(
            output.decode_base64_image(
                base64.b64encode(data).decode(),
                image_format="gif",
                expected_frames=2,
            ),
            data,
        )

    def test_gif_output_path_requires_gif_suffix(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            with self.assertRaisesRegex(output.OutputPathError, r"\.gif"):
                output.validate_output_path(root / "out.png", image_format="gif")
            self.assertEqual(
                output.validate_output_path(root / "out.gif", image_format="gif"),
                root / "out.gif",
            )

    def test_batch_preflight_honours_per_task_format(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            tasks = [
                {"prompt": "p", "output": str(root / "a.gif"), "output_format": "gif"},
                {"prompt": "p", "output": str(root / "a.gif"), "output_format": "gif"},
            ]
            with self.assertRaisesRegex(output.OutputPathError, "重复"):
                output.preflight_batch_outputs(tasks)

    def test_batch_preflight_accepts_cli_default_format(self):
        with tempfile.TemporaryDirectory() as tmp:
            tasks = [{"prompt": "p", "output": str(Path(tmp).resolve() / "a.gif")}]
            prepared = output.preflight_batch_outputs(tasks, default_output_format="gif")
            self.assertEqual(prepared[0]["output"], str(Path(tmp).resolve() / "a.gif"))

    def test_batch_preflight_rejects_unknown_format(self):
        with tempfile.TemporaryDirectory() as tmp:
            tasks = [{"prompt": "p", "output": str(Path(tmp) / "a.webp"), "output_format": "webp"}]
            with self.assertRaisesRegex(output.OutputPathError, "output_format"):
                output.preflight_batch_outputs(tasks)


class ModelProfileTests(unittest.TestCase):
    def test_default_model_is_2_6(self):
        self.assertEqual(profiles.DEFAULT_MODEL, "gpt-image-2.6-sunburst")

    def test_snapshot_names_match_profiles(self):
        profile = profiles.profile_for("gpt-image-2.6-flare-2026-11-04")
        self.assertIsNotNone(profile)
        self.assertTrue(profile.supports_gif)

    def test_derives_expected_gif_frame_sizes(self):
        self.assertEqual(profiles.derive_gif_frame_size("1:1", 16), "512x512")
        self.assertEqual(profiles.derive_gif_frame_size("16:9", 9), "896x512")
        self.assertEqual(profiles.derive_gif_frame_size("9:16", 9), "512x896")

    def test_every_derived_size_fits_its_sheet(self):
        for aspect in ("1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3", "21:9", "5:4", "4:5"):
            for frames in (2, 8, 9, 10, 12, 13, 16):
                with self.subTest(aspect=aspect, frames=frames):
                    size = profiles.derive_gif_frame_size(aspect, frames)
                    profiles.validate_gif_frame_size(size, frames)

    def test_rejects_gif_frame_sizes_that_cannot_fit(self):
        with self.assertRaisesRegex(ValueError, "放不进"):
            profiles.validate_gif_frame_size("1024x1024", 2)
        profiles.validate_gif_frame_size("768x768", 12)
        with self.assertRaisesRegex(ValueError, "放不进"):
            profiles.validate_gif_frame_size("768x768", 16)

    def test_static_size_rules(self):
        profiles.validate_static_size("1536x1024")
        for bad in ("512x512", "4000x1024", "1000x1024", "4000x2000"):
            with self.subTest(size=bad), self.assertRaises(ValueError):
                profiles.validate_static_size(bad)

    def test_known_models_reject_unsupported_features(self):
        with self.assertRaisesRegex(ValueError, "GIF"):
            profiles.resolve_request_options(
                model="gpt-image-2", aspect_ratio="1:1", size_map={}, output_format="gif"
            )
        with self.assertRaisesRegex(ValueError, "complexity"):
            profiles.resolve_request_options(
                model="gpt-image-2.5-sunburst", aspect_ratio="1:1", size_map={},
                complexity="high",
            )
        with self.assertRaisesRegex(ValueError, "quality"):
            profiles.resolve_request_options(
                model="gpt-image-2", aspect_ratio="1:1", size_map={}, quality="max"
            )

    def test_unknown_relay_alias_is_passed_through(self):
        options = profiles.resolve_request_options(
            model="my-relay-image", aspect_ratio="16:9", size_map={"16:9": "1536x1024"},
            output_format="gif", frame_count=4,
        )
        self.assertEqual(options["size"], "896x512")


class GifRequestTests(unittest.TestCase):
    def test_generate_payload_carries_gif_fields(self):
        gif = make_gif(frames=4, duration=100)
        response = httpx.Response(
            200,
            json={
                "output_format": "gif",
                "data": [{"b64_json": base64.b64encode(gif).decode()}],
            },
        )
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            gen, "_request_once", return_value=response
        ) as request:
            result = gen._generate_core(
                prompt="fox waves",
                api_key="key",
                base_url="https://example.test/v1",
                model="gpt-image-2.6-flare",
                output_format="gif",
                size="512x512",
                frame_count=4,
                frame_duration_ms=100,
                quality="low",
                complexity="low",
                output_path=str(Path(tmp).resolve() / "fox.gif"),
                max_retries=0,
            )

        self.assertTrue(result["success"], result)
        self.assertEqual(result["frames"], 4)
        payload = request.call_args.args[0]
        self.assertEqual(payload["output_format"], "gif")
        self.assertEqual(payload["frame_count"], 4)
        self.assertEqual(payload["frame_duration_ms"], 100)
        self.assertEqual(payload["quality"], "low")
        self.assertEqual(payload["complexity"], "low")
        self.assertEqual(payload["size"], "512x512")

    def test_generate_rejects_gif_on_unsupported_model_before_request(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            gen, "_request_once", side_effect=AssertionError("request called")
        ):
            result = gen._generate_core(
                prompt="fox waves",
                api_key="key",
                base_url="https://example.test/v1",
                model="gpt-image-2",
                output_format="gif",
                output_path=str(Path(tmp).resolve() / "fox.gif"),
                max_retries=0,
            )
        self.assertFalse(result["success"])
        self.assertIn("GIF", result["error"])

    def test_generate_rejects_mismatched_declared_format(self):
        response = httpx.Response(
            200,
            json={
                "output_format": "png",
                "data": [{"b64_json": base64.b64encode(make_gif()).decode()}],
            },
        )
        with tempfile.TemporaryDirectory() as tmp, patch.object(
            gen, "_request_once", return_value=response
        ):
            result = gen._generate_core(
                prompt="fox waves",
                api_key="key",
                base_url="https://example.test/v1",
                model="gpt-image-2.6-flare",
                output_format="gif",
                output_path=str(Path(tmp).resolve() / "fox.gif"),
                max_retries=0,
            )
        self.assertFalse(result["success"])
        self.assertIn("格式", result["error"])

    def test_edit_payload_carries_gif_fields(self):
        gif = make_gif(frames=2, duration=200)
        response = httpx.Response(
            200,
            json={
                "output_format": "gif",
                "data": [{"b64_json": base64.b64encode(gif).decode()}],
            },
        )
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            source = root / "source.png"
            source.write_bytes(png_bytes())
            with patch.object(edit, "_request_once", return_value=response) as request:
                result = edit._edit_core(
                    input_image=str(source),
                    prompt="make it wave",
                    api_key="key",
                    base_url="https://example.test/v1",
                    model="gpt-image-2.6-sunburst",
                    output_format="gif",
                    size="512x512",
                    frame_count=2,
                    frame_duration_ms=200,
                    output_path=str(root / "wave.gif"),
                    max_retries=0,
                )

        self.assertTrue(result["success"], result)
        extra = request.call_args.args[7]
        self.assertEqual(extra["output_format"], "gif")
        self.assertEqual(extra["frame_count"], 2)
        self.assertEqual(extra["frame_duration_ms"], 200)


if __name__ == "__main__":
    unittest.main()
