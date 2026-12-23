#!/usr/bin/env python3
"""heige-image 图生图 / 图片编辑脚本 - 走任意 OpenAI 兼容图像编辑 API。

上传一张或多张本地图片 + 一段文字编辑描述，模型按描述改图生成新图。
多图时图1 是基底图，图2 及之后是人脸 / 风格参考图，prompt 里按「图1/图2」指代。
和 gen.py（文生图）配套：gen.py 打 /images/generations，本脚本打 /images/edits。

API 通用化设计（与 gen.py 完全一致的配置约定）：
  - 对接任意 OpenAI 兼容的图像编辑接口（官方 https://api.openai.com/v1 或任意中转）
  - base_url / api_key / model 三项可配，优先级都是 CLI > 环境变量 > 配置文件 > 默认值
  - 配置文件在 ~/.heige-image/config.json，存 base_url + api_key + model
  - 国内想直接改图可以用 gptx.cc 这个渠道（OpenAI 兼容且支持 /images/edits）

脚本特性：
  - 默认三尺寸映射（方 / 横 / 竖）；gpt-image-2.5 / 2.6 可用 --size 指定精确像素
  - gpt-image-2.6 支持把一张静图改成动态 GIF（--output-format gif）
  - multipart/form-data 上传原图，图片 < 10MB，支持 jpg/jpeg/png/webp/gif
  - 下载使用有界流式读取并跟随重定向，避免 301 掉图和超大响应耗尽内存
  - --input + --prompt：单张编辑；--input 可重复传入实现多图输入
  - 单图走 image 字段，多图走多个 image[] 字段（两种 multipart 形态服务端都认）
  - --batch：并发批量编辑，JSON 任务格式，input 字段接受字符串或数组

配置 API（任选一种）：
    # 1. 配置文件 ~/.heige-image/config.json
    {"base_url": "https://api.gptx.cc/v1", "api_key": "sk-xxx", "model": "gpt-image-2.6-sunburst"}

    # 2. 环境变量
    export HEIGE_IMAGE_BASE_URL=https://api.gptx.cc/v1
    export HEIGE_IMAGE_API_KEY=sk-xxx
    export HEIGE_IMAGE_MODEL=gpt-image-2.6-sunburst

    # 3. 命令行参数（优先级最高）
    python edit.py --base-url https://api.gptx.cc/v1 --api-key sk-xxx ...

用法:
    # 单张编辑
    python edit.py --input photo.jpg --prompt "把背景换成雪景，人物姿态不变" \
                   [-ar 1:1] [-o ./outimage/edited.png] [--retry 3]

    # 多图输入（--input 可重复，图1=基底，图2+=人脸/风格参考）
    python edit.py --input scene.jpg --input face.jpg \
                   --prompt "把图2的人物自然融入图1的场景" [-o ./outimage/merged.png]

    # 图生 GIF（参考图 + 动作描述，仅 gpt-image-2.6 系列）
    python edit.py --input photo.png --prompt "the character waves, seamless loop" \
                   --output-format gif --frame-count 9 --frame-duration-ms 200 \
                   [-ar 1:1] -o ./outimage/wave.gif

    # 并发批量编辑（batch JSON 里 input 接受字符串或数组）
    python edit.py --batch tasks.json [--workers 2] [--retry 3]
        [--retry-jitter 0.5] [--batch-cooldown 60] [--batch-failure-threshold 0.5] [--max-rounds 2]
"""

from __future__ import annotations

import argparse
import base64
import binascii
import io
import json
import mimetypes
import os
import random
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

try:
    import httpx
except ImportError:
    print("错误: 需要 httpx 库，请执行: pip install httpx", file=sys.stderr)
    sys.exit(1)

try:
    from .image_output import (
        ImageResponseError,
        OutputPathError,
        atomic_write_image,
        output_failure,
        unknown_outcome,
        RETRYABLE_STATUS_CODES,
        UNCERTAIN_STATUS_CODES,
        retry_output_io,
        decode_base64_image,
        download_image_bytes,
        extract_image_result,
        validate_image_bytes,
        redact_url,
        validate_image_response,
        validate_image_url,
        validate_output_path,
        preflight_batch_outputs,
        validate_reference_image,
    )
except ImportError:
    from image_output import (
        ImageResponseError,
        OutputPathError,
        atomic_write_image,
        output_failure,
        unknown_outcome,
        RETRYABLE_STATUS_CODES,
        UNCERTAIN_STATUS_CODES,
        retry_output_io,
        decode_base64_image,
        download_image_bytes,
        extract_image_result,
        validate_image_bytes,
        redact_url,
        validate_image_response,
        validate_image_url,
        validate_output_path,
        preflight_batch_outputs,
        validate_reference_image,
    )

