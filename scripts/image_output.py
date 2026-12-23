"""Validation and atomic persistence for generated image bytes."""

from __future__ import annotations

import base64
import binascii
import ipaddress
import io
import os
import struct
import tempfile
import unicodedata
import zlib
from pathlib import Path
from urllib.parse import urljoin, urlsplit


MAX_IMAGE_BYTES = 20 * 1024 * 1024
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_GIF_MAGIC = (b"GIF87a", b"GIF89a")
_ALLOWED_CONTENT_TYPES = {
    "png": {"image/png"},
    "gif": {"image/gif"},
}
_OUTPUT_SUFFIXES = {"png": ".png", "gif": ".gif"}
_MAX_GIF_FRAMES = 256
_PNG_CHANNELS = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}
_PNG_BIT_DEPTHS = {
    0: {1, 2, 4, 8, 16},
    2: {8, 16},
    3: {1, 2, 4, 8},
    4: {8, 16},
    6: {8, 16},
}
_MAX_PIXELS = 32_000_000
_MAX_DECOMPRESSED_BYTES = 128 * 1024 * 1024


class ImageResponseError(ValueError):
    """The remote response is not a supported, bounded image."""


class OutputPathError(ValueError):
    """The requested output path is unsafe."""


def normalize_format(image_format: str) -> str:
    """Normalize a requested image format and reject unsupported ones."""
    normalized = (image_format or "png").strip().lower()
    if normalized not in _OUTPUT_SUFFIXES:
        raise ImageResponseError(
            f"不支持的输出格式: {image_format!r}，可选: {', '.join(sorted(_OUTPUT_SUFFIXES))}"
        )
    return normalized


def extract_image_result(
    response,
    *,
    image_format: str | None = None,
) -> tuple[str | None, str | None]:
    """Read the image URL or base64 data from a successful API response.

    When ``image_format`` is given and the response declares ``output_format``,
    the two must agree; older relays that omit the field are accepted.
    """
    try:
        payload = response.json()
    except ValueError as exc:
        raise ImageResponseError("API 响应体不是有效 JSON") from exc

    if image_format is not None:
        declared = payload.get("output_format") if isinstance(payload, dict) else None
        if isinstance(declared, str) and declared.strip().lower() != image_format:
            raise ImageResponseError(
                f"API 返回格式 {declared!r} 与请求的 {image_format!r} 不一致"
            )

    items = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(items, list) or not items or not isinstance(items[0], dict):
        raise ImageResponseError("API 响应缺少有效的 data 列表")

    image_url = items[0].get("url")
    b64_data = items[0].get("b64_json")
    if image_url is not None and not isinstance(image_url, str):
        raise ImageResponseError("API 响应的 url 必须是字符串")
    if b64_data is not None and not isinstance(b64_data, str):
        raise ImageResponseError("API 响应的 b64_json 必须是字符串")

    image_url = image_url.strip() if image_url is not None else ""
    b64_data = b64_data.strip() if b64_data is not None else ""
    if not image_url and not b64_data:
        raise ImageResponseError("API 响应中未找到图片数据")
    return image_url or None, b64_data or None


