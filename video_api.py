"""Seedance/OpenAI 兼容视频接口配置与客户端。"""

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import json
import math
import time
import uuid


DEFAULT_SUBMIT_PATH = "/v1/videos"
DEFAULT_MODEL = "seedance2.5-flash"
DEFAULT_RESOLUTION = "480p"
DEFAULT_ASPECT_RATIO = "Auto"
DEFAULT_MAX_IMAGES = 9
DEFAULT_MAX_VIDEOS = 10
DEFAULT_MIN_SECONDS = 4
DEFAULT_MAX_SECONDS = 30
DEFAULT_SECONDS = 4
_MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024
_SUPPORTED_ASPECTS = {
    "seedance2.0": ("16:9", "9:16", "4:3", "3:4", "1:1", "21:9"),
    "seedance2.5": ("16:9", "9:16", "4:3", "3:4", "1:1", "21:9"),
    "seedance2.5-flash": ("16:9", "9:16", "4:3", "3:4", "1:1", "21:9"),
    "wan": ("16:9", "9:16", "4:3", "3:4", "1:1"),
    "magi": ("16:9", "9:16", "4:3", "3:4", "1:1"),
    "minimax": ("16:9", "9:16", "4:3", "3:4", "1:1"),
    "muse": ("16:9", "9:16", "4:3", "3:4", "1:1"),
}


def resolve_aspect_ratio(model: str, configured: str, width: int, height: int) -> str:
    """把 Auto 按素材宽高解析成模型支持的最接近比例。"""
    if configured and configured.lower() != "auto":
        return configured
    choices = ("16:9", "9:16", "4:3", "3:4", "1:1", "21:9")
    normalized = model.lower()
    for prefix, values in _SUPPORTED_ASPECTS.items():
        if normalized.startswith(prefix):
            choices = values
            break
    ratio = width / height if width > 0 and height > 0 else 16 / 9
    values = []
    for choice in choices:
        left, right = choice.split(":")
        values.append((choice, float(left) / float(right)))
    return min(values, key=lambda item: abs(math.log(ratio / item[1])))[0]


class VideoApiError(RuntimeError):
    """视频接口调用失败。"""


@dataclass
class VideoApiConfig:
    profile_id: str = "default"
    name: str = "默认视频 API"
    base_url: str = ""
    api_key: str = ""
    model: str = DEFAULT_MODEL
    resolution: str = DEFAULT_RESOLUTION
    aspect_ratio: str = DEFAULT_ASPECT_RATIO
    default_seconds: float = DEFAULT_SECONDS
    min_seconds: float = DEFAULT_MIN_SECONDS
    max_seconds: float = DEFAULT_MAX_SECONDS
    max_images: int = DEFAULT_MAX_IMAGES
    max_videos: int = DEFAULT_MAX_VIDEOS
    poll_interval_seconds: int = 5
    timeout_seconds: int = 1800
    submit_path: str = DEFAULT_SUBMIT_PATH

    def __post_init__(self) -> None:
        self.base_url = self.base_url.strip().rstrip("/")
        self.api_key = self.api_key.strip()
        self.model = self.model.strip()
        self.profile_id = (self.profile_id or "default").strip() or "default"
        self.name = self.name.strip() or "默认视频 API"
        self.submit_path = "/" + self.submit_path.strip().lstrip("/") if self.submit_path.strip() else DEFAULT_SUBMIT_PATH
        if self.min_seconds <= 0 or self.max_seconds < self.min_seconds:
            raise ValueError("视频时长范围无效")
        self.default_seconds = min(max(self.default_seconds, self.min_seconds), self.max_seconds)
        if self.max_images < 0 or self.max_videos < 0:
            raise ValueError("视频素材数量限制不能为负数")
        if self.poll_interval_seconds < 1 or self.timeout_seconds < 30:
            raise ValueError("视频轮询或超时配置无效")

    @property
    def configured(self) -> bool:
        return bool(self.base_url and self.api_key and self.model)

    def endpoint(self, path: str = "") -> str:
        base = self.base_url.rstrip("/")
        clean = path.strip("/")
        if base.endswith("/v1") and clean.startswith("v1/"):
            clean = clean[3:]
        return f"{base}/{clean}" if clean else base

    @property
    def submit_url(self) -> str:
        return self.endpoint(self.submit_path)

    def task_url(self, task_id: str) -> str:
        return self.endpoint(f"{self.submit_path}/{task_id}")

    def content_url(self, task_id: str) -> str:
        return self.endpoint(f"{self.submit_path}/{task_id}/content")

    def public(self) -> Dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "name": self.name,
            "base_url": self.base_url,
            "api_key": self.api_key,
            "model": self.model,
            "resolution": self.resolution,
            "aspect_ratio": self.aspect_ratio,
            "default_seconds": self.default_seconds,
            "min_seconds": self.min_seconds,
            "max_seconds": self.max_seconds,
            "max_images": self.max_images,
            "max_videos": self.max_videos,
            "poll_interval_seconds": self.poll_interval_seconds,
            "timeout_seconds": self.timeout_seconds,
            "submit_path": self.submit_path,
        }


