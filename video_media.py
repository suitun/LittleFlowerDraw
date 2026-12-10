"""从聊天消息和引用消息中读取视频、GIF 与图片素材。"""

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import asyncio
import base64
import binascii
import io
import math
import re
import struct
import subprocess
import tempfile

from PIL import Image

from .role_messages import (
    ImageInputError,
    ImageLimits,
    MessageImageResolver,
    _download_image,
    _message_segments,
    _reply_message_id,
    _validate_image_url,
)


_GET_MESSAGE_API = "adapter.snowluma.message.get_msg"
_GET_FILE_API = "adapter.snowluma.file.get_image"
_MAX_VIDEO_BYTES = 100 * 1024 * 1024
_VIDEO_SUFFIXES = {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi"}


class VideoMediaError(ImageInputError):
    """视频素材不可读取。"""


@dataclass(frozen=True)
class VideoAsset:
    kind: str
    data: bytes
    duration_seconds: float = 0.0
    suffix: str = ".bin"
    width: int = 0
    height: int = 0
    fps: float = 0.0

    @property
    def is_gif(self) -> bool:
        return self.data[:6] in {b"GIF87a", b"GIF89a"}

    @property
    def aspect_ratio(self) -> float:
        return self.width / self.height if self.width > 0 and self.height > 0 else 0.0


def _gif_duration(data: bytes) -> float:
    try:
        with Image.open(io.BytesIO(data)) as image:
            total = 0
            for index in range(getattr(image, "n_frames", 1)):
                image.seek(index)
                total += int(image.info.get("duration", 0) or 0)
            return total / 1000
    except (OSError, ValueError):
        return 0.0


def _gif_fps(data: bytes, duration: float) -> float:
    if duration <= 0:
        return 12.0
    try:
        with Image.open(io.BytesIO(data)) as image:
            frames = int(getattr(image, "n_frames", 1))
    except (OSError, ValueError):
        return 12.0
    return max(1.0, min(60.0, frames / duration))


def _mp4_duration(data: bytes) -> float:
    """读取 MP4/MOV 的 mvhd 时长，无法识别时返回 0。"""

    def boxes(start: int, end: int) -> List[Tuple[str, int, int]]:
        result = []
        offset = start
        while offset + 8 <= end:
            size = struct.unpack(">I", data[offset : offset + 4])[0]
            kind = data[offset + 4 : offset + 8].decode("latin1")
            header = 8
            if size == 1 and offset + 16 <= end:
                size = struct.unpack(">Q", data[offset + 8 : offset + 16])[0]
                header = 16
            elif size == 0:
                size = end - offset
            if size < header or offset + size > end:
                break
            result.append((kind, offset + header, offset + size))
            offset += size
        return result

    try:
        top = boxes(0, len(data))
        moov = next((box for box in top if box[0] == "moov"), None)
        if moov is None:
            return 0.0
        mvhd = next((box for box in boxes(moov[1], moov[2]) if box[0] == "mvhd"), None)
        if mvhd is None:
            return 0.0
        start = mvhd[1]
        version = data[start]
        if version == 1:
            timescale = struct.unpack(">I", data[start + 20 : start + 24])[0]
            duration = struct.unpack(">Q", data[start + 24 : start + 32])[0]
        else:
            timescale = struct.unpack(">I", data[start + 12 : start + 16])[0]
            duration = struct.unpack(">I", data[start + 16 : start + 20])[0]
        return duration / timescale if timescale else 0.0
    except (IndexError, struct.error, ValueError):
        return 0.0


def _mp4_dimensions(data: bytes) -> Tuple[int, int]:
    """读取 MP4/MOV 的 tkhd 显示宽高，无法识别时返回 0。"""

    def boxes(start: int, end: int) -> List[Tuple[str, int, int]]:
        result = []
        offset = start
        while offset + 8 <= end:
            size = struct.unpack(">I", data[offset : offset + 4])[0]
            kind = data[offset + 4 : offset + 8].decode("latin1")
            header = 8
            if size == 1 and offset + 16 <= end:
                size = struct.unpack(">Q", data[offset + 8 : offset + 16])[0]
                header = 16
            elif size == 0:
                size = end - offset
            if size < header or offset + size > end:
                break
            result.append((kind, offset + header, offset + size))
            offset += size
        return result

    try:
        top = boxes(0, len(data))
        moov = next((box for box in top if box[0] == "moov"), None)
        if moov is None:
            return 0, 0
        for trak in (box for box in boxes(moov[1], moov[2]) if box[0] == "trak"):
            tkhd = next((box for box in boxes(trak[1], trak[2]) if box[0] == "tkhd"), None)
            if tkhd is None:
                continue
            start = tkhd[1]
            version = data[start]
            offset = start + (88 if version == 1 else 76)
            if offset + 8 > tkhd[2]:
                continue
            width = struct.unpack(">I", data[offset : offset + 4])[0] >> 16
            height = struct.unpack(">I", data[offset + 4 : offset + 8])[0] >> 16
            if width and height:
                return width, height
    except (IndexError, struct.error, ValueError):
        pass
    return 0, 0


def _duration(data: bytes, suffix: str) -> float:
    if data[:6] in {b"GIF87a", b"GIF89a"}:
        return _gif_duration(data)
    if suffix in {".mp4", ".mov", ".m4v"}:
        return _mp4_duration(data)
    return 0.0


def probe_video_duration(data: bytes) -> float:
    """从下载的 MP4/MOV 结果中读取实际时长。"""
    return _duration(data, ".mp4")


def gif_to_mp4(data: bytes, width: int = 0, height: int = 0) -> bytes:
    """把动图转成满足参考视频最小像素数的 H.264 MP4。"""
    try:
        import imageio_ffmpeg
    except ImportError as error:
        raise VideoMediaError("动图转视频组件未安装，无法保留 GIF 动画") from error
    if width <= 0 or height <= 0:
        try:
            with Image.open(io.BytesIO(data)) as image:
                width, height = image.size
        except (OSError, ValueError):
            width = height = 0
    if width <= 0 or height <= 0:
        width = height = 640
    scale = max(1.0, (409600 / (width * height)) ** 0.5)
    target_width = max(2, int(math.ceil(width * scale / 2)) * 2)
    target_height = max(2, int(math.ceil(height * scale / 2)) * 2)
    with tempfile.TemporaryDirectory(prefix="little-flower-gif-") as directory:
        source = Path(directory) / "source.gif"
        target = Path(directory) / "reference.mp4"
        source.write_bytes(data)
        command = [
            imageio_ffmpeg.get_ffmpeg_exe(),
            "-y",
            "-loglevel",
            "error",
            "-i",
            str(source),
            "-movflags",
            "+faststart",
            "-pix_fmt",
            "yuv420p",
            "-vf",
            f"scale={target_width}:{target_height}:flags=lanczos",
            str(target),
        ]
        try:
            subprocess.run(command, check=True, capture_output=True, timeout=120)
        except (OSError, subprocess.SubprocessError) as error:
            raise VideoMediaError("GIF 动画转视频失败") from error
        if not target.is_file() or target.stat().st_size == 0:
            raise VideoMediaError("GIF 动画转视频没有产出文件")
        return target.read_bytes()


def mp4_to_gif(
    data: bytes,
    fps: float = 12,
    width: int = 0,
    height: int = 0,
    duration_seconds: float = 0,
) -> bytes:
    """把生成 MP4 转成与原 GIF 同时长、同尺寸、同帧率的循环 GIF。"""
    try:
        import imageio_ffmpeg
    except ImportError as error:
        raise VideoMediaError("视频转 GIF 组件未安装") from error
    with tempfile.TemporaryDirectory(prefix="little-flower-video-") as directory:
        source = Path(directory) / "result.mp4"
        target = Path(directory) / "result.gif"
        source.write_bytes(data)
        scale = f"scale={width}:{height}:flags=lanczos" if width > 0 and height > 0 else "scale='min(480,iw)':-2:flags=lanczos"
        filter_graph = (
            f"fps={max(1.0, min(60.0, fps))},{scale},"
            "split[s0][s1];[s0]palettegen=max_colors=256[p];[s1][p]paletteuse=dither=sierra2_4a"
        )
        command = [
            imageio_ffmpeg.get_ffmpeg_exe(),
            "-y",
            "-loglevel",
            "error",
            "-i",
            str(source),
        ]
        if duration_seconds > 0:
            command.extend(["-t", f"{duration_seconds:.3f}"])
        command.extend(["-loop", "0", "-vf", filter_graph, str(target)])
        try:
            subprocess.run(command, check=True, capture_output=True, timeout=240)
        except (OSError, subprocess.SubprocessError) as error:
            raise VideoMediaError("视频转 GIF 失败") from error
        if not target.is_file() or target.stat().st_size == 0:
            raise VideoMediaError("视频转 GIF 没有产出文件")
        return target.read_bytes()


def _decode_base64(value: str, max_bytes: int) -> bytes:
    if value.startswith("base64://"):
        value = value[len("base64://") :]
    try:
        data = base64.b64decode(value, validate=True)
    except (binascii.Error, ValueError):
        raise VideoMediaError("视频素材数据不完整") from None
    if len(data) > max_bytes:
        raise VideoMediaError("视频素材超过 100MB")
    return data


def _suffix_from(value: str, default: str) -> str:
    suffix = Path(urlsplit(value).path).suffix.lower()
    return suffix if suffix in _VIDEO_SUFFIXES or suffix == ".gif" else default


def _segment_details(segment: Dict[str, Any]) -> Dict[str, Any]:
    details = segment.get("data")
    return details if isinstance(details, dict) else {}


def _is_video_segment(segment: Dict[str, Any]) -> bool:
    kind = str(segment.get("type") or "").lower()
    if kind in {"image", "emoji"}:
        return False
    details = _segment_details(segment)
    suffix = _suffix_from(str(details.get("file") or details.get("url") or ""), "")
    return kind == "video" or suffix in _VIDEO_SUFFIXES


class MessageVideoResolver:
    def __init__(self, ctx: Any, limits: ImageLimits) -> None:
        self.ctx = ctx
        self.limits = limits
        self.image_resolver = MessageImageResolver(ctx, limits)

    async def resolve(self, message: Dict[str, Any], stream_id: str) -> Tuple[List[VideoAsset], List[VideoAsset]]:
        segments = _message_segments(message)
        assets = [segment for segment in segments if segment.get("type") in {"image", "emoji", "video", "file"}]
        if not assets:
            target_id = _reply_message_id(message)
            if not target_id:
                return [], []
            assets = await self._quoted_assets(target_id, stream_id)
        images: List[VideoAsset] = []
        videos: List[VideoAsset] = []
        for segment in assets:
            if _is_video_segment(segment):
                data = await self._load_binary(segment, _MAX_VIDEO_BYTES)
                suffix = _suffix_from(str(_segment_details(segment).get("file") or ""), ".mp4")
                width, height = _mp4_dimensions(data)
                videos.append(VideoAsset("video", data, _duration(data, suffix), suffix, width, height))
                continue
            data = await self._load_image(segment)
            with Image.open(io.BytesIO(data)) as image:
                width, height = image.size
            if data[:6] in {b"GIF87a", b"GIF89a"}:
                duration = _gif_duration(data)
                images.append(VideoAsset("image", data, duration, ".gif", width, height, _gif_fps(data, duration)))
            else:
                images.append(VideoAsset("image", data, 0.0, ".png", width, height))
        return images, videos

    async def _quoted_assets(self, target_id: str, stream_id: str) -> List[Dict[str, Any]]:
        try:
            historical = await asyncio.wait_for(
                self.ctx.message.get_by_id(target_id, stream_id=stream_id, include_binary_data=True),
                timeout=8,
            )
        except Exception:
            historical = None
        candidates = [historical] if isinstance(historical, dict) else []
        for item in list(candidates):
            if isinstance(item.get("data"), dict):
                candidates.append(item["data"])
        for candidate in candidates:
            segments = [
                segment for segment in _message_segments(candidate)
                if segment.get("type") in {"image", "emoji", "video", "file"}
            ]
            if segments:
                return segments
        try:
            detail = await asyncio.wait_for(
                self.ctx.api.call(_GET_MESSAGE_API, version="1", message_id=target_id), timeout=8
            )
        except Exception:
            detail = None
        candidates = [detail] if isinstance(detail, dict) else []
        if isinstance(detail, dict) and isinstance(detail.get("data"), dict):
            candidates.append(detail["data"])
        for candidate in candidates:
            segments = [
                segment for segment in _message_segments(candidate)
                if segment.get("type") in {"image", "emoji", "video", "file"}
            ]
            if segments:
                return segments
            filename = self._video_filename(candidate)
            if filename:
                data = await self._load_qq_file(filename)
                if data:
                    return [{"type": "video", "binary_data_base64": base64.b64encode(data).decode("ascii")}]
        return []

    @staticmethod
    def _video_filename(candidate: Dict[str, Any]) -> str:
        text = str(candidate.get("processed_plain_text") or "")
        match = re.search(r"(?:文件|file)[：:\s]+([^\s]+\.(?:mp4|mov|m4v|webm|mkv|avi))", text, re.IGNORECASE)
        if match:
            return match.group(1)
        raw = candidate.get("raw_message")
        if isinstance(raw, list):
            for segment in raw:
                details = segment.get("data")
                if isinstance(details, dict):
                    value = str(details.get("file") or details.get("url") or "")
                    if _suffix_from(value, "") in _VIDEO_SUFFIXES:
                        return value
        return ""

    async def _load_qq_file(self, filename: str) -> Optional[bytes]:
        for api_name, params in (
            ("adapter.napcat.file.get_file", {"file_id": filename}),
            ("adapter.napcat.file.get_private_file_url", {"file_id": filename}),
        ):
            try:
                response = await asyncio.wait_for(
                    self.ctx.api.call(api_name, version="1", params=params), timeout=8
                )
            except Exception:
                continue
            payload = response.get("data", response) if isinstance(response, dict) else None
            if not isinstance(payload, dict):
                continue
            encoded = payload.get("base64")
            if isinstance(encoded, str) and encoded:
                return await asyncio.to_thread(_decode_base64, encoded, _MAX_VIDEO_BYTES)
            url = str(payload.get("url") or "").strip()
            if url:
                _validate_image_url(url)
                return await asyncio.to_thread(_download_image, url, _MAX_VIDEO_BYTES)
        return None

    async def _load_image(self, segment: Dict[str, Any]) -> bytes:
        fake = {"raw_message": [segment], "message": [segment], "session_id": ""}
        return (await self.image_resolver.resolve_many(fake, ""))[0]

    async def _load_binary(self, segment: Dict[str, Any], max_bytes: int) -> bytes:
        encoded = segment.get("binary_data_base64")
        if isinstance(encoded, str) and encoded:
            return await asyncio.to_thread(_decode_base64, encoded, max_bytes)
        details = _segment_details(segment)
        encoded = details.get("base64")
        if isinstance(encoded, str) and encoded:
            return await asyncio.to_thread(_decode_base64, encoded, max_bytes)
        file_reference = str(details.get("file") or details.get("path") or "").strip()
        if file_reference.startswith("base64://"):
            return await asyncio.to_thread(_decode_base64, file_reference, max_bytes)
        url = str(details.get("url") or "").strip()
        if not url and file_reference.startswith(("http://", "https://")):
            url, file_reference = file_reference, ""
        if url:
            _validate_image_url(url)
            return await asyncio.to_thread(_download_image, url, max_bytes)
        if not file_reference or file_reference.startswith("file://") or Path(file_reference).is_absolute():
            raise VideoMediaError("视频素材缺少可用内容")
        try:
            response = await asyncio.wait_for(
                self.ctx.api.call(_GET_FILE_API, version="1", params={"file": file_reference}), timeout=8
            )
        except Exception:
            raise VideoMediaError("QQ 连接器读取视频失败") from None
        info = response.get("data") if isinstance(response, dict) else None
        if not isinstance(info, dict):
            raise VideoMediaError("QQ 连接器没有返回视频内容")
        encoded = info.get("base64")
        if isinstance(encoded, str) and encoded:
            return await asyncio.to_thread(_decode_base64, encoded, max_bytes)
        url = str(info.get("url") or "").strip()
        if url:
            _validate_image_url(url)
            return await asyncio.to_thread(_download_image, url, max_bytes)
        raise VideoMediaError("QQ 连接器没有提供视频下载地址")