try:
    from .model_profiles import (
        DEFAULT_MODEL,
        DEFAULT_OUTPUT_FORMAT,
        VALID_COMPLEXITIES,
        VALID_OUTPUT_FORMATS,
        gif_error_hint,
        parse_size,
        resolve_request_options,
    )
except ImportError:
    from model_profiles import (
        DEFAULT_MODEL,
        DEFAULT_OUTPUT_FORMAT,
        VALID_COMPLEXITIES,
        VALID_OUTPUT_FORMATS,
        gif_error_hint,
        parse_size,
        resolve_request_options,
    )

# ---------------------------------------------------------------------------
# 渠道配置（通用：对接任意 OpenAI 兼容图像编辑 API，与 gen.py 同一套约定）
# ---------------------------------------------------------------------------

DEFAULT_BASE_URL = "https://api.openai.com/v1"
CONFIG_DIR = Path.home() / ".heige-image"
CONFIG_FILE = CONFIG_DIR / "config.json"
# 默认输出目录锚到脚本所在工程的 outimage/，不受调用时 cwd 影响
OUTPUT_DIR = Path(__file__).resolve().parent.parent / "outimage"

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

VALID_ASPECT_RATIOS = [
    "1:1", "16:9", "9:16", "4:3", "3:4",
    "3:2", "2:3", "21:9", "5:4", "4:5",
]

# aspect_ratio -> size（默认三桶映射；2.5 / 2.6 可用 --size 指定精确像素）
ASPECT_SIZE_MAP = {
    "1:1": "1024x1024",
    "16:9": "1536x1024",
    "9:16": "1024x1536",
    "4:3": "1536x1024",
    "3:4": "1024x1536",
    "3:2": "1536x1024",
    "2:3": "1024x1536",
    "21:9": "1536x1024",
    "5:4": "1536x1024",
    "4:5": "1024x1536",
}

SUPPORTED_IMAGE_FORMATS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
MAX_IMAGE_SIZE_MB = 10
TIMEOUT_SECONDS = 600
# 单任务指数退避的封顶秒数；重试抖动最多在此基础上再加 50%，总等待仍不超过这个值
RETRY_MAX_DELAY_SECONDS = 60
# 单任务重试抖动比例：在指数退避上叠加 0～该比例的随机等待，打散多线程同时重试的尖峰
DEFAULT_RETRY_JITTER = 0.5
# 批级重跑：可重试失败比例超过阈值才开下一轮，轮与轮之间先冷却，轮数到顶就停
DEFAULT_BATCH_COOLDOWN_SECONDS = 60
DEFAULT_BATCH_FAILURE_THRESHOLD = 0.5
DEFAULT_BATCH_MAX_ROUNDS = 2

_print_lock = threading.Lock()


def _retry_delay(attempt: int, jitter_ratio: float = DEFAULT_RETRY_JITTER) -> float:
    """第 attempt 次重试的等待秒数。

    指数退避（2、4、8……封顶 60s）上叠加 0～jitter_ratio 比例的随机抖动，
    避免批量并发时多个线程同一秒撞回上游。总等待仍以 RETRY_MAX_DELAY_SECONDS 封顶。
    """
    base = min(2 ** attempt, RETRY_MAX_DELAY_SECONDS)
    if jitter_ratio <= 0:
        return float(base)
    delay = base + random.uniform(0, base * jitter_ratio)
    return min(delay, float(RETRY_MAX_DELAY_SECONDS))


def _safe_print(msg, *, file=None):
    # 批量并发下用锁串行打印，日志不串行
    with _print_lock:
        print(msg, file=file or sys.stdout, flush=True)


# ---------------------------------------------------------------------------
# API 配置管理（base_url / api_key / model 三项，~/.heige-image/config.json）
# ---------------------------------------------------------------------------

def _load_config() -> dict:
    if not CONFIG_FILE.exists():
        return {}
    try:
        loaded = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        return loaded if isinstance(loaded, dict) else {}
    except (json.JSONDecodeError, UnicodeDecodeError, OSError):
        return {}


def _config_str(config: dict, key: str) -> str:
    val = config.get(key)
    return val.strip() if isinstance(val, str) else ""


def resolve_api_key(cli_key: str | None = None, config: dict | None = None) -> str:
    # 优先级：命令行 > 环境变量 > 配置文件
    if cli_key:
        return cli_key.strip()

    env_key = os.environ.get("HEIGE_IMAGE_API_KEY", "").strip()
    if env_key:
        return env_key

    if config is None:
        config = _load_config()
    file_key = _config_str(config, "api_key")
    if file_key:
        return file_key

    print(
        "错误: 未找到 API Key。请通过以下方式之一配置：\n"
        f"  1. 写配置文件 {CONFIG_FILE}，内容: "
        "{\"base_url\": \"https://api.gptx.cc/v1\", \"api_key\": \"sk-xxx\", \"model\": \"gpt-image-2.6-sunburst\"}\n"
        "  2. 设置环境变量 HEIGE_IMAGE_API_KEY=sk-xxx\n"
        "  3. 使用 --api-key sk-xxx 命令行参数",
        file=sys.stderr,
    )
    sys.exit(1)


