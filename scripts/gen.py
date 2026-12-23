#!/usr/bin/env python3
"""heige-image 生图脚本 - 走任意 OpenAI 兼容图像生成 API。

heige-image 的设计脑三步走完、规格文件 prompts/NN-主题.md 落好之后，由这个脚本出图。
它是 MVP 主干（插画 / 照片 / 概念图走 API），版式图走 HTML 截图（render.py）不归这里管。

API 通用化设计：
  - 对接任意 OpenAI 兼容的图像生成接口（官方 https://api.openai.com/v1 或任意中转）
  - base_url / api_key / model 三项可配，优先级都是 CLI > 环境变量 > 配置文件 > 默认值
  - 配置文件在 ~/.heige-image/config.json，存 base_url + api_key + model
  - 国内想直接生成可以用 gptx.cc 这个渠道（OpenAI 兼容，base_url 填 https://api.gptx.cc/v1）

脚本特性：
  - 默认三尺寸映射（方 / 横 / 竖）；gpt-image-2.5 / 2.6 可用 --size 指定精确像素
  - gpt-image-2.6 支持动态 GIF：--output-format gif + --frame-count + --frame-duration-ms
  - 下载使用有界流式读取并跟随重定向，避免 301 掉图和超大响应耗尽内存
  - --spec：从规格文件 prompts/NN-主题.md 提取「最终 Prompt」直接出图，规格即真相
  - --prompt：临时直接给提示词，不落规格（不推荐常用，规格机制才防漂移）
  - --batch：并发批量，JSON 任务格式
  - 成本护栏：--max-n 单次张数上限 + 单图回炉最多 1 轮的口径在 SKILL 里约束

配置 API（任选一种）：
    # 1. 配置文件 ~/.heige-image/config.json
    {"base_url": "https://api.openai.com/v1", "api_key": "sk-xxx", "model": "gpt-image-2.6-sunburst"}

    # 2. 环境变量
    export HEIGE_IMAGE_BASE_URL=https://api.openai.com/v1
    export HEIGE_IMAGE_API_KEY=sk-xxx
    export HEIGE_IMAGE_MODEL=gpt-image-2.6-sunburst

    # 3. 命令行参数（优先级最高）
    python gen.py --base-url https://api.openai.com/v1 --api-key sk-xxx --model gpt-image-2.6-sunburst ...

用法:
    # 规格文件出图（主推：先落 prompts/NN.md 规格，再出图）
    python gen.py --spec prompts/03-主题.md [-ar 16:9] [-o ./outimage/03.png]

    # 临时直给提示词
    python gen.py --prompt "描述" [-ar 16:9] [-o ./outimage/x.png] [--retry 3]

    # 动态 GIF（仅 gpt-image-2.6 系列；帧数 2～16，每帧时长 20～2000ms）
    python gen.py --prompt "a fox waving, seamless loop" --output-format gif \
        [-ar 16:9] [--frame-count 9] [--frame-duration-ms 200] -o ./outimage/fox.gif

    # 并发批量
    python gen.py --batch tasks.json [--workers 2] [--max-n 6] [--retry 3]
        [--retry-jitter 0.5] [--batch-cooldown 60] [--batch-failure-threshold 0.5] [--max-rounds 2]
"""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import os
import random
import re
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
# 渠道配置（通用：对接任意 OpenAI 兼容图像生成 API）
# ---------------------------------------------------------------------------

# 默认 base_url 给 OpenAI 官方，用户可换成任意兼容中转（如 gptx.cc）
DEFAULT_BASE_URL = "https://api.openai.com/v1"
# heige-image 自己的配置文件，存 base_url + api_key + model
CONFIG_DIR = Path.home() / ".heige-image"
CONFIG_FILE = CONFIG_DIR / "config.json"
# 默认输出目录锚到脚本所在工程的 outimage/，不受调用时 cwd 影响（skill 被调起时 cwd 不固定）
OUTPUT_DIR = Path(__file__).resolve().parent.parent / "outimage"

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

VALID_ASPECT_RATIOS = [
    "1:1", "16:9", "9:16", "4:3", "3:4",
    "3:2", "2:3", "21:9", "5:4", "4:5",
]

# aspect_ratio -> size（默认三桶；gpt-image-2.5 / 2.6 可用 --size 覆盖为精确像素）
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

TIMEOUT_SECONDS = 600

