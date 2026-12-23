"""GPT Image 模型能力表与尺寸规则（gen.py / edit.py 共用）。

能力与限制依据 OpenAI 官方文档（2026-11 核实）：
  - gpt-image-2.6-sunburst / gpt-image-2.6-flare：支持 GIF、complexity、自定义尺寸、
    五档 quality（low / medium / high / xhigh / max）。
  - gpt-image-2.5-*：支持自定义尺寸与五档 quality，不支持 GIF 与 complexity。
  - gpt-image-2：只支持三档 quality 与固定尺寸桶，不支持 GIF / complexity / 自定义尺寸。

未知模型名（各家中转的别名）不在这里拦，按“由服务端判定”处理；
只有本地必需的信息（GIF 拼图尺寸）按 2.6 的公开规则推导。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

DEFAULT_MODEL = "gpt-image-2.6-sunburst"
DEFAULT_OUTPUT_FORMAT = "png"
VALID_OUTPUT_FORMATS = ("png", "gif")
VALID_COMPLEXITIES = ("low", "medium", "high")

# 静态图自定义尺寸：宽高都是 16 的倍数，单边 ≤ 3840，长短边比 ≤ 3:1，
# 总像素 655,360 ~ 8,294,400（4K）。
MIN_STATIC_PIXELS = 655_360
MAX_IMAGE_PIXELS = 8_294_400
MAX_IMAGE_EDGE = 3840

# GIF 帧数的公开限制
MIN_GIF_FRAMES = 2
MAX_GIF_FRAMES = 16
DEFAULT_GIF_FRAMES = 9
MIN_GIF_FRAME_DURATION_MS = 20
MAX_GIF_FRAME_DURATION_MS = 2000
DEFAULT_GIF_FRAME_DURATION_MS = 200


@dataclass(frozen=True)
class ModelProfile:
    name: str
    supports_gif: bool
    supports_complexity: bool
    supports_custom_size: bool
    quality_levels: tuple[str, ...]


_ALL_QUALITY_LEVELS = ("low", "medium", "high", "xhigh", "max", "auto")
_LEGACY_QUALITY_LEVELS = ("low", "medium", "high", "auto")

_PROFILES: tuple[ModelProfile, ...] = (
    ModelProfile("gpt-image-2.6-sunburst", True, True, True, _ALL_QUALITY_LEVELS),
    ModelProfile("gpt-image-2.6-flare", True, True, True, _ALL_QUALITY_LEVELS),
    ModelProfile("gpt-image-2.5-sunburst", False, False, True, _ALL_QUALITY_LEVELS),
    ModelProfile("gpt-image-2.5-flare", False, False, True, _ALL_QUALITY_LEVELS),
    ModelProfile("gpt-image-2", False, False, False, _LEGACY_QUALITY_LEVELS),
)

# 帧拼图布局：官方把多帧排进一张 sheet，整张 sheet 受同样的边长 / 像素预算约束。
_GIF_GRID = {
    **{frames: (4, 2) for frames in range(2, 9)},
    9: (3, 3),
    **{frames: (4, 3) for frames in range(10, 13)},
    **{frames: (4, 4) for frames in range(13, 17)},
}


def profile_for(model: str) -> ModelProfile | None:
    """按模型名取能力表；快照名（带日期后缀）按前缀匹配。"""
    name = (model or "").strip().lower()
    if not name:
        return None
    for profile in _PROFILES:
        if name == profile.name or name.startswith(profile.name + "-"):
            return profile
    return None


def _round_down_16(value: float) -> int:
    return max(16, int(value) // 16 * 16)


def parse_size(size: str) -> tuple[int, int]:
    """解析 WIDTHxHEIGHT，只接受正整数。"""
    match = re.fullmatch(r"\s*(\d+)\s*[xX×]\s*(\d+)\s*", size or "")
    if not match:
        raise ValueError(f"尺寸格式无效: {size!r}，应为 宽x高（如 1536x1024）")
    width, height = int(match.group(1)), int(match.group(2))
    if width <= 0 or height <= 0:
        raise ValueError(f"尺寸必须为正整数: {size!r}")
    return width, height


def validate_static_size(size: str) -> tuple[int, int]:
    """校验静态图自定义尺寸，返回 (宽, 高)。"""
    width, height = parse_size(size)
    if width % 16 or height % 16:
        raise ValueError(f"尺寸宽高必须是 16 的倍数: {size}")
    if width > MAX_IMAGE_EDGE or height > MAX_IMAGE_EDGE:
        raise ValueError(f"尺寸单边不能超过 {MAX_IMAGE_EDGE} 像素: {size}")
    if max(width, height) > min(width, height) * 3:
        raise ValueError(f"尺寸长短边比不能超过 3:1: {size}")
    total = width * height
    if total < MIN_STATIC_PIXELS or total > MAX_IMAGE_PIXELS:
        raise ValueError(
            f"尺寸总像素须在 {MIN_STATIC_PIXELS:,} ~ {MAX_IMAGE_PIXELS:,} 之间: {size}"
        )
    return width, height


def _gif_sheet_fits(width: int, height: int, frame_count: int) -> bool:
    cols, rows = _GIF_GRID[frame_count]
    # 官方可能行列互换让 sheet 更接近正方形，两种排法有一种放得下即可。
    for sheet_cols, sheet_rows in ((cols, rows), (rows, cols)):
        sheet_width = sheet_cols * width
        sheet_height = sheet_rows * height
        if max(sheet_width, sheet_height) > MAX_IMAGE_EDGE:
            continue
        if sheet_width * sheet_height > MAX_IMAGE_PIXELS:
            continue
        if max(sheet_width, sheet_height) > min(sheet_width, sheet_height) * 3:
            continue
        return True
    return False


def validate_gif_frame_size(size: str, frame_count: int) -> tuple[int, int]:
    """校验 GIF 单帧尺寸在整张 sheet 的预算内，返回 (宽, 高)。"""
    if frame_count not in _GIF_GRID:
        raise ValueError(
            f"frame_count 必须是 {MIN_GIF_FRAMES}～{MAX_GIF_FRAMES} 的整数，收到: {frame_count}"
        )
    width, height = parse_size(size)
    if width % 16 or height % 16:
        raise ValueError(f"GIF 帧尺寸宽高必须是 16 的倍数: {size}")
    if width > MAX_IMAGE_EDGE or height > MAX_IMAGE_EDGE:
        raise ValueError(f"GIF 帧尺寸单边不能超过 {MAX_IMAGE_EDGE} 像素: {size}")
    if not _gif_sheet_fits(width, height, frame_count):
        raise ValueError(
            f"GIF 帧尺寸 {size} 放不进 {frame_count} 帧的拼图预算"
            f"（整张 sheet 单边 ≤ {MAX_IMAGE_EDGE}、总像素 ≤ {MAX_IMAGE_PIXELS:,}）。"
            "官方建议 512x512 可容纳 2～16 帧，768x768 最多 12 帧；"
            "1024x1024 连 2 帧都放不下。"
        )
    return width, height


def derive_gif_frame_size(aspect_ratio: str, frame_count: int) -> str:
    """按宽高比推导能容纳指定帧数的 GIF 单帧尺寸。

    以短边 512 起步，逐步缩到整张 sheet 的预算内，结果始终是 16 的倍数。
    """
    try:
        ratio_width, ratio_height = (int(part) for part in aspect_ratio.split(":"))
    except (ValueError, AttributeError):
        ratio_width, ratio_height = 1, 1
    if ratio_width <= 0 or ratio_height <= 0:
        ratio_width, ratio_height = 1, 1

    landscape = ratio_width >= ratio_height
    ratio = max(ratio_width, ratio_height) / min(ratio_width, ratio_height)
    short_edge = 512

    while short_edge >= 16:
        long_edge = _round_down_16(short_edge * ratio)
        width, height = (long_edge, short_edge) if landscape else (short_edge, long_edge)
        if _gif_sheet_fits(width, height, frame_count):
            return f"{width}x{height}"
        short_edge -= 16

    # 兜底：16x16 的帧对任何布局都远低于预算。
    return "16x16"


def validate_gif_options(frame_count: int | None, frame_duration_ms: int | None) -> tuple[int, int]:
    """校验并补全 GIF 帧数与每帧时长。"""
    frames = DEFAULT_GIF_FRAMES if frame_count is None else frame_count
    duration = DEFAULT_GIF_FRAME_DURATION_MS if frame_duration_ms is None else frame_duration_ms
    if isinstance(frames, bool) or not isinstance(frames, int):
        raise ValueError("frame_count 必须是整数")
    if not MIN_GIF_FRAMES <= frames <= MAX_GIF_FRAMES:
        raise ValueError(
            f"frame_count 必须是 {MIN_GIF_FRAMES}～{MAX_GIF_FRAMES} 的整数，收到: {frames}"
        )
    if isinstance(duration, bool) or not isinstance(duration, int):
        raise ValueError("frame_duration_ms 必须是整数")
    if not MIN_GIF_FRAME_DURATION_MS <= duration <= MAX_GIF_FRAME_DURATION_MS:
        raise ValueError(
            f"frame_duration_ms 必须是 {MIN_GIF_FRAME_DURATION_MS}～"
            f"{MAX_GIF_FRAME_DURATION_MS} 的整数，收到: {duration}"
        )
    return frames, duration


def resolve_request_options(
    *,
    model: str,
    aspect_ratio: str,
    size_map: dict[str, str],
    output_format: str = DEFAULT_OUTPUT_FORMAT,
    size: str | None = None,
    quality: str | None = None,
    complexity: str | None = None,
    frame_count: int | None = None,
    frame_duration_ms: int | None = None,
) -> dict:
    """校验模型能力并结算最终请求字段。

    已知模型按能力表拦截不支持的组合；未知模型名（中转别名）放行，交给服务端判定。
    参数不合法时抛 ValueError，消息可直接展示给用户。
    """
    if not isinstance(model, str) or not model.strip():
        raise ValueError("model 必须是非空字符串")
    if not isinstance(aspect_ratio, str) or (size_map and aspect_ratio not in size_map):
        raise ValueError(f"aspect_ratio 非法: {aspect_ratio!r}")
    if size is not None and (not isinstance(size, str) or not size.strip()):
        raise ValueError("size 必须是宽x高的字符串")
    if quality is not None and quality not in _ALL_QUALITY_LEVELS:
        raise ValueError(f"quality 非法: {quality!r}")
    if complexity is not None and complexity not in VALID_COMPLEXITIES:
        raise ValueError(f"complexity 非法: {complexity!r}")
    if not isinstance(output_format, str):
        raise ValueError("output_format 必须是字符串")
    output_format = output_format.strip().lower()
    if output_format not in VALID_OUTPUT_FORMATS:
        raise ValueError(
            f"不支持的输出格式: {output_format!r}，可选: {', '.join(VALID_OUTPUT_FORMATS)}"
        )

    profile = profile_for(model)
    if profile is not None and output_format == "gif" and not profile.supports_gif:
        raise ValueError(
            f"模型 {model} 不支持 GIF 输出，请换 gpt-image-2.6-sunburst 或 "
            "gpt-image-2.6-flare；静态图仍可用。"
        )
    if profile is not None and quality and quality not in profile.quality_levels:
        raise ValueError(
            f"模型 {model} 不支持 quality={quality!r}，可选: "
            f"{', '.join(profile.quality_levels)}"
        )
    if complexity and profile is not None and not profile.supports_complexity:
        raise ValueError(f"模型 {model} 不支持 complexity 参数，请去掉或换 gpt-image-2.6 系列。")
    if size and profile is not None and not profile.supports_custom_size:
        raise ValueError(f"模型 {model} 不支持自定义尺寸，请去掉 --size 或用比例桶。")

    options = {
        "output_format": output_format,
        "quality": quality,
        "complexity": complexity,
        "frame_count": None,
        "frame_duration_ms": None,
        "size": None,
    }

    if output_format == "gif":
        frames, duration = validate_gif_options(frame_count, frame_duration_ms)
        options["frame_count"] = frames
        options["frame_duration_ms"] = duration
        if size:
            validate_gif_frame_size(size, frames)
            options["size"] = size
        else:
            options["size"] = derive_gif_frame_size(aspect_ratio, frames)
    else:
        if frame_count is not None or frame_duration_ms is not None:
            raise ValueError("frame_count / frame_duration_ms 只能配合 --output-format gif 使用。")
        if size:
            validate_static_size(size)
            options["size"] = size
        else:
            options["size"] = size_map.get(aspect_ratio, "1024x1024")

    return options


def gif_error_hint(message: str) -> str:
    """给服务端 GIF 尺寸错误补一条可操作的提示。"""
    lowered = (message or "").lower()
    if "sheet" in lowered or "像素预算" in lowered or "pixel budget" in lowered:
        return (
            "\n  GIF 的每帧会拼进一张 sheet：512x512 支持 2～16 帧，"
            "768x768 最多 12 帧，1024x1024 连 2 帧都放不下。"
            "调小 --frame-count 或 --size 再试。"
        )
    return ""