def resolve_base_url(cli_base_url: str | None = None, config: dict | None = None) -> str:
    # 优先级：命令行 > 环境变量 > 配置文件 > 默认 OpenAI 官方
    if cli_base_url:
        base = cli_base_url.strip()
    elif os.environ.get("HEIGE_IMAGE_BASE_URL", "").strip():
        base = os.environ["HEIGE_IMAGE_BASE_URL"].strip()
    else:
        if config is None:
            config = _load_config()
        base = _config_str(config, "base_url") or DEFAULT_BASE_URL
    return base.rstrip("/")


def resolve_model(cli_model: str | None = None, config: dict | None = None) -> str:
    # 优先级：命令行 > 环境变量 > 配置文件 > 默认 gpt-image-2.6-sunburst
    if cli_model:
        return cli_model.strip()
    env_model = os.environ.get("HEIGE_IMAGE_MODEL", "").strip()
    if env_model:
        return env_model
    if config is None:
        config = _load_config()
    return _config_str(config, "model") or DEFAULT_MODEL


# ---------------------------------------------------------------------------
# 图片读取
# ---------------------------------------------------------------------------

def _input_paths(value) -> list[str]:
    if isinstance(value, (str, Path)):
        value = [value]
    if not isinstance(value, (list, tuple)) or not value:
        raise ValueError("input 不能为空，须为图片路径或路径列表")
    if not all(isinstance(p, (str, Path)) and str(p).strip() for p in value):
        raise ValueError("input 必须是图片路径或非空路径列表")
    return [str(p) for p in value]


def _preflight_inputs(value, outputs: dict[Path, int], index: int) -> None:
    # Discard one reference at a time instead of keeping the entire batch in memory.
    for path in _input_paths(value):
        owner = outputs.get(Path(path).resolve(strict=True))
        if owner is not None and owner != index:
            raise ValueError(f"参考图会被任务 #{owner} 覆盖，请为两项指定独立路径")
        validate_reference_image(read_image_bytes(path)[0])


def read_image_bytes(image_path: str) -> tuple[bytes, str]:
    path = Path(image_path)

    if not path.exists():
        raise FileNotFoundError(f"图片文件不存在: {image_path}")

    if not path.is_file():
        raise ValueError(f"图片路径必须是普通文件: {image_path}")
    suffix = path.suffix.lower()
    if suffix not in SUPPORTED_IMAGE_FORMATS:
        raise ValueError(
            f"不支持的图片格式 '{suffix}'，支持: {', '.join(sorted(SUPPORTED_IMAGE_FORMATS))}"
        )

    size_mb = path.stat().st_size / (1024 * 1024)
    if size_mb > MAX_IMAGE_SIZE_MB:
        raise ValueError(f"图片过大 ({size_mb:.1f}MB)，建议 < {MAX_IMAGE_SIZE_MB}MB")

    mime_type, _ = mimetypes.guess_type(str(path))
    if not mime_type or not mime_type.startswith("image/"):
        mime_type = "image/png"

    return path.read_bytes(), mime_type


def _suffix_from_mime(mime_type: str) -> str:
    map_ = {
        "image/png": ".png",
        "image/jpeg": ".jpg",
        "image/webp": ".webp",
        "image/gif": ".gif",
    }
    return map_.get(mime_type, ".png")


# ---------------------------------------------------------------------------
# 请求（multipart/form-data，打 /images/edits）
# ---------------------------------------------------------------------------

def _request_once(
    prompt: str,
    images: list,
    timeout: int,
    api_key: str,
    base_url: str,
    model: str,
    size: str,
    extra_fields: dict | None = None,
) -> httpx.Response:
    url = f"{base_url}/images/edits"

    parts = []
    for idx, (image_bytes, mime_type) in enumerate(images):
        filename = f"image{idx}{_suffix_from_mime(mime_type)}"
        parts.append((filename, io.BytesIO(image_bytes), mime_type))

    # 单图沿用 image 字段（与旧版请求完全一致），多图走 image[] 列表
    if len(parts) == 1:
        files = {"image": parts[0]}
    else:
        files = [("image[]", part) for part in parts]

    with httpx.Client(timeout=timeout) as client:
        data = {
            "model": model,
            "prompt": prompt,
            "size": size,
        }
        if extra_fields:
            data.update(extra_fields)
        return client.post(
            url,
            files=files,
            data=data,
            headers={"Authorization": f"Bearer {api_key}"},
        )