# 单任务指数退避的封顶秒数；重试抖动最多在此基础上再加 50%，总等待仍不超过这个值
RETRY_MAX_DELAY_SECONDS = 60
# 单任务重试抖动比例：在指数退避上叠加 0～该比例的随机等待，打散多线程同时重试的尖峰
DEFAULT_RETRY_JITTER = 0.5
# 批级重跑：可重试失败比例超过阈值才开下一轮，轮与轮之间先冷却，轮数到顶就停
DEFAULT_BATCH_COOLDOWN_SECONDS = 60
DEFAULT_BATCH_FAILURE_THRESHOLD = 0.5
DEFAULT_BATCH_MAX_ROUNDS = 2

# 成本护栏：单次最多出几张，超了直接拦。默认 6 张，够一组配图又不至于失控
DEFAULT_MAX_N = 6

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
        "{\"base_url\": \"https://api.openai.com/v1\", \"api_key\": \"sk-xxx\", \"model\": \"gpt-image-2.6-sunburst\"}\n"
        "  2. 设置环境变量 HEIGE_IMAGE_API_KEY=sk-xxx\n"
        "  3. 使用 --api-key sk-xxx 命令行参数\n"
        "  （国内想直接生成可以用 gptx.cc 渠道，base_url 填 https://api.gptx.cc/v1）",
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
    # 去掉末尾斜杠，拼接时统一加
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
# 规格文件解析（heige-image 核心：规格即真相）
# ---------------------------------------------------------------------------

# 匹配「最终 Prompt」「最终prompt」「最终 提示词」等小标题，兼容全/半角空格和大小写
_FINAL_PROMPT_HEADING = re.compile(
    r"^\s*#{1,6}\s*最终[\s　]*(?:prompt|提示词)\b.*$",
    re.IGNORECASE | re.MULTILINE,
)

# 匹配紧跟在小标题后的围栏代码块内容
_FENCED_BLOCK = re.compile(r"```[a-zA-Z0-9_-]*\n(.*?)```", re.DOTALL)


def _extract_aspect_from_spec(text: str) -> str | None:
    """从规格里捞宽高比，让规格文件自描述（写法如『比例: 16:9』或『aspect_ratio: 16:9』）。"""
    m = re.search(
        r"(?:比例|宽高比|aspect[\s_-]*ratio)\s*[:：]\s*([0-9]+\s*[:：]\s*[0-9]+)",
        text,
        re.IGNORECASE,
    )
    if not m:
        return None
    # 规整成 W:H，去空格、全角冒号换半角
    ratio = re.sub(r"\s+", "", m.group(1)).replace("：", ":")
    return ratio if ratio in VALID_ASPECT_RATIOS else None


def parse_spec(spec_path: str) -> dict:
    """从 prompts/NN-主题.md 提取最终 prompt 和可选的宽高比。

    约定：规格文件里有一个小标题写「最终 Prompt」（或「最终提示词」），
    其下紧跟一个围栏代码块（```），块里就是要送进 API 的那段完整提示词。
    这样改图时只改这一块、其余 invariant 逐条复述，提示词不漂移。

    返回: {"prompt": str, "aspect_ratio": str | None}
    """
    path = Path(spec_path)
    if not path.exists():
        print(f"错误: 规格文件不存在: {path}", file=sys.stderr)
        sys.exit(1)

    text = path.read_text(encoding="utf-8")

    heading = _FINAL_PROMPT_HEADING.search(text)
    if not heading:
        print(
            f"错误: 规格文件 {path} 里没找到「最终 Prompt」小标题。\n"
            "  请在规格里写一个『## 最终 Prompt』小标题，其下放一个 ``` 代码块装最终提示词。",
            file=sys.stderr,
        )
        sys.exit(1)

    # 从小标题之后开始找第一个围栏代码块
    after = text[heading.end():]
    block = _FENCED_BLOCK.search(after)
    if not block:
        print(
            f"错误: 规格文件 {path} 的「最终 Prompt」小标题下没找到 ``` 围栏代码块。",
            file=sys.stderr,
        )
        sys.exit(1)

    prompt = block.group(1).strip()
    if not prompt:
        print(f"错误: 规格文件 {path} 的最终 Prompt 代码块是空的。", file=sys.stderr)
        sys.exit(1)

    return {"prompt": prompt, "aspect_ratio": _extract_aspect_from_spec(text)}


def _spec_default_output(spec_path: str, output_format: str = "png") -> str:
    """规格没指定 -o 时，默认把图落到 outimage/同名.<格式>。"""
    stem = Path(spec_path).stem
    return str(OUTPUT_DIR / f"{stem}.{output_format}")