def _validate_png(data: bytes) -> None:
    if not data.startswith(_PNG_MAGIC):
        raise ImageResponseError("响应内容不是有效的 PNG 图片")

    offset = len(_PNG_MAGIC)
    first = True
    width = height = bit_depth = color_type = None
    idat_parts = []
    saw_iend = False
    saw_palette = False
    idat_ended = False
    while offset < len(data):
        if offset + 12 > len(data):
            raise ImageResponseError("PNG chunk 被截断")
        length = struct.unpack(">I", data[offset:offset + 4])[0]
        kind = data[offset + 4:offset + 8]
        end = offset + 12 + length
        if end > len(data):
            raise ImageResponseError("PNG chunk 数据被截断")
        payload = data[offset + 8:offset + 8 + length]
        expected_crc = struct.unpack(">I", data[offset + 8 + length:end])[0]
        if zlib.crc32(kind + payload) != expected_crc:
            raise ImageResponseError("PNG chunk CRC 校验失败")
        if first and kind != b"IHDR":
            raise ImageResponseError("PNG 第一个 chunk 必须是 IHDR")
        first = False

        if kind == b"IHDR":
            if length != 13 or width is not None:
                raise ImageResponseError("PNG IHDR 无效")
            width, height, bit_depth, color_type, compression, filtering, interlace = struct.unpack(
                ">IIBBBBB", payload
            )
            if not width or not height or width * height > _MAX_PIXELS:
                raise ImageResponseError("PNG 尺寸无效或过大")
            if color_type not in _PNG_BIT_DEPTHS or bit_depth not in _PNG_BIT_DEPTHS[color_type]:
                raise ImageResponseError("PNG 颜色类型或位深无效")
            if compression != 0 or filtering != 0 or interlace != 0:
                raise ImageResponseError("PNG 仅支持标准非隔行编码")
        elif kind == b"PLTE":
            if saw_palette or idat_parts or color_type in {0, 4}:
                raise ImageResponseError("PNG PLTE 顺序或颜色类型无效")
            if not length or length % 3 or length > 768:
                raise ImageResponseError("PNG PLTE 长度无效")
            if color_type == 3 and length // 3 > 2 ** bit_depth:
                raise ImageResponseError("PNG 调色板超出位深范围")
            saw_palette = True
        elif kind == b"acTL":
            raise ImageResponseError("PNG 输出不支持动画")
        elif kind == b"IDAT":
            if idat_ended or (color_type == 3 and not saw_palette):
                raise ImageResponseError("PNG IDAT 不连续或缺少调色板")
            if width is None:
                raise ImageResponseError("PNG IDAT 位于 IHDR 之前")
            idat_parts.append(payload)
        elif kind == b"IEND":
            if length != 0 or not idat_parts:
                raise ImageResponseError("PNG IEND 无效或缺少 IDAT")
            if end != len(data):
                raise ImageResponseError("PNG IEND 后存在多余数据")
            saw_iend = True
            break
        elif kind[:1].isupper() and kind not in {b"PLTE"}:
            raise ImageResponseError(f"PNG 包含未知关键 chunk: {kind!r}")
        if idat_parts and kind != b"IDAT":
            idat_ended = True
        offset = end

    if not saw_iend:
        raise ImageResponseError("PNG 缺少 IEND")

    expected_size = ((width * _PNG_CHANNELS[color_type] * bit_depth + 7) // 8 + 1) * height
    if expected_size > _MAX_DECOMPRESSED_BYTES:
        raise ImageResponseError("PNG 解压后数据过大")
    decoder = zlib.decompressobj()
    try:
        decoded = decoder.decompress(b"".join(idat_parts), expected_size + 1)
    except zlib.error as exc:
        raise ImageResponseError(f"PNG IDAT 压缩流无效: {exc}") from exc
    if not decoder.eof or decoder.unused_data or decoder.unconsumed_tail:
        raise ImageResponseError("PNG IDAT 压缩流被截断或包含多余数据")
    if len(decoded) != expected_size:
        raise ImageResponseError("PNG 像素数据长度与 IHDR 不一致")
    row_size = expected_size // height
    if any(decoded[offset] > 4 for offset in range(0, expected_size, row_size)):
        raise ImageResponseError("PNG 扫描行过滤器无效")


def _image_decoder():
    # Lazy import keeps a missing dependency a useful preflight error. Never
    # toggle Pillow's process-wide settings: batches may decode concurrently.
    try:
        from PIL import Image, ImageFile
    except ImportError as exc:
        raise ImageResponseError("需要 Pillow 图片解码器，请执行: python -m pip install -r requirements.txt") from exc
    if ImageFile.LOAD_TRUNCATED_IMAGES:
        raise ImageResponseError("图片解码器必须关闭 LOAD_TRUNCATED_IMAGES")
    return Image


def _decode_png(data: bytes) -> None:
    Image = _image_decoder()
    try:
        with Image.open(io.BytesIO(data), formats=["PNG"]) as decoded:
            # Structural, dimension and decompressed-byte limits were checked
            # before allocation. load(), unlike verify(), decodes every pixel.
            decoded.load()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ImageResponseError("PNG 像素数据无法完整解码") from exc


def _skip_gif_sub_blocks(data: bytes, offset: int) -> int:
    while True:
        if offset >= len(data):
            raise ImageResponseError("GIF 子块被截断")
        size = data[offset]
        offset += 1
        if size == 0:
            return offset
        if offset + size > len(data):
            raise ImageResponseError("GIF 子块数据被截断")
        offset += size


def _validate_gif(
    data: bytes,
    *,
    expected_frames: int | None = None,
    expected_size: tuple[int, int] | None = None,
    expected_delay_ms: int | None = None,
) -> None:
    """Walk the complete GIF container and verify the animation contract."""
    if data[:6] not in _GIF_MAGIC:
        raise ImageResponseError("响应内容不是有效的 GIF 图片")
    if len(data) < 13:
        raise ImageResponseError("GIF 文件头被截断")

    screen_width, screen_height, packed = struct.unpack("<HHB", data[6:11])
    if not screen_width or not screen_height or screen_width * screen_height > _MAX_PIXELS:
        raise ImageResponseError("GIF 逻辑屏幕尺寸无效或过大")
    if expected_size is not None and (screen_width, screen_height) != expected_size:
        raise ImageResponseError(
            f"GIF 画布 {screen_width}x{screen_height} 与请求的 "
            f"{expected_size[0]}x{expected_size[1]} 不一致"
        )

    offset = 13
    if packed & 0x80:
        offset += 3 * (2 ** ((packed & 0x07) + 1))
        if offset > len(data):
            raise ImageResponseError("GIF 全局调色板被截断")

    frames = 0
    delays: list[int | None] = []
    pending_delay: int | None = None
    saw_trailer = False

    while offset < len(data):
        introducer = data[offset]
        offset += 1

        if introducer == 0x3B:  # trailer
            if offset != len(data):
                raise ImageResponseError("GIF trailer 后存在多余数据")
            saw_trailer = True
            break

        if introducer == 0x2C:  # image descriptor
            if offset + 9 > len(data):
                raise ImageResponseError("GIF 图像描述符被截断")
            left, top, width, height, image_packed = struct.unpack(
                "<HHHHB", data[offset:offset + 9]
            )
            offset += 9
            if not width or not height:
                raise ImageResponseError("GIF 帧尺寸无效")
            if left + width > screen_width or top + height > screen_height:
                raise ImageResponseError("GIF 帧超出逻辑屏幕范围")
            if image_packed & 0x80:
                offset += 3 * (2 ** ((image_packed & 0x07) + 1))
                if offset > len(data):
                    raise ImageResponseError("GIF 局部调色板被截断")
            if offset >= len(data):
                raise ImageResponseError("GIF 缺少 LZW 最小码长")
            min_code_size = data[offset]
            offset += 1
            if not 2 <= min_code_size <= 8:
                raise ImageResponseError("GIF LZW 最小码长无效")
            offset = _skip_gif_sub_blocks(data, offset)
            frames += 1
            delays.append(pending_delay)
            pending_delay = None
            if frames > _MAX_GIF_FRAMES:
                raise ImageResponseError("GIF 帧数超出上限")
            continue

        if introducer == 0x21:  # extension
            if offset >= len(data):
                raise ImageResponseError("GIF 扩展块被截断")
            label = data[offset]
            offset += 1
            if label == 0xF9:  # graphic control extension
                if offset >= len(data):
                    raise ImageResponseError("GIF 图形控制扩展被截断")
                block_size = data[offset]
                offset += 1
                if block_size != 4 or offset + 4 > len(data):
                    raise ImageResponseError("GIF 图形控制扩展长度无效")
                delay_centiseconds = struct.unpack("<H", data[offset + 1:offset + 3])[0]
                offset += 4
                if offset >= len(data) or data[offset] != 0:
                    raise ImageResponseError("GIF 图形控制扩展未正确结束")
                offset += 1
                pending_delay = delay_centiseconds * 10
            else:
                offset = _skip_gif_sub_blocks(data, offset)
            continue

        raise ImageResponseError(f"GIF 包含未知块类型: 0x{introducer:02x}")

    if not saw_trailer:
        raise ImageResponseError("GIF 缺少 trailer")
    if frames == 0:
        raise ImageResponseError("GIF 不含任何帧")
    if expected_frames is not None and frames != expected_frames:
        raise ImageResponseError(f"GIF 帧数 {frames} 与请求的 {expected_frames} 不一致")

    if expected_delay_ms is not None:
        expected_centiseconds = max(1, (expected_delay_ms + 5) // 10)
        for index, delay in enumerate(delays):
            # GIF89a 以 10ms 为单位存储帧时长；编码器把 0 当作“未指定”。
            if delay is not None and delay not in (0, expected_centiseconds * 10):
                raise ImageResponseError(
                    f"GIF 第 {index + 1} 帧时长 {delay}ms 与请求的 "
                    f"{expected_delay_ms}ms 不一致"
                )


def _decode_gif(data: bytes, *, expected_frames: int | None = None) -> None:
    Image = _image_decoder()
    try:
        with Image.open(io.BytesIO(data), formats=["GIF"]) as decoded:
            if not getattr(decoded, "is_animated", False):
                raise ImageResponseError("GIF 不是动图（只有一个静止帧）")
            if expected_frames is not None and decoded.n_frames != expected_frames:
                raise ImageResponseError(
                    f"GIF 帧数 {decoded.n_frames} 与请求的 {expected_frames} 不一致"
                )
            for index in range(decoded.n_frames):
                decoded.seek(index)
                decoded.load()
    except ImageResponseError:
        raise
    except (OSError, ValueError, SyntaxError, EOFError, Image.DecompressionBombError) as exc:
        raise ImageResponseError("GIF 像素数据无法完整解码") from exc


def validate_image_bytes(
    data: bytes,
    *,
    content_type: str | None = None,
    max_bytes: int = MAX_IMAGE_BYTES,
    image_format: str = "png",
    expected_frames: int | None = None,
    expected_size: tuple[int, int] | None = None,
    expected_delay_ms: int | None = None,
) -> bytes:
    """Return a complete, decodable PNG/GIF payload or raise a validation error."""
    image_format = normalize_format(image_format)
    if not data:
        raise ImageResponseError("图片响应为空")
    if len(data) > max_bytes:
        raise ImageResponseError(f"图片响应过大，最大允许 {max_bytes} 字节")

    if content_type is not None:
        normalized_type = content_type.split(";", 1)[0].strip().lower()
        if normalized_type not in _ALLOWED_CONTENT_TYPES[image_format]:
            raise ImageResponseError(f"不支持的图片 Content-Type: {content_type}")

    if image_format == "png":
        _validate_png(data)
        _decode_png(data)
    else:
        _validate_gif(
            data,
            expected_frames=expected_frames,
            expected_size=expected_size,
            expected_delay_ms=expected_delay_ms,
        )
        _decode_gif(data, expected_frames=expected_frames)
    return data


def redact_url(url: str) -> str:
    """Strip query and fragment so signed temporary URLs don't leak into logs."""
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}{parts.path}"


def validate_image_url(url: str) -> str:
    """Reject non-HTTPS and literal internal-IP download URLs before any request (SSRF guard).

    域名不在这里做 DNS 解析（避免额外延迟与解析失败面），只挡字面内网 IP 与本机名。
    """
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError as exc:
        raise ImageResponseError("图片下载 URL 格式无效") from exc
    if parts.scheme != "https":
        raise ImageResponseError(f"图片下载 URL 仅允许 https，已拒绝: {parts.scheme or '(无 scheme)'}")
    if not host or port == 0:
        raise ImageResponseError("图片下载 URL 缺少 host 或端口无效")
    if host.rstrip(".").lower() == "localhost":
        raise ImageResponseError("图片下载 URL 指向本机地址，已拒绝")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return url
    check_ip = getattr(ip, "ipv4_mapped", None) or ip
    if (
        check_ip.is_private or check_ip.is_loopback or check_ip.is_link_local
        or check_ip.is_reserved or check_ip.is_multicast or check_ip.is_unspecified
    ):
        raise ImageResponseError(f"图片下载 URL 指向内网地址，已拒绝: {host}")
    return url


def decode_base64_image(
    b64_data: str,
    *,
    max_bytes: int = MAX_IMAGE_BYTES,
    image_format: str = "png",
    expected_frames: int | None = None,
    expected_size: tuple[int, int] | None = None,
    expected_delay_ms: int | None = None,
) -> bytes:
    """Bound and validate a base64-encoded image before full allocation."""
    image_format = normalize_format(image_format)
    max_encoded_len = ((max_bytes + 2) // 3) * 4
    if len(b64_data) > max_encoded_len:
        raise ImageResponseError(f"图片响应过大，最大允许 {max_bytes} 字节")
    try:
        raw = base64.b64decode(b64_data, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ImageResponseError(f"base64 数据无效: {exc}") from exc
    return validate_image_bytes(
        raw,
        max_bytes=max_bytes,
        image_format=image_format,
        expected_frames=expected_frames,
        expected_size=expected_size,
        expected_delay_ms=expected_delay_ms,
    )


def download_image_bytes(
    url: str,
    *,
    timeout: float = 60,
    max_redirects: int = 5,
    max_bytes: int = MAX_IMAGE_BYTES,
    image_format: str = "png",
    expected_frames: int | None = None,
    expected_size: tuple[int, int] | None = None,
    expected_delay_ms: int | None = None,
    client_factory=None,
) -> bytes:
    """Download an image while validating every redirect hop against the SSRF guard."""
    image_format = normalize_format(image_format)
    if client_factory is None:
        import httpx

        def client_factory():
            return httpx.Client(timeout=timeout, follow_redirects=False)

    current_url = url
    with client_factory() as client:
        for _ in range(max_redirects + 1):
            validate_image_url(current_url)
            with client.stream("GET", current_url, follow_redirects=False) as img_resp:
                if img_resp.is_redirect:
                    location = img_resp.headers.get("Location")
                    if not location:
                        raise ImageResponseError("图片下载重定向缺少 Location")
                    current_url = urljoin(current_url, location.strip())
                    continue
                img_resp.raise_for_status()
                return validate_image_response(
                    img_resp,
                    max_bytes=max_bytes,
                    image_format=image_format,
                    expected_frames=expected_frames,
                    expected_size=expected_size,
                    expected_delay_ms=expected_delay_ms,
                )
    raise ImageResponseError(f"图片下载重定向超过上限 ({max_redirects})")


def validate_image_response(
    response,
    *,
    max_bytes: int = MAX_IMAGE_BYTES,
    image_format: str = "png",
    expected_frames: int | None = None,
    expected_size: tuple[int, int] | None = None,
    expected_delay_ms: int | None = None,
) -> bytes:
    """Read and validate a streamed HTTP image response with a hard byte limit."""
    image_format = normalize_format(image_format)
    content_type = response.headers.get("Content-Type")
    if not content_type:
        raise ImageResponseError("图片响应缺少 Content-Type")
    normalized_type = content_type.split(";", 1)[0].strip().lower()
    if normalized_type not in _ALLOWED_CONTENT_TYPES[image_format]:
        raise ImageResponseError(f"不支持的图片 Content-Type: {content_type}")
    content_length = response.headers.get("Content-Length")
    if content_length:
        try:
            parsed_length = int(content_length)
        except ValueError as exc:
            raise ImageResponseError("图片响应的 Content-Length 无效") from exc
        if parsed_length < 0:
            raise ImageResponseError("图片响应的 Content-Length 无效")
        if parsed_length > max_bytes:
            raise ImageResponseError(f"图片响应过大，最大允许 {max_bytes} 字节")
    payload = bytearray()
    for chunk in response.iter_bytes():
        if len(payload) + len(chunk) > max_bytes:
            raise ImageResponseError(f"图片响应过大，最大允许 {max_bytes} 字节")
        payload.extend(chunk)
    return validate_image_bytes(
        bytes(payload),
        content_type=content_type,
        max_bytes=max_bytes,
        image_format=image_format,
        expected_frames=expected_frames,
        expected_size=expected_size,
        expected_delay_ms=expected_delay_ms,
    )


def validate_output_path(output_path: str | Path, *, image_format: str = "png") -> Path:
    """Validate and prepare an output destination before any paid request."""
    image_format = normalize_format(image_format)
    try:
        _image_decoder()  # Fail before a provider request if decoding is unavailable.
    except ImageResponseError as exc:
        raise OutputPathError(str(exc)) from exc
    requested = Path(output_path).expanduser()
    expected_suffix = _OUTPUT_SUFFIXES[image_format]
    if requested.suffix.lower() != expected_suffix:
        raise OutputPathError(
            f"输出文件必须使用 {expected_suffix} 扩展名: {requested}"
        )
    if requested.is_symlink():
        raise OutputPathError(f"输出路径不能是符号链接: {requested}")

    # 父目录允许是符号链接（如 macOS 的 /tmp -> /private/tmp）：解析成真实路径后落盘即可，
    # 真正要拒的只有最终落点文件本身是 symlink（下方 output.is_symlink() 检查）。
    absolute_parent = Path(os.path.abspath(requested.parent))
    absolute_parent.mkdir(parents=True, exist_ok=True)
    real_parent = absolute_parent.resolve(strict=True)
    if not real_parent.is_dir():
        raise OutputPathError(f"输出父目录不是目录: {real_parent}")

    output = real_parent / requested.name
    if output.is_symlink():
        raise OutputPathError(f"输出路径不能是符号链接: {output}")
    if output.exists() and not output.is_file():
        raise OutputPathError(f"输出路径不是普通文件: {output}")
    if not os.access(real_parent, os.W_OK | os.X_OK):
        raise OutputPathError(f"输出父目录不可写: {real_parent}")
    return output


def validate_reference_image(data: bytes) -> None:
    """Decode the reference before submitting other paid jobs in the batch."""
    Image = _image_decoder()
    try:
        with Image.open(io.BytesIO(data), formats=["JPEG", "PNG", "WEBP", "GIF"]) as image:
            if image.width * image.height > _MAX_PIXELS:
                raise ImageResponseError("参考图像素数超出限制")
            image.load()
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ImageResponseError(f"参考图无法解码: {exc}") from exc


def preflight_batch_outputs(tasks: list, *, default_output_format: str = "png") -> list:
    """Validate the entire batch before starting any provider request.

    Return copies with canonical destinations so relative and symlink-parent
    aliases cannot race to overwrite another task's output.
    """
    prepared = []
    seen = set()
    directory_rules = {}
    for index, task in enumerate(tasks):
        if not isinstance(task, dict) or not task.get("output"):
            raise OutputPathError(f"任务 #{index + 1} 缺少 output")
        image_format = task.get("output_format", default_output_format)
        if not isinstance(image_format, str) or image_format not in _OUTPUT_SUFFIXES:
            raise OutputPathError(
                f"任务 #{index + 1} 的 output_format 非法: {image_format!r}，"
                f"可选: {', '.join(sorted(_OUTPUT_SUFFIXES))}"
            )
        output = validate_output_path(task["output"], image_format=image_format)
        stat = output.parent.stat()
        directory = (stat.st_dev, stat.st_ino)
        if directory not in directory_rules:
            # Filename equivalence belongs to the destination filesystem, not the OS.
            with tempfile.NamedTemporaryFile(prefix=".heige-case-é-", dir=output.parent) as probe:
                probe_path = Path(probe.name)
                directory_rules[directory] = (
                    probe_path.with_name(probe_path.name.swapcase()).exists(),
                    probe_path.with_name(unicodedata.normalize("NFD", probe_path.name)).exists(),
                )
        case_insensitive, normalization_insensitive = directory_rules[directory]
        name = output.name.casefold() if case_insensitive else output.name
        if normalization_insensitive:
            name = unicodedata.normalize("NFC", name)
        key = (directory, name)
        if key in seen:
            raise OutputPathError(f"批量输出路径重复: {output}")
        seen.add(key)
        prepared.append({**task, "output": str(output)})
    return prepared


# A POST can create a billable job. Only retry explicit temporary refusals;
# server errors and gateway timeouts can follow a successful upstream POST.
RETRYABLE_STATUS_CODES = {429, 503}
UNCERTAIN_STATUS_CODES = {500, 502, 504}


def unknown_outcome(reason: str, response=None) -> dict:
    """Neither retry loop may resubmit a job whose acceptance is unknown."""
    result = {
        "success": False,
        "outcome_unknown": True,
        "batch_retryable": False,
        "error": f"结果待确认（{reason}）。请求可能已被受理，已停止自动重发，请先核对服务端记录。",
    }
    if response is not None and response.headers.get("x-request-id"):
        result["request_id"] = response.headers["x-request-id"]
    return result


def retry_output_io(operation, *args, **kwargs):
    """Retry only an idempotent GET or local write, never the image job itself."""
    import httpx

    try:
        return operation(*args, **kwargs)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code not in {429, 500, 502, 503, 504}:
            raise
    except (OSError, httpx.TransportError):
        pass
    return operation(*args, **kwargs)


def output_failure(response, error: str) -> dict:
    """Keep the provider's job identifier without retaining image data or a signed URL."""
    result = {"success": False, "batch_retryable": False, "error": error}
    request_id = response.headers.get("x-request-id")
    if request_id:
        result["request_id"] = request_id
    return result


def atomic_write_image(
    output_path: str | Path,
    data: bytes,
    *,
    image_format: str = "png",
    expected_frames: int | None = None,
    expected_size: tuple[int, int] | None = None,
    expected_delay_ms: int | None = None,
) -> Path:
    """Atomically write validated image data without following an output symlink."""
    image_format = normalize_format(image_format)
    validate_image_bytes(
        data,
        image_format=image_format,
        expected_frames=expected_frames,
        expected_size=expected_size,
        expected_delay_ms=expected_delay_ms,
    )
    output = validate_output_path(output_path, image_format=image_format)
    real_parent = output.parent

    temp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            prefix=".heige-image-",
            dir=real_parent,
            delete=False,
        ) as temp_file:
            temp_path = Path(temp_file.name)
            temp_file.write(data)
            temp_file.flush()
            os.fsync(temp_file.fileno())

        if output.is_symlink():
            raise OutputPathError(f"输出路径不能是符号链接: {output}")
        os.replace(temp_path, output)
        temp_path = None
        return output
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