# ---------------------------------------------------------------------------
# 核心编辑逻辑
# ---------------------------------------------------------------------------

def _edit_core(
    input_image,
    prompt: str,
    api_key: str,
    base_url: str,
    model: str,
    aspect_ratio: str = "1:1",
    output_path: str | None = None,
    max_retries: int = 3,
    task_label: str = "",
    *,
    output_format: str = DEFAULT_OUTPUT_FORMAT,
    size: str | None = None,
    quality: str | None = None,
    complexity: str | None = None,
    frame_count: int | None = None,
    frame_duration_ms: int | None = None,
    retry_jitter: float = DEFAULT_RETRY_JITTER,
) -> dict:
    tag = f"[heige-image 编辑{' ' + task_label if task_label else ''}]"
    try:
        options = resolve_request_options(
            model=model,
            aspect_ratio=aspect_ratio,
            size_map=ASPECT_SIZE_MAP,
            output_format=output_format,
            size=size,
            quality=quality,
            complexity=complexity,
            frame_count=frame_count,
            frame_duration_ms=frame_duration_ms,
        )
    except ValueError as e:
        return {"success": False, "error": str(e)}

    output_format = options["output_format"]
    if output_path is None:
        output_path = str(OUTPUT_DIR / f"output.{output_format}")
    try:
        output_path = str(validate_output_path(output_path, image_format=output_format))
    except (OSError, OutputPathError) as e:
        return {"success": False, "error": f"输出路径校验失败: {e}"}

    # input_image 接受字符串（单图）或路径列表（多图，图1=基底，图2+=参考）
    images = []
    try:
        input_paths = _input_paths(input_image)
        for i, p in enumerate(input_paths):
            image_bytes, mime_type = read_image_bytes(p)
            images.append((image_bytes, mime_type))
            role = "" if len(input_paths) == 1 else f"（图{i + 1}{'·基底' if i == 0 else '·参考'}）"
            _safe_print(f"{tag} 输入图片{role}: {p} ({mime_type})")
    except (OSError, ValueError) as e:
        return {"success": False, "error": str(e)}

    resolved_size = options["size"]
    extra_fields = {}
    if output_format != "png":
        extra_fields["output_format"] = output_format
    if options["quality"]:
        extra_fields["quality"] = options["quality"]
    if options["complexity"]:
        extra_fields["complexity"] = options["complexity"]
    if output_format == "gif":
        extra_fields["frame_count"] = options["frame_count"]
        extra_fields["frame_duration_ms"] = options["frame_duration_ms"]

    _safe_print(f"{tag} 正在编辑图片...")
    _safe_print(f"{tag}   编辑描述: {prompt[:80]}{'...' if len(prompt) > 80 else ''}")
    if size:
        size_label = f"尺寸 {resolved_size}（--size 覆盖比例桶）"
    else:
        size_label = f"宽高比 {aspect_ratio} -> {resolved_size}"
    if output_format == "gif":
        _safe_print(
            f"{tag}   GIF: 每帧 {size_label} | "
            f"{options['frame_count']} 帧 × {options['frame_duration_ms']}ms"
            f"（循环 {options['frame_count'] * options['frame_duration_ms'] / 1000:.1f}s）"
            f" | 超时: {TIMEOUT_SECONDS}s"
        )
    else:
        _safe_print(f"{tag}   {size_label} | 超时: {TIMEOUT_SECONDS}s")

    resp = None
    last_error = None
    elapsed = 0.0

    for attempt in range(max_retries + 1):
        if attempt > 0:
            # 指数退避 + 随机抖动，封顶 60s
            delay = _retry_delay(attempt, retry_jitter)
            _safe_print(f"{tag} 第 {attempt}/{max_retries} 次重试，等待 {delay:.1f}s ...")
            time.sleep(delay)

        _safe_print(f"{tag} 发送请求 (attempt {attempt + 1})")

        t0 = time.time()
        try:
            resp = _request_once(
                prompt, images,
                TIMEOUT_SECONDS, api_key, base_url, model, resolved_size,
                extra_fields,
            )
        except (httpx.ConnectTimeout, httpx.PoolTimeout, httpx.ConnectError) as error:
            last_error = f"未能建立连接（{type(error).__name__}）"
            _safe_print(f"{tag} {last_error}", file=sys.stderr)
            continue
        except httpx.HTTPError as error:
            return unknown_outcome(type(error).__name__)

        elapsed = time.time() - t0

        if resp.status_code == 200:
            _safe_print(f"{tag} API 响应成功，耗时 {elapsed:.1f}s")
            break

        if resp.status_code in UNCERTAIN_STATUS_CODES:
            return unknown_outcome(f"HTTP {resp.status_code}", resp)

        if resp.status_code in RETRYABLE_STATUS_CODES and attempt < max_retries:
            try:
                err_body = resp.json()
                err_msg = err_body.get("error", {}).get("message", resp.text[:200])
            except Exception:
                err_msg = resp.text[:200]
            last_error = f"HTTP {resp.status_code}: {err_msg}"
            _safe_print(f"{tag} 收到 {resp.status_code}，将重试", file=sys.stderr)
            continue

        try:
            err_detail = json.dumps(resp.json(), indent=2, ensure_ascii=False)[:500]
        except Exception:
            err_detail = resp.text[:500]
        if output_format == "gif" and resp.status_code == 400:
            err_detail += gif_error_hint(err_detail)
        return {"success": False, "error": f"HTTP {resp.status_code}: {err_detail}",
                "batch_retryable": resp.status_code in RETRYABLE_STATUS_CODES}
    else:
        return {"success": False, "error": f"重试 {max_retries} 次仍然失败。最后错误: {last_error}",
                "batch_retryable": True}

    try:
        image_url, b64_data = extract_image_result(resp, image_format=output_format)
    except ImageResponseError as e:
        return output_failure(resp, str(e))

    expected_size = parse_size(resolved_size)
    validate_kwargs = {
        "image_format": output_format,
        "expected_frames": options["frame_count"] if output_format == "gif" else None,
        "expected_size": expected_size if output_format == "gif" else None,
        "expected_delay_ms": options["frame_duration_ms"] if output_format == "gif" else None,
    }

    if image_url:
        try:
            validate_image_url(image_url)
            _safe_print(f"{tag} 下载图片 from: {redact_url(image_url)}")
            out_bytes = retry_output_io(download_image_bytes, image_url, timeout=90, **validate_kwargs)
        except (httpx.HTTPError, OSError, ImageResponseError) as e:
            return output_failure(resp, f"图片下载校验失败: {e}")
    else:
        _safe_print(f"{tag} 解码 base64 图片...")
        try:
            out_bytes = decode_base64_image(b64_data, **validate_kwargs)
        except (binascii.Error, ValueError, ImageResponseError) as e:
            return output_failure(resp, f"base64 图片校验失败: {e}")

    try:
        out = retry_output_io(atomic_write_image, output_path, out_bytes, **validate_kwargs)
    except (OSError, OutputPathError, ImageResponseError) as e:
        return output_failure(resp, f"图片写入失败: {e}")

    size_kb = len(out_bytes) / 1024
    _safe_print(f"{tag} 编辑完成，大小 {size_kb:.0f}KB -> {out}")

    return {
        "success": True,
        "path": str(out),
        "format": output_format,
        "size": resolved_size,
        "frames": options["frame_count"] if output_format == "gif" else 1,
        "size_kb": round(size_kb, 1),
        "elapsed": round(elapsed, 1),
    }