@dataclass
class VideoApiRoute:
    route_id: str
    name: str
    scope: str
    target_id: str
    profile_id: str


class VideoApiStore:
    FILE_NAME = "video_api.json"

    def __init__(self, data_dir: Path) -> None:
        self.path = data_dir.resolve() / self.FILE_NAME
        self._configs: List[VideoApiConfig] = []
        self._active_id = "default"
        self._routes: List[VideoApiRoute] = []
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            self._configs = [VideoApiConfig()]
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            self._configs = [VideoApiConfig()]
            return
        configs = data.get("profiles") if isinstance(data, dict) else None
        if isinstance(configs, list):
            for item in configs:
                if isinstance(item, dict):
                    try:
                        self._configs.append(VideoApiConfig(**item))
                    except (TypeError, ValueError):
                        continue
        if not self._configs:
            self._configs = [VideoApiConfig()]
        active = str(data.get("active_id") or self._configs[0].profile_id)
        self._active_id = active if any(item.profile_id == active for item in self._configs) else self._configs[0].profile_id
        routes = data.get("routes") if isinstance(data, dict) else None
        if isinstance(routes, list):
            for item in routes:
                if isinstance(item, dict):
                    try:
                        self._routes.append(VideoApiRoute(**item))
                    except (TypeError, ValueError):
                        continue

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "active_id": self._active_id,
            "profiles": [item.public() for item in self._configs],
            "routes": [route.__dict__ for route in self._routes],
        }
        self.path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def list(self) -> List[VideoApiConfig]:
        return list(self._configs)

    def get(self, profile_id: str) -> Optional[VideoApiConfig]:
        return next((item for item in self._configs if item.profile_id == profile_id), None)

    def current(self) -> VideoApiConfig:
        return self.get(self._active_id) or self._configs[0]

    def active_id(self) -> str:
        return self._active_id

    def save(self, config: VideoApiConfig) -> VideoApiConfig:
        for index, item in enumerate(self._configs):
            if item.profile_id == config.profile_id:
                self._configs[index] = config
                break
        else:
            self._configs.append(config)
        self._save()
        return config

    def delete(self, profile_id: str) -> bool:
        if len(self._configs) <= 1:
            return False
        before = len(self._configs)
        self._configs = [item for item in self._configs if item.profile_id != profile_id]
        if self._active_id == profile_id:
            self._active_id = self._configs[0].profile_id
        self._routes = [route for route in self._routes if route.profile_id != profile_id]
        self._save()
        return len(self._configs) != before

    def set_active(self, profile_id: str) -> bool:
        if self.get(profile_id) is None:
            return False
        self._active_id = profile_id
        self._save()
        return True

    def list_routes(self) -> List[VideoApiRoute]:
        return list(self._routes)

    def resolve(self, scope: str, target_id: str) -> Optional[VideoApiConfig]:
        for route in self._routes:
            if route.scope == scope and route.target_id == str(target_id):
                config = self.get(route.profile_id)
                if config is not None:
                    return config
        return self.current()

    def save_route(self, route: VideoApiRoute) -> None:
        self._routes = [item for item in self._routes if item.route_id != route.route_id]
        self._routes.append(route)
        self._save()

    def delete_route(self, route_id: str) -> bool:
        before = len(self._routes)
        self._routes = [item for item in self._routes if item.route_id != route_id]
        if len(self._routes) == before:
            return False
        self._save()
        return True