# ---------------------------------------------------------------------------
# 请求
# ---------------------------------------------------------------------------

def _request_once(payload: dict, timeout: int, api_key: str, base_url: str) -> httpx.Response:
    url = f"{base_url}/images/generations"
    with httpx.Client(timeout=timeout) as client:
        return client.post(
            url,
            json=payload,
            headers={
                "Authorization": f"Bearer {api_key}",
                "Content-Type": "application/json",
            },
        )


# ---------------------------------------------------------------------------
# 核心生成逻辑
# ---------------------------------------------------------------------------

def _generate_core(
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
    tag = f"[heige-image{' ' + task_label if task_label else ''}]"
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
    resolved_size = options["size"]

    payload = {
        "model": model,
        "prompt": prompt,
        "size": resolved_size,
        "n": 1,
    }
    if output_format != "png":
        payload["output_format"] = output_format
    if options["quality"]:
        payload["quality"] = options["quality"]
    if options["complexity"]:
        payload["complexity"] = options["complexity"]
    if output_format == "gif":
        payload["frame_count"] = options["frame_count"]
        payload["frame_duration_ms"] = options["frame_duration_ms"]

    _safe_print(f"{tag} 正在生成图片...")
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
            resp = _request_once(payload, TIMEOUT_SECONDS, api_key, base_url)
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
            image_bytes = retry_output_io(download_image_bytes, image_url, timeout=90, **validate_kwargs)
        except (httpx.HTTPError, OSError, ImageResponseError) as e:
            return output_failure(resp, f"图片下载校验失败: {e}")
    else:
        _safe_print(f"{tag} 解码 base64 图片...")
        try:
            image_bytes = decode_base64_image(b64_data, **validate_kwargs)
        except (binascii.Error, ValueError, ImageResponseError) as e:
            return output_failure(resp, f"base64 图片校验失败: {e}")

    try:
        out = retry_output_io(atomic_write_image, output_path, image_bytes, **validate_kwargs)
    except (OSError, OutputPathError, ImageResponseError) as e:
        return output_failure(resp, f"图片写入失败: {e}")

    size_kb = len(image_bytes) / 1024
    _safe_print(f"{tag} 生成完成，大小 {size_kb:.0f}KB -> {out}")

    return {
        "success": True,
        "path": str(out),
        "format": output_format,
        "size": resolved_size,
        "frames": options["frame_count"] if output_format == "gif" else 1,
        "size_kb": round(size_kb, 1),
        "elapsed": round(elapsed, 1),
    }


def generate(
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
    result = _generate_core(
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

def generate_batch(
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
        except (OSError, ValueError) as exc:
            return [{"success": False, "index": i, "error": f"任务 #{index} 参数校验失败: {exc}"}
                    for i in range(len(tasks))]
    num_tasks = len(tasks)

    if workers <= 0:
        workers = min(num_tasks, 2)
    workers = max(1, min(workers, num_tasks))
    max_rounds = max(1, max_rounds)

    print(
        f"[heige-image 批量] 共 {num_tasks} 个任务，并发数: {workers}，"
        f"最多 {max_rounds} 轮（可重试失败比例 > {batch_failure_threshold:.0%} 才开下一轮，"
        f"冷却 {batch_cooldown}s）"
    )

    t_start = time.time()
    results = [None] * num_tasks

    def _run_task(index: int, task: dict) -> tuple:
        result = _generate_core(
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
                f"[heige-image 批量] 第 {round_index}/{max_rounds} 轮："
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
                _safe_print(f"[heige-image 批量] 任务 #{idx + 1} {status}")

        # 只重发明确标记的请求失败。响应校验、下载、写盘及未知异常均不可重发。
        failed = [i for i in pending if not results[i]["success"] and results[i].get("batch_retryable")]
        if not failed:
            break

        # 可重试失败比例按整批算：少量任务偶发失败交给单任务重试兜底，不再整批回头砸上游。
        failed_ratio = len(failed) / num_tasks
        _safe_print(
            f"[heige-image 批量] 第 {round_index}/{max_rounds} 轮可重试失败 "
            f"{len(failed)}/{num_tasks}（{failed_ratio:.0%}）"
        )
        if failed_ratio <= batch_failure_threshold:
            break
        if round_index >= max_rounds:
            _safe_print(
                f"[heige-image 批量] 已达批级重跑上限 {max_rounds} 轮，停止重跑；"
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
        f"\n[heige-image 批量] 全部完成: {ok}/{num_tasks} 成功，"
        f"共 {rounds_used} 轮，总耗时 {t_total:.1f}s"
    )

    return results


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(
        description="heige-image - 走任意 OpenAI 兼容图像 API 的生图脚本（规格驱动）",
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

    # 三选一输入：规格文件 / 临时提示词 / 批量
    parser.add_argument(
        "--spec", default=None, metavar="MD_FILE",
        help="规格文件路径 prompts/NN-主题.md，从中提取「最终 Prompt」出图（主推）",
    )
    parser.add_argument(
        "--prompt", "-p", default=None,
        help="临时直接给提示词出图（不落规格，不推荐常用）",
    )
    parser.add_argument(
        "--batch", "-b", default=None, metavar="JSON_FILE",
        help="批量任务 JSON 文件路径（与 --spec / --prompt 互斥）",
    )

    parser.add_argument(
        "--aspect-ratio", "-ar", default=None,
        choices=VALID_ASPECT_RATIOS,
        help="宽高比（默认 1:1；--spec 模式下若规格里写了比例则以命令行为优先覆盖）",
    )
    parser.add_argument(
        "--output", "-o", default=None,
        help="输出文件路径（--spec 模式默认 outimage/同名.png，--prompt 模式默认 outimage/output.png）",
    )

    parser.add_argument(
        "--workers", "-w", type=int, default=0,
        help="批量并发 worker 数（默认: 自动）",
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

    parser.add_argument(
        "--max-n", type=int, default=DEFAULT_MAX_N, metavar="N",
        help=f"成本护栏：单次最多出几张，超了直接拦（默认: {DEFAULT_MAX_N}）",
    )

    args = parser.parse_args()

    # 输入模式三选一校验
    modes = [bool(args.spec), bool(args.prompt), bool(args.batch)]
    if sum(modes) > 1:
        parser.error("--spec / --prompt / --batch 三者只能选一个")
    if sum(modes) == 0:
        parser.error("必须指定 --spec（规格文件）、--prompt（临时提示词）或 --batch（批量）之一")

    if args.max_n <= 0:
        parser.error("--max-n 必须是正整数")
    if not 0 <= args.retry_jitter <= 0.5:
        parser.error("--retry-jitter 必须在 0 到 0.5 之间")
    if args.batch_cooldown < 0:
        parser.error("--batch-cooldown 不能为负数")
    if not 0 <= args.batch_failure_threshold <= 1:
        parser.error("--batch-failure-threshold 必须在 0 到 1 之间")
    if args.max_rounds < 1:
        parser.error("--max-rounds 必须不小于 1")

    # 配置文件读一次复用，省得三个 resolver 各读一遍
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

    # ---- 批量模式 ----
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

        # 成本护栏：批量张数不能超 --max-n
        if len(tasks) > args.max_n:
            print(
                f"错误: 批量任务 {len(tasks)} 张超过成本护栏上限 --max-n={args.max_n}。\n"
                "  要么拆批，要么显式调高 --max-n（明确知道在烧多少钱再调）。",
                file=sys.stderr,
            )
            sys.exit(1)

        for i, t in enumerate(tasks):
            if not isinstance(t, dict):
                print(f"错误: 任务 #{i + 1} 必须是 JSON 对象", file=sys.stderr)
                sys.exit(1)
            if "prompt" not in t or "output" not in t:
                print(f"错误: 任务 #{i + 1} 缺少必填字段 prompt 或 output", file=sys.stderr)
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

        results = generate_batch(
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
        return

    # ---- 单图：规格文件模式 ----
    if args.spec:
        spec = parse_spec(args.spec)
        prompt = spec["prompt"]
        # 宽高比优先级：命令行 > 规格自描述 > 默认 1:1
        aspect_ratio = args.aspect_ratio or spec["aspect_ratio"] or "1:1"
        output_path = args.output or _spec_default_output(args.spec, args.output_format)
        print(
            f"[heige-image] 规格驱动: {args.spec} | 格式 {args.output_format} | "
            f"宽高比 {aspect_ratio} | 输出 {output_path}"
        )
    # ---- 单图：临时提示词模式 ----
    else:
        prompt = args.prompt
        aspect_ratio = args.aspect_ratio or "1:1"
        output_path = args.output or str(OUTPUT_DIR / f"output.{args.output_format}")

    generate(
        prompt=prompt,
        api_key=api_key,
        base_url=base_url,
        model=model,
        aspect_ratio=aspect_ratio,
        output_path=output_path,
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