def edit(
    input_image,
    prompt: str,
    api_key: str,
    base_url: str,
    model: str,
    aspect_ratio: str = "1:1",
    output_path: str | None = None,
    max_retries: int = 3,
    *,
    output_format: str = DEFAULT_OUTPUT_FORMAT,
    size: str | None = None,
    quality: str | None = None,
    complexity: str | None = None,
    frame_count: int | None = None,
    frame_duration_ms: int | None = None,
    retry_jitter: float = DEFAULT_RETRY_JITTER,
) -> str:
    result = _edit_core(
        input_image=input_image,
        prompt=prompt,
        api_key=api_key,
        base_url=base_url,
        model=model,
        aspect_ratio=aspect_ratio,
        output_path=output_path,
        max_retries=max_retries,
        output_format=output_format,
        size=size,
        quality=quality,
        complexity=complexity,
        frame_count=frame_count,
        frame_duration_ms=frame_duration_ms,
        retry_jitter=retry_jitter,
    )
    if not result["success"]:
        print(f"错误: {result['error']}", file=sys.stderr)
        sys.exit(1)
    return result["path"]


# ---------------------------------------------------------------------------
# 并发批量
# ---------------------------------------------------------------------------

def edit_batch(
    tasks: list,
    api_key: str,
    base_url: str,
    model: str,
    workers: int = 0,
    max_retries: int = 3,
    *,
    output_format: str = DEFAULT_OUTPUT_FORMAT,
    size: str | None = None,
    quality: str | None = None,
    complexity: str | None = None,
    frame_count: int | None = None,
    frame_duration_ms: int | None = None,
    retry_jitter: float = DEFAULT_RETRY_JITTER,
    batch_cooldown: int = DEFAULT_BATCH_COOLDOWN_SECONDS,
    batch_failure_threshold: float = DEFAULT_BATCH_FAILURE_THRESHOLD,
    max_rounds: int = DEFAULT_BATCH_MAX_ROUNDS,
) -> list:
    try:
        tasks = preflight_batch_outputs(tasks, default_output_format=output_format)
    except (OSError, ValueError, TypeError) as exc:
        return [{"success": False, "index": i, "error": f"批量输出校验失败: {exc}"}
                for i in range(len(tasks))]
    # 全部任务的模型能力 / 参数在发第一个付费请求前校验完。
    outputs = {Path(task["output"]): i for i, task in enumerate(tasks, start=1)}
    for index, task in enumerate(tasks, start=1):
        try:
            if not isinstance(task.get("prompt"), str) or not task["prompt"].strip():
                raise ValueError("prompt 必须是非空字符串")
            resolve_request_options(
                model=model,
                aspect_ratio=task.get("aspect_ratio", "1:1"),
                size_map=ASPECT_SIZE_MAP,
                output_format=task.get("output_format", output_format),
                size=task.get("size", size),
                quality=task.get("quality", quality),
                complexity=task.get("complexity", complexity),
                frame_count=task.get("frame_count", frame_count),
                frame_duration_ms=task.get("frame_duration_ms", frame_duration_ms),
            )
            _preflight_inputs(task.get("input"), outputs, index)
        except (OSError, ValueError) as exc:
            return [{"success": False, "index": i, "error": f"任务 #{index} 参数校验失败: {exc}"}
                    for i in range(len(tasks))]
    num_tasks = len(tasks)

    if workers <= 0:
        workers = min(num_tasks, 2)
    workers = max(1, min(workers, num_tasks))
    max_rounds = max(1, max_rounds)

    print(
        f"[heige-image 批量编辑] 共 {num_tasks} 个任务，并发数: {workers}，"
        f"最多 {max_rounds} 轮（可重试失败比例 > {batch_failure_threshold:.0%} 才开下一轮，"
        f"冷却 {batch_cooldown}s）"
    )

    t_start = time.time()
    results = [None] * num_tasks

    def _run_task(index: int, task: dict) -> tuple:
        result = _edit_core(
            input_image=task["input"],
            prompt=task["prompt"],
            api_key=api_key,
            base_url=base_url,
            model=model,
            aspect_ratio=task.get("aspect_ratio", "1:1"),
            output_path=task["output"],
            max_retries=max_retries,
            task_label=f"#{index + 1}",
            output_format=task.get("output_format", output_format),
            size=task.get("size", size),
            quality=task.get("quality", quality),
            complexity=task.get("complexity", complexity),
            frame_count=task.get("frame_count", frame_count),
            frame_duration_ms=task.get("frame_duration_ms", frame_duration_ms),
            retry_jitter=retry_jitter,
        )
        result["index"] = index
        return index, result

    # 每轮只跑上一轮可重试的任务；成功的不再重复请求，避免白烧额度。
    pending = list(range(num_tasks))
    rounds_used = 0
    for round_index in range(1, max_rounds + 1):
        if round_index > 1:
            _safe_print(
                f"[heige-image 批量编辑] 第 {round_index}/{max_rounds} 轮："
                f"冷却 {batch_cooldown}s 后重跑 {len(pending)} 个失败任务 ..."
            )
            if batch_cooldown > 0:
                time.sleep(batch_cooldown)

        rounds_used = round_index
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(_run_task, i, tasks[i]): i
                for i in pending
            }
            for future in as_completed(futures):
                idx = futures[future]
                try:
                    _, result = future.result()
                except Exception as exc:
                    result = {"success": False, "index": idx, "error": f"任务异常: {exc}"}
                results[idx] = result
                status = "OK" if result["success"] else "FAIL"
                _safe_print(f"[heige-image 批量编辑] 任务 #{idx + 1} {status}")

        # 只重发明确标记的请求失败。响应校验、下载、写盘及未知异常均不可重发。
        failed = [i for i in pending if not results[i]["success"] and results[i].get("batch_retryable")]
        if not failed:
            break

        # 可重试失败比例按整批算：少量任务偶发失败交给单任务重试兜底，不再整批回头砸上游。
        failed_ratio = len(failed) / num_tasks
        _safe_print(
            f"[heige-image 批量编辑] 第 {round_index}/{max_rounds} 轮可重试失败 "
            f"{len(failed)}/{num_tasks}（{failed_ratio:.0%}）"
        )
        if failed_ratio <= batch_failure_threshold:
            break
        if round_index >= max_rounds:
            _safe_print(
                f"[heige-image 批量编辑] 已达批级重跑上限 {max_rounds} 轮，停止重跑；"
                f"仍有 {len(failed)} 个任务失败",
                file=sys.stderr,
            )
            for idx in failed:
                results[idx]["batch_rounds"] = round_index
                results[idx]["error"] = (
                    f"{results[idx].get('error', '')}"
                    f"（批级重跑已达上限 {max_rounds} 轮）"
                )
            break
        pending = failed

    t_total = time.time() - t_start
    ok = sum(1 for r in results if r and r["success"])
    print(
        f"\n[heige-image 批量编辑] 全部完成: {ok}/{num_tasks} 成功，"
        f"共 {rounds_used} 轮，总耗时 {t_total:.1f}s"
    )

    return results


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="heige-image - 走任意 OpenAI 兼容图像编辑 API 的图生图脚本",
        epilog="上传本地图片 + 文字描述，模型按描述改图生成新图。",
    )

    parser.add_argument(
        "--base-url", default=None,
        help="API 基址（优先级 CLI > 环境变量 HEIGE_IMAGE_BASE_URL > 配置文件 > 默认 https://api.openai.com/v1）",
    )
    parser.add_argument(
        "--api-key", default=None,
        help="API Key（优先级 CLI > 环境变量 HEIGE_IMAGE_API_KEY > 配置文件 ~/.heige-image/config.json）",
    )
    parser.add_argument(
        "--model", default=None,
        help="模型名（优先级 CLI > 环境变量 HEIGE_IMAGE_MODEL > 配置文件 > 默认 gpt-image-2.6-sunburst）",
    )
    parser.add_argument(
        "--output-format", default=DEFAULT_OUTPUT_FORMAT, choices=VALID_OUTPUT_FORMATS,
        help="输出格式：png（默认）或 gif（动图，仅 gpt-image-2.6 系列）",
    )
    parser.add_argument(
        "--size", default=None, metavar="WxH",
        help="自定义像素尺寸（宽高均为 16 的倍数；GIF 模式下表示每一帧的尺寸）",
    )
    parser.add_argument(
        "--quality", default=None, choices=["low", "medium", "high", "xhigh", "max", "auto"],
        help="画质档位（2.6 / 2.5 支持 xhigh、max；gpt-image-2 只到 high）",
    )
    parser.add_argument(
        "--complexity", default=None, choices=VALID_COMPLEXITIES,
        help="构图规划复杂度（仅 gpt-image-2.6；不传用模型默认）",
    )
    parser.add_argument(
        "--frame-count", type=int, default=None, metavar="N",
        help="GIF 帧数 2～16（默认 9，仅 --output-format gif）",
    )
    parser.add_argument(
        "--frame-duration-ms", type=int, default=None, metavar="MS",
        help="GIF 每帧时长 20～2000 毫秒（默认 200，按 10ms 取整）",
    )

    parser.add_argument(
        "--input", "-i", action="append", default=None,
        help="输入图片路径，可重复传入多张（图1=基底图，图2+=人脸/风格参考图；单图模式必填）",
    )
    parser.add_argument(
        "--prompt", "-p", default=None,
        help="编辑描述提示词（单图模式，必填）",
    )
    parser.add_argument(
        "--aspect-ratio", "-ar", default="1:1",
        choices=VALID_ASPECT_RATIOS, help="输出图片宽高比（默认: 1:1）",
    )
    parser.add_argument(
        "--output", "-o", default=None,
        help="输出文件路径（默认 outimage/output.<格式>）",
    )

    parser.add_argument(
        "--batch", "-b", default=None, metavar="JSON_FILE",
        help="批量任务 JSON 文件路径（与 --input/--prompt 互斥）",
    )
    parser.add_argument(
        "--workers", "-w", type=int, default=0,
        help="并发 worker 数（默认: 自动）",
    )

    parser.add_argument(
        "--retry", "-r", type=int, default=3,
        choices=range(0, 11), metavar="0-10",
        help="每个任务的最大重试次数（默认: 3）",
    )

    parser.add_argument(
        "--retry-jitter", type=float, default=DEFAULT_RETRY_JITTER, metavar="0-0.5",
        help="每次重试在指数退避上叠加 0～50%% 的随机抖动，打散并发重试尖峰（默认: %(default)s，0 关闭）",
    )
    parser.add_argument(
        "--batch-cooldown", type=int, default=DEFAULT_BATCH_COOLDOWN_SECONDS, metavar="SECONDS",
        help="批级重跑前的冷却秒数，给上游喘息时间（默认: %(default)s，0 关闭冷却）",
    )
    parser.add_argument(
        "--batch-failure-threshold", type=float, default=DEFAULT_BATCH_FAILURE_THRESHOLD,
        metavar="0-1",
        help="单轮可重试失败比例超过该值才开下一轮批级重跑（默认: %(default)s，范围 0～1）",
    )
    parser.add_argument(
        "--max-rounds", type=int, default=DEFAULT_BATCH_MAX_ROUNDS, metavar="N",
        help="一批任务最多跑几轮（含首轮），到顶停止重跑并报错（默认: %(default)s）",
    )

    args = parser.parse_args()

    if args.batch and (args.input or args.prompt):
        parser.error("--batch 和 --input/--prompt 不能同时使用")
    if not args.batch and (not args.input or not args.prompt):
        parser.error("单图模式必须同时指定 --input 和 --prompt，或使用 --batch 批量模式")
    if not 0 <= args.retry_jitter <= 0.5:
        parser.error("--retry-jitter 必须在 0 到 0.5 之间")
    if args.batch_cooldown < 0:
        parser.error("--batch-cooldown 不能为负数")
    if not 0 <= args.batch_failure_threshold <= 1:
        parser.error("--batch-failure-threshold 必须在 0 到 1 之间")
    if args.max_rounds < 1:
        parser.error("--max-rounds 必须不小于 1")

    # 配置文件读一次复用
    config = _load_config()
    base_url = resolve_base_url(args.base_url, config)
    api_key = resolve_api_key(args.api_key, config)
    model = resolve_model(args.model, config)
    if model.strip().lower() == "gpt-image-2":
        print(
            "提示: gpt-image-2 将于 2027-02-10 下线，建议改用 gpt-image-2.6-sunburst"
            "（或 gpt-image-2.6-flare）。",
            file=sys.stderr,
        )

    if args.batch:
        batch_path = Path(args.batch)
        if not batch_path.exists():
            print(f"错误: 批量任务文件不存在: {batch_path}", file=sys.stderr)
            sys.exit(1)

        try:
            tasks = json.loads(batch_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError, OSError) as e:
            print(f"错误: 解析批量任务文件失败: {e}", file=sys.stderr)
            sys.exit(1)

        if not isinstance(tasks, list) or not tasks:
            print("错误: 批量任务文件必须是非空 JSON 数组", file=sys.stderr)
            sys.exit(1)

        for i, t in enumerate(tasks):
            if not isinstance(t, dict):
                print(f"错误: 任务 #{i + 1} 必须是 JSON 对象", file=sys.stderr)
                sys.exit(1)
            for field in ("input", "prompt", "output"):
                if field not in t:
                    print(f"错误: 任务 #{i + 1} 缺少必填字段 '{field}'", file=sys.stderr)
                    sys.exit(1)
            inp = t["input"]
            input_ok = isinstance(inp, str) or (
                isinstance(inp, list) and inp and all(isinstance(p, str) for p in inp)
            )
            if not input_ok:
                print(
                    f"错误: 任务 #{i + 1} 的 'input' 必须是图片路径字符串或非空路径数组",
                    file=sys.stderr,
                )
                sys.exit(1)
            for field in ("prompt", "output"):
                if not isinstance(t[field], str) or not t[field].strip():
                    print(f"错误: 任务 #{i + 1} 的 '{field}' 必须是非空字符串", file=sys.stderr)
                    sys.exit(1)
            ar = t.get("aspect_ratio")
            if ar is not None and ar not in VALID_ASPECT_RATIOS:
                print(
                    f"错误: 任务 #{i + 1} 的 aspect_ratio 非法: {ar!r}，"
                    f"可选值: {', '.join(VALID_ASPECT_RATIOS)}",
                    file=sys.stderr,
                )
                sys.exit(1)

        results = edit_batch(
            tasks=tasks,
            api_key=api_key,
            base_url=base_url,
            model=model,
            workers=args.workers,
            max_retries=args.retry,
            output_format=args.output_format,
            size=args.size,
            quality=args.quality,
            complexity=args.complexity,
            frame_count=args.frame_count,
            frame_duration_ms=args.frame_duration_ms,
            retry_jitter=args.retry_jitter,
            batch_cooldown=args.batch_cooldown,
            batch_failure_threshold=args.batch_failure_threshold,
            max_rounds=args.max_rounds,
        )

        print("\n" + json.dumps(results, indent=2, ensure_ascii=False))

        if any(not r["success"] for r in results if r):
            sys.exit(1)
    else:
        edit(
            input_image=args.input,
            prompt=args.prompt,
            api_key=api_key,
            base_url=base_url,
            model=model,
            aspect_ratio=args.aspect_ratio,
            output_path=args.output,
            max_retries=args.retry,
            output_format=args.output_format,
            size=args.size,
            quality=args.quality,
            complexity=args.complexity,
            frame_count=args.frame_count,
            frame_duration_ms=args.frame_duration_ms,
            retry_jitter=args.retry_jitter,
        )


if __name__ == "__main__":
    main()