def _multipart(fields: Dict[str, str], images: List[Tuple[str, bytes]], videos: List[Tuple[str, bytes]]) -> Tuple[bytes, str]:
    boundary = f"----LittleFlowerDraw{uuid.uuid4().hex}"
    chunks: List[bytes] = []
    for name, value in fields.items():
        chunks.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'.encode("utf-8")
        )
    for name, data in images:
        chunks.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="reference_images"; filename="{name}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n".encode("utf-8")
            + data
            + b"\r\n"
        )
    for name, data in videos:
        chunks.append(
            f'--{boundary}\r\nContent-Disposition: form-data; name="reference_videos"; filename="{name}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n".encode("utf-8")
            + data
            + b"\r\n"
        )
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), boundary


class VideoClient:
    def __init__(self, config: VideoApiConfig) -> None:
        self.config = config

    def _request(self, request: Request, timeout: int) -> bytes:
        try:
            with urlopen(request, timeout=timeout) as response:
                return response.read()
        except HTTPError as error:
            body = error.read().decode("utf-8", errors="replace")
            error.close()
            raise VideoApiError(f"视频接口返回 {error.code}：{body[:1000]}") from None
        except (URLError, TimeoutError, OSError) as error:
            raise VideoApiError(f"视频接口连接失败：{error}") from None

    def submit(
        self,
        prompt: str,
        seconds: float,
        *,
        images: List[bytes],
        videos: List[bytes],
    ) -> str:
        if not self.config.configured:
            raise VideoApiError("视频 API 尚未配置完整")
        fields = {
            "model": self.config.model,
            "prompt": prompt,
            "seconds": str(max(1, int(round(seconds)))),
            "resolution": self.config.resolution,
            "aspect_ratio": self.config.aspect_ratio,
        }
        image_files = [(f"reference-{index}.gif" if data[:6] in (b"GIF87a", b"GIF89a") else f"reference-{index}.png", data) for index, data in enumerate(images)]
        video_files = [(f"reference-{index}.mp4", data) for index, data in enumerate(videos)]
        body, boundary = _multipart(fields, image_files, video_files)
        request = Request(
            self.config.submit_url,
            data=body,
            headers={
                "Authorization": f"Bearer {self.config.api_key}",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
            method="POST",
        )
        payload = json.loads(self._request(request, 120).decode("utf-8"))
        task_id = str(payload.get("id") or payload.get("task_id") or "").strip()
        if not task_id:
            raise VideoApiError("视频接口没有返回任务 ID")
        return task_id

    def poll(self, task_id: str) -> Dict[str, Any]:
        request = Request(
            self.config.task_url(task_id),
            headers={"Authorization": f"Bearer {self.config.api_key}"},
        )
        return json.loads(self._request(request, 30).decode("utf-8"))

    def download(self, task_id: str) -> bytes:
        request = Request(
            self.config.content_url(task_id),
            headers={"Authorization": f"Bearer {self.config.api_key}"},
        )
        delays = (5, 10, 20, 30)
        for attempt in range(len(delays) + 1):
            try:
                data = self._request(request, 300)
                if len(data) > _MAX_DOWNLOAD_BYTES:
                    raise VideoApiError("视频结果超过下载上限")
                return data
            except VideoApiError as error:
                message = str(error)
                retryable = any(
                    marker in message
                    for marker in ("429", "500", "502", "503", "504", "超时", "timed out", "连接失败")
                )
                if not retryable or attempt >= len(delays):
                    raise
                time.sleep(delays[attempt])
        raise VideoApiError("视频结果下载失败")
