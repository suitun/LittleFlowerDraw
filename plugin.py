"""小花绘：角色参考图库与聊天入口。"""

from collections import OrderedDict
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple, Union

import asyncio
import base64
import io
import json
import os
import subprocess
import sys
import time
import unicodedata
import uuid

from PIL import Image, UnidentifiedImageError
from maibot_sdk import API, HookHandler, MaiBotPlugin, Tool
from maibot_sdk.types import HookMode, ToolParameterInfo, ToolParamType

from .command_guard import CommandGuard
from .command_registry import ACTION_COMMANDS, DRAWING_COMMANDS, VIDEO_COMMANDS
from .command_usage import CommandUsageStore
from .drawing_api import (
    DrawingApiConfig,
    DrawingApiError,
    DrawingApiRoute,
    DrawingApiStore,
    DrawingResult,
    OpenAIImageClient,
    _is_content_rejection,
    fetch_models,
)
from .drawing_patterns import DRAWING_KIND_LABELS, DrawingCandidate, match_drawing_request
from .drawing_tasks import (
    ActiveTaskError,
    DuplicateTaskError,
    DrawingTaskStore,
    QueueFullError,
    TaskRecord,
)
from .help_image import render_help_image, render_ranking_image
from .role_messages import (
    CorruptImageError,
    ImageInputError,
    ImageLimits,
    ImageTooLargeError,
    MessageImageResolver,
    MissingImageError,
    UnsupportedImageFormatError,
    get_message_text,
    message_mentions_user,
    validate_image,
)
from .role_patterns import (
    RoleRequest,
    match_request,
    pick_reply,
    render_drawing_count_reply,
    render_drawing_error_reply,
    render_drawing_reply,
    render_image_format_reply,
    render_image_reason_reply,
    render_image_size_reply,
    render_list_reply,
    render_reply,
    render_task_fail_reply,
    render_task_reply,
    valid_role_name,
)
from .role_store import RoleStore
from .role_webui import (    CACHE_DIR_NAME,
    data_url,
    detail_payload,
    list_payload,
    render_path_cached,
    thumbnail_payload,
)
from .settings import LittleFlowerDrawConfig
from .video_api import VideoApiConfig, VideoApiError, VideoApiRoute, VideoApiStore, VideoClient, resolve_aspect_ratio
from .video_media import (
    MessageVideoResolver,
    VideoAsset,
    VideoMediaError,
    _mp4_dimensions,
    gif_to_mp4,
    mp4_to_gif,
    probe_video_duration,
)
from .video_patterns import VideoCandidate, match_video_request
from .video_tasks import (
    VideoActiveTaskError,
    VideoQueueFullError,
    VideoTaskError,
    VideoTaskRecord,
    VideoTaskStore,
)
from .webui_settings import GroupQuota, WebUISettings, WebUISettingsStore, load_legacy_settings


GLOBAL_LIBRARY_SCOPE = "global"
API_502_RETRY_LIMIT = 2
API_502_RETRY_DELAY = 3.0


def _merge_settings(base: Dict[str, Any], updates: Dict[str, Any]) -> None:
    """把 WebUI 提交的分组深度合并进当前设置，兼容旧页面缺少的新字段。"""
    for key, value in updates.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _merge_settings(base[key], value)
        else:
            base[key] = value


@dataclass(frozen=True)
class LibraryJob:
    command_id: str
    request: RoleRequest
    message: Dict[str, Any]
    settings: WebUISettings


@dataclass(frozen=True)
class DrawingSubmitJob:
    command_id: str
    candidate: DrawingCandidate
    message: Dict[str, Any]
    settings: WebUISettings
    bot_initiated: bool = False
    reference_images: Optional[List[bytes]] = None


@dataclass(frozen=True)
class VideoSubmitJob:
    command_id: str
    candidate: VideoCandidate
    message: Dict[str, Any]
    settings: WebUISettings
    bot_initiated: bool = False
    reference_images: Optional[List[bytes]] = None
    reference_videos: Optional[List[bytes]] = None


Job = Union[LibraryJob, DrawingSubmitJob, VideoSubmitJob]


class ReplyDeliveryError(RuntimeError):
    """业务结果未能发送到聊天平台。"""


class LittleFlowerDrawPlugin(MaiBotPlugin):
    """所有群和用户共享的角色图片库。"""

    config_model = LittleFlowerDrawConfig

    def __init__(self) -> None:
        super().__init__()
        self._store: Optional[RoleStore] = None
        self._usage_store: Optional[CommandUsageStore] = None
        self._settings_store: Optional[WebUISettingsStore] = None
        self._drawing_api_store: Optional[DrawingApiStore] = None
        self._task_store: Optional[DrawingTaskStore] = None
        self._video_api_store: Optional[VideoApiStore] = None
        self._video_task_store: Optional[VideoTaskStore] = None
        self._video_worker: Optional[asyncio.Task[None]] = None
        self._video_scheduler: Optional[asyncio.Task[None]] = None
        self._video_maintenance: Optional[asyncio.Task[None]] = None
        self._video_running: Set[asyncio.Task[None]] = set()
        self._video_wakeup = asyncio.Event()
        self._last_video_finished_at = 0.0
        self._guard: Optional[CommandGuard] = None
        self._queue: asyncio.Queue[Job] = asyncio.Queue(maxsize=8)
        self._worker: Optional[asyncio.Task[None]] = None
        self._task_scheduler: Optional[asyncio.Task[None]] = None
        self._task_maintenance: Optional[asyncio.Task[None]] = None
        self._task_running: Set[asyncio.Task[None]] = set()
        self._task_wakeup = asyncio.Event()
        self._task_submit_lock = asyncio.Lock()
        self._last_task_finished_at = 0.0
        self._pending_writes: Set[asyncio.Task[bool]] = set()
        self._seen_messages: OrderedDict[Tuple[str, ...], None] = OrderedDict()
        self._stream_is_group: Dict[str, bool] = {}

    async def on_load(self) -> None:
        self._store = await asyncio.to_thread(RoleStore, self.ctx.paths.data_dir)
        self._usage_store = await asyncio.to_thread(CommandUsageStore, self.ctx.paths.data_dir)
        self._settings_store = await asyncio.to_thread(WebUISettingsStore, self.ctx.paths.data_dir)
        legacy = await asyncio.to_thread(load_legacy_settings, Path(__file__).with_name("config.toml"))
        await asyncio.to_thread(self._settings_store.load, legacy)
        self._drawing_api_store = DrawingApiStore(self.ctx.paths.data_dir)
        await asyncio.to_thread(self._drawing_api_store.load)
        self._guard = CommandGuard(self._usage_store, self._settings_store)
        self._task_store = await asyncio.to_thread(DrawingTaskStore, self.ctx.paths.data_dir)
        recovered = await asyncio.to_thread(self._task_store.recover_running)
        for task in recovered:
            await self._refund_task(task)
        self._video_api_store = await asyncio.to_thread(VideoApiStore, self.ctx.paths.data_dir)
        self._video_task_store = await asyncio.to_thread(VideoTaskStore, self.ctx.paths.data_dir)
        recovered_video = await asyncio.to_thread(self._video_task_store.recover_running)
        for task in recovered_video:
            if task.quota_counted and not task.quota_refunded and self._guard is not None:
                await asyncio.to_thread(
                    self._guard.refund_task, task.id, task.command_id, task.requester_id, task.group_quota_window_start
                )
                with self._video_task_store._connection() as connection, connection:
                    connection.execute("UPDATE video_tasks SET quota_refunded=1 WHERE id=?", (task.id,))
        self._worker = asyncio.create_task(self._run_jobs(), name="little-flower-draw.submission")
        self._video_worker = asyncio.create_task(
            self._run_video_scheduler(), name="little-flower-draw.video-queue"
        )
        self._video_maintenance = asyncio.create_task(
            self._run_video_maintenance(), name="little-flower-draw.video-maintenance"
        )
        self._task_scheduler = asyncio.create_task(
            self._run_task_scheduler(), name="little-flower-draw.task-queue"
        )
        self._task_maintenance = asyncio.create_task(
            self._run_task_maintenance(), name="little-flower-draw.task-maintenance"
        )
        self.ctx.logger.info("小花绘角色库、任务队列与权限守卫已加载")

    async def on_unload(self) -> None:
        if self._worker is not None:
            self._worker.cancel()
            await asyncio.gather(self._worker, return_exceptions=True)
            self._worker = None
        if self._task_scheduler is not None:
            self._task_scheduler.cancel()
            await asyncio.gather(self._task_scheduler, return_exceptions=True)
            self._task_scheduler = None
        if self._video_worker is not None:
            self._video_worker.cancel()
            await asyncio.gather(self._video_worker, return_exceptions=True)
            self._video_worker = None
        if self._video_maintenance is not None:
            self._video_maintenance.cancel()
            await asyncio.gather(self._video_maintenance, return_exceptions=True)
            self._video_maintenance = None
        for task in list(self._video_running):
            task.cancel()
        self._video_running.clear()
        if self._task_maintenance is not None:
            self._task_maintenance.cancel()
            await asyncio.gather(self._task_maintenance, return_exceptions=True)
            self._task_maintenance = None
        for task in list(self._task_running):
            task.cancel()
        if self._task_running:
            await asyncio.gather(*self._task_running, return_exceptions=True)
            self._task_running.clear()
        # 等待已经被取消但仍在线程池中收尾的 SQLite 操作结束，避免 Windows 上数据库文件被锁。
        try:
            await asyncio.wait_for(
                asyncio.get_running_loop().run_in_executor(None, lambda: None), timeout=3
            )
        except asyncio.TimeoutError:
            pass
        await self._finish_pending_writes()
        while not self._queue.empty():
            self._queue.get_nowait()
            self._queue.task_done()
        self._seen_messages.clear()
        self._guard = None
        self._usage_store = None
        self._settings_store = None
        self._drawing_api_store = None
        self._task_store = None
        self._video_api_store = None
        self._video_task_store = None
        self.ctx.logger.info("小花绘角色库与任务队列已卸载")

    async def on_config_update(self, scope: str, config_data: Dict[str, Any], version: str) -> None:
        if scope == "self":
            self.ctx.logger.info("小花绘角色库配置已更新，后续请求立即使用新触发词与回复文案：%s", version)

    async def _resolve_tool_message(
        self,
        message: Any,
        *,
        stream_id: str,
        image_message_id: str,
        user_id: str,
        group_id: str,
    ) -> Optional[Dict[str, Any]]:
        """工具调用没有注入 message 时，从当前聊天历史恢复上下文。"""
        if isinstance(message, dict):
            return message
        if not stream_id:
            return None
        selected: Optional[Dict[str, Any]] = None
        if image_message_id:
            result = await self.ctx.message.get_by_id(
                image_message_id,
                stream_id=stream_id,
                include_binary_data=True,
            )
            candidate = result.get("message", result) if isinstance(result, dict) else None
            if isinstance(candidate, dict):
                selected = candidate
        recent = await self.ctx.call_capability(
            "message.get_recent",
            chat_id=stream_id,
            limit=30,
            include_binary_data=True,
        )
        messages = recent if isinstance(recent, list) else (
            recent.get("messages") if isinstance(recent, dict) else None
        )
        if isinstance(messages, list):
            usable = [item for item in messages if isinstance(item, dict)]
            if selected is None and image_message_id:
                selected = next(
                    (item for item in usable if str(item.get("message_id") or "") == image_message_id),
                    None,
                )
            if selected is not None:
                return selected
            if user_id:
                matching = [
                    item
                    for item in usable
                    if str(
                        ((item.get("message_info") or {}).get("user_info") or {}).get("user_id") or ""
                    )
                    == user_id
                    and str(item.get("account_id") or "") != user_id
                ]
                if matching:
                    return matching[-1]
            user_messages = [
                item
                for item in usable
                if str(
                    ((item.get("message_info") or {}).get("user_info") or {}).get("user_id") or ""
                )
                != str(item.get("account_id") or "")
            ]
            if user_messages:
                return user_messages[-1]
            if usable:
                return usable[-1]
        streams_result = await self.ctx.chat.get_all_streams(platform="qq")
        streams = streams_result.get("streams") if isinstance(streams_result, dict) else None
        stream = next(
            (
                item
                for item in (streams or [])
                if isinstance(item, dict)
                and str(item.get("stream_id") or item.get("session_id") or "") == stream_id
            ),
            None,
        )
        if not isinstance(stream, dict):
            return None
        resolved_group_id = group_id or str(stream.get("group_id") or "")
        resolved_user_id = user_id or str(stream.get("user_id") or "")
        if not resolved_user_id:
            return None
        message_info: Dict[str, Any] = {
            "user_info": {
                "user_id": resolved_user_id,
                "user_nickname": str(stream.get("user_nickname") or ""),
                "user_cardname": str(stream.get("user_cardname") or ""),
            }
        }
        if resolved_group_id:
            message_info["group_info"] = {
                "group_id": resolved_group_id,
                "group_name": str(stream.get("group_name") or ""),
            }
        return {
            "platform": str(stream.get("platform") or "qq"),
            "account_id": str(stream.get("account_id") or ""),
            "scope": str(stream.get("scope") or ""),
            "session_id": stream_id,
            "message_id": image_message_id,
            "message_info": message_info,
            "raw_message": [],
        }

    @Tool(
        "little_flower_draw",
        description=(
            "按需生成图片或编辑聊天中已有的图片。用户要求画图时选择 generate；"
            "用户要求修改当前消息附图或引用图时选择 edit。编辑其他历史图片时提供该图片在当前聊天中的 message_id。"
            "仅在用户确实想要图片创作或修改时调用；prompt 写清完整画面或修改要求。"
        ),
        parameters=[
            ToolParameterInfo(
                name="mode",
                param_type=ToolParamType.STRING,
                description="generate=从文字生成；edit=基于聊天图片进行编辑。",
                required=True,
                enum_values=["generate", "edit"],
            ),
            ToolParameterInfo(
                name="prompt",
                param_type=ToolParamType.STRING,
                description="要生成的画面描述，或对参考图的具体修改要求。",
                required=True,
            ),
            ToolParameterInfo(
                name="image_message_id",
                param_type=ToolParamType.STRING,
                description="可选。编辑较早消息中的图片时填写其 message_id；不填则使用当前消息附图或引用图。",
                required=False,
            ),
        ],
        platforms="qq",
        core_tool=True,
    )
    async def draw_or_edit_image(
        self,
        mode: str,
        prompt: str,
        image_message_id: str = "",
        message: Optional[Dict[str, Any]] = None,
        stream_id: str = "",
        **kwargs: Any,
    ) -> Dict[str, Any]:
        """将模型选择的生图或图片编辑请求送入现有权限与绘图任务队列。"""
        if mode not in {"generate", "edit"}:
            return {"success": False, "content": "mode 只能是 generate 或 edit。"}
        prompt = prompt.strip()
        if not prompt:
            return {"success": False, "content": "请提供具体的画面描述或图片修改要求。"}
        if mode == "generate" and image_message_id.strip():
            return {"success": False, "content": "generate 模式不能指定参考图片；需要编辑图片时请使用 edit。"}
        stream_id = str(stream_id or kwargs.get("stream_id") or "").strip()
        context_message = await self._resolve_tool_message(
            message,
            stream_id=stream_id,
            image_message_id=image_message_id.strip(),
            user_id=str(kwargs.get("user_id") or ""),
            group_id=str(kwargs.get("group_id") or ""),
        )
        if context_message is None:
            return {"success": False, "content": "当前工具调用没有可用的聊天消息上下文。"}
        message = context_message
        message_info = message.get("message_info")
        user_info = message_info.get("user_info") if isinstance(message_info, dict) else None
        if message.get("platform") != "qq" or not isinstance(user_info, dict) or not user_info.get("user_id"):
            return {"success": False, "content": "小花绘工具目前只支持 QQ 聊天，且需要有效的用户上下文。"}
        settings_store = self._settings_store
        if settings_store is None:
            raise RuntimeError("小花绘设置尚未初始化")
        settings = settings_store.current()
        user_id = str(user_info["user_id"])
        account_id = str(message.get("account_id") or "")
        if not account_id:
            return {"success": False, "content": "当前 QQ 账号信息不完整，暂时无法提交图片创作。"}
        group_info = message_info.get("group_info") or {}
        group_id = str(group_info.get("group_id") or "") if isinstance(group_info, dict) else ""
        command_id = DRAWING_COMMANDS["free"]
        api_store = self._drawing_api_store
        if api_store is None:
            raise RuntimeError("小花绘绘图 API 尚未初始化")
        api = await asyncio.to_thread(
            api_store.resolve,
            "group" if group_id else "private",
            group_id or user_id,
        )
        if api is None:
            api = await asyncio.to_thread(api_store.current)
        if not api.configured:
            return {"success": False, "content": "我这边还没有可用的绘图接口，暂时没法开始。"}

        job_message = dict(message)
        selected_message_id = image_message_id.strip()
        if mode == "generate" or selected_message_id:
            job_message["raw_message"] = []
            job_message["message"] = []
            job_message.pop("reply_to", None)
        if mode == "edit" and selected_message_id:
            job_message["reply_to"] = selected_message_id

        reference_images: Optional[List[bytes]] = None
        if mode == "edit":
            if not stream_id:
                stream_id = await self._open_chat(job_message)
            limits = ImageLimits(max_image_bytes=settings.library.max_image_mb * 1024**2)
            try:
                reference_images = await MessageImageResolver(self.ctx, limits).resolve_many(
                    job_message, stream_id
                )
            except ImageInputError as error:
                return {"success": False, "content": str(error)}

        candidate = DrawingCandidate(
            kind="free",
            role_names=[],
            roles_text="",
            extra_prompt="",
            free_prompt=prompt,
        )
        job = DrawingSubmitJob(command_id, candidate, job_message, settings, bot_initiated=True, reference_images=reference_images)
        try:
            self._queue.put_nowait(job)
        except asyncio.QueueFull:
            return {"success": False, "content": "小花绘当前请求较多，绘图队列已满，请稍后再试。"}
        return {
            "success": True,
            "content": "好呀，我来处理，做好后直接把图片发到这里。",
        }

    @HookHandler(
        "chat.receive.before_process",
        name="role_library_receive",
        description="识别角色库和绘图关键词，保留入站图片并交给后台处理",
        mode=HookMode.BLOCKING,
        timeout_ms=10000,
    )
    async def receive_role_message(self, **kwargs: Any) -> Dict[str, Any]:
        message = kwargs.get("message")
        if not isinstance(message, dict) or message.get("platform") != "qq":
            return {"action": "continue"}
        info = message.get("message_info") or {}
        if not isinstance(info, dict):
            return {"action": "continue"}
        user = info.get("user_info") or {}
        group = info.get("group_info") or {}
        if not isinstance(user, dict) or not isinstance(group, dict) or not user.get("user_id"):
            return {"action": "continue"}
        account_id = str(message.get("account_id") or "")
        user_id = str(user["user_id"])
        group_id = str(group.get("group_id") or "")
        if account_id and user_id == account_id:
            return {"action": "continue"}
        settings = self._settings_store.current() if self._settings_store is not None else None
        if settings is None:
            raise RuntimeError("WebUI 设置尚未初始化")
        isolated = False
        if settings.access.whitelist_enabled:
            if group_id:
                isolated = (
                    group_id in settings.access.group_whitelist
                    and group_id not in settings.access.chat_group_ids
                )
            else:
                isolated = (
                    user_id in settings.access.private_whitelist
                    and user_id not in settings.access.chat_private_ids
                )
        text = get_message_text(message)
        mentioned_bot = message_mentions_user(message, account_id)
        request = match_request(
            text,
            settings.keywords.register_templates,
            settings.keywords.view_templates,
            settings.keywords.list_templates,
            settings.keywords.help_templates,
            settings.keywords.ranking_templates,
            settings.keywords.violation_ranking_templates,
            mentioned_bot=mentioned_bot,
        )
        drawing = None
        video = None
        if request is None:
            drawing = match_drawing_request(
                text,
                settings.drawing.replace_templates,
                settings.drawing.together_templates,
                settings.drawing.group_templates,
                settings.drawing.free_templates,
                mentioned_bot=mentioned_bot,
                role_separators=settings.drawing.role_list_separators,
            )
        if request is None and drawing is None:
            video = match_video_request(
                text,
                settings.video.templates,
                role_names=[],
                role_separators=settings.video.role_list_separators,
                mentioned_bot=mentioned_bot,
            )
            if video is not None and self._store is not None:
                names = await asyncio.to_thread(self._store.list_names, GLOBAL_LIBRARY_SCOPE)
                video = match_video_request(
                    text,
                    settings.video.templates,
                    role_names=names,
                    role_separators=settings.video.role_list_separators,
                    mentioned_bot=mentioned_bot,
                )
        if request is None and drawing is None and video is None:
            if isolated:
                # 纯插件聊天：非插件消息也在这里截断，避免进入图片识别、记忆和主聊天模型。
                return {"action": "abort", "custom_result": {"handled_by": "小花绘"}}
            return {"action": "continue"}

        message_id = str(message.get("message_id") or "")
        key = (
            "qq", account_id, str(message.get("scope") or ""),
            "group" if group_id else "private", group_id or user_id, message_id,
        )
        if message_id and key in self._seen_messages:
            return {"action": "abort", "custom_result": {"handled_by": "小花绘"}}
        command_id = (
            ACTION_COMMANDS[request.action]
            if request is not None
            else VIDEO_COMMANDS["video"]
            if video is not None
            else DRAWING_COMMANDS[drawing.kind]
        )
        guard = self._guard
        if guard is None:
            raise RuntimeError("小花绘权限守卫尚未初始化")
        decision = guard.check_access(command_id, user_id, group_id)
        if not decision.allowed:
            if not decision.silent:
                try:
                    await self._send_guard_reply(message, decision.reply, decision.reply_key)
                except Exception:
                    self.ctx.logger.exception("小花绘权限提示未能送达")
            return {"action": "abort", "custom_result": {"handled_by": "小花绘"}}
        job = (
            LibraryJob(command_id, request, message, settings)
            if request is not None
            else VideoSubmitJob(command_id, video, message, settings)
            if video is not None
            else DrawingSubmitJob(command_id, drawing, message, settings)
        )
        try:
            self._queue.put_nowait(job)
        except asyncio.QueueFull:
            try:
                await asyncio.wait_for(self._send_busy(job), timeout=2)
            except Exception:
                self.ctx.logger.exception("小花绘图库队列已满，忙碌提示未能送达")
        else:
            if message_id:
                self._seen_messages[key] = None
                while len(self._seen_messages) > 500:
                    self._seen_messages.popitem(last=False)
        # 已识别的图库请求由插件完整处理，不再交给主聊天模型生成额外回复。
        return {"action": "abort", "custom_result": {"handled_by": "小花绘"}}

    async def _send_busy(self, job: Job) -> None:
        stream_id = await self._open_chat(job.message)
        user_id = str(job.message["message_info"]["user_info"]["user_id"])
        await self._send_keyed_text(
            job.settings.replies, "busy", render_reply(job.settings.replies.busy, ""), stream_id, user_id
        )

    async def _send_guard_reply(self, message: Dict[str, Any], text: str, reply_key: str) -> None:
        if not text:
            return
        stream_id = await self._open_chat(message)
        user_id = str(message["message_info"]["user_info"]["user_id"])
        await self._send_keyed_text(
            self._settings_store.current().guard_replies, reply_key, text, stream_id, user_id
        )

    @staticmethod
    def _reply_uses_at(section: Any, key: str) -> bool:
        return key in section.at_replies

    async def _send_text(
        self,
        text: str,
        stream_id: str,
        *,
        at_user_id: str = "",
        at_enabled: bool = False,
    ) -> None:
        if not text:
            return
        if at_enabled and at_user_id and self._stream_is_group.get(stream_id, False):
            segments = [
                {"type": "at", "data": {"target_user_id": at_user_id}},
                {"type": "text", "data": text},
            ]
            if not await self.ctx.send.hybrid(segments, stream_id, storage_message=True):
                raise ReplyDeliveryError("角色库 @ 回复发送失败")
            return
        if not await self.ctx.send.text(text, stream_id, storage_message=True):
            raise ReplyDeliveryError("角色库文字回复发送失败")

    async def _send_keyed_text(
        self, section: Any, key: str, text: str, stream_id: str, user_id: str
    ) -> None:
        at_enabled = self._reply_uses_at(section, key)
        await self._send_text(text, stream_id, at_user_id=user_id, at_enabled=at_enabled)

    async def _send_help_image(self, section: Any, image: bytes, stream_id: str, user_id: str) -> None:
        at_enabled = (
            any(key in section.at_replies for key in ("help_title", "help_footer"))
            and self._stream_is_group.get(stream_id, False)
        )
        content = base64.b64encode(image).decode("ascii")
        if at_enabled and user_id:
            segments = [
                {"type": "at", "data": {"target_user_id": user_id}},
                {"type": "image", "content": content},
            ]
            if not await self.ctx.send.hybrid(segments, stream_id, storage_message=False):
                raise ReplyDeliveryError("帮助图片发送失败")
            return
        if not await self.ctx.send.image(content, stream_id, storage_message=False):
            raise ReplyDeliveryError("帮助图片发送失败")

    async def _send_image_only(self, image: bytes, stream_id: str, label: str) -> None:
        if not await self.ctx.send.image(
            base64.b64encode(image).decode("ascii"), stream_id, storage_message=False
        ):
            raise ReplyDeliveryError(f"{label}发送失败")

    async def _send_role_view(
        self,
        section: Any,
        text: str,
        image: bytes,
        stream_id: str,
        user_id: str,
    ) -> None:
        at_enabled = self._reply_uses_at(section, "view")
        segments = []
        if at_enabled and user_id and self._stream_is_group.get(stream_id, False):
            segments.append({"type": "at", "data": {"target_user_id": user_id}})
        if text:
            segments.append({"type": "text", "data": text})
        if not segments:
            if not await self.ctx.send.image(
                base64.b64encode(image).decode("ascii"), stream_id, storage_message=False
            ):
                raise ReplyDeliveryError("角色图片发送失败")
            return
        segments.append({"type": "image", "content": base64.b64encode(image).decode("ascii")})
        if not await self.ctx.send.hybrid(segments, stream_id, storage_message=False):
            raise ReplyDeliveryError("角色回复图文消息发送失败")

    async def _open_chat(self, message: Dict[str, Any]) -> str:
        info = message["message_info"]
        user = info["user_info"]
        group = info.get("group_info") or {}
        result = await self.ctx.chat.open_session(
            platform=message["platform"],
            chat_type="group" if group.get("group_id") else "private",
            user_id=str(user["user_id"]),
            group_id=str(group.get("group_id") or ""),
            account_id=str(message.get("account_id") or ""),
            scope=str(message.get("scope") or ""),
            user_nickname=str(user.get("user_nickname") or ""),
            group_name=str(group.get("group_name") or ""),
        )
        if not isinstance(result, dict) or not result.get("success") or not result.get("session_id"):
            raise RuntimeError("无法打开角色库请求对应的聊天流")
        stream_id = str(result["session_id"])
        self._stream_is_group[stream_id] = bool(group.get("group_id"))
        return stream_id

    async def _run_jobs(self) -> None:
        while True:
            job = await self._queue.get()
            stream_id = ""
            try:
                user_id = str(job.message["message_info"]["user_info"]["user_id"])
                stream_id = await self._open_chat(job.message)
                guard = self._guard
                if guard is None:
                    raise RuntimeError("小花绘权限守卫尚未初始化")
                if isinstance(job, DrawingSubmitJob):
                    succeeded = await self._handle_drawing_submission(job, stream_id)
                elif isinstance(job, VideoSubmitJob):
                    succeeded = await self._handle_video_submission(job, stream_id)
                else:
                    denied = await asyncio.to_thread(guard.check_quota, job.command_id, user_id)
                    if denied:
                        await self._send_keyed_text(
                            self._settings_store.current().guard_replies,
                            "quota_exceeded",
                            denied,
                            stream_id,
                            user_id,
                        )
                        continue
                    succeeded = await asyncio.wait_for(self._handle_job(job, stream_id), timeout=90)
                    if succeeded:
                        try:
                            await asyncio.to_thread(guard.record_success, job.command_id, user_id)
                        except Exception:
                            self.ctx.logger.exception("小花绘次数记录失败：指令=%s", job.command_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                self.ctx.logger.exception("小花绘请求处理失败：指令=%s", job.command_id)
                # 超时不会终止线程事务；下一条请求开始前也要等旧写入结束。
                await self._finish_pending_writes()
                if stream_id and not (isinstance(job, DrawingSubmitJob) and job.bot_initiated):
                    try:
                        if isinstance(job, DrawingSubmitJob):
                            await self._send_keyed_text(
                                job.settings.replies,
                                "error",
                                render_reply(job.settings.replies.error, ""),
                                stream_id,
                                user_id,
                            )
                        else:
                            await self._send_reply(
                                job.settings.replies.error,
                                stream_id,
                                job.request.role_name,
                                section=job.settings.replies,
                                key="error",
                                user_id=user_id,
                            )
                    except Exception:
                        self.ctx.logger.exception("小花绘错误提示也未能发送")
            finally:
                self._queue.task_done()

    @staticmethod
    def _split_role_pair(text: str, names: Set[str]) -> Optional[Tuple[str, str]]:
        for index in range(len(text) - 1, 0, -1):
            first, second = text[:index], text[index:]
            if first in names and second in names:
                return first, second
        return None

    async def _drawing_role_names(
        self, candidate: DrawingCandidate, settings: WebUISettings, stream_id: str, user_id: str
    ) -> Optional[List[str]]:
        store = self._store
        if store is None:
            raise RuntimeError("角色库尚未初始化")
        role_names = list(candidate.role_names)
        if candidate.kind == "together":
            names = set(await asyncio.to_thread(store.list_names, GLOBAL_LIBRARY_SCOPE))
            pair = self._split_role_pair(candidate.roles_text, names)
            if pair is None:
                await self._send_reply(
                    settings.drawing.missing_role_reply,
                    stream_id,
                    candidate.roles_text,
                    section=settings.drawing,
                    key="missing_role_reply",
                    user_id=user_id,
                )
                return None
            role_names = list(pair)
        if candidate.kind == "group":
            minimum = settings.drawing.min_group_roles
            maximum = settings.drawing.max_group_roles
            if not minimum <= len(role_names) <= maximum:
                await self._send_keyed_text(
                    settings.drawing,
                    "group_count_reply",
                    render_drawing_count_reply(settings.drawing.group_count_reply, minimum, maximum),
                    stream_id,
                    user_id,
                )
                return None
        if candidate.kind == "free":
            if not 1 <= len(role_names) <= 8:
                await self._send_keyed_text(
                    settings.drawing,
                    "free_role_count_reply",
                    render_drawing_count_reply(settings.drawing.free_role_count_reply, 1, 8),
                    stream_id,
                    user_id,
                )
                return None
        for role_name in role_names:
            if await asyncio.to_thread(store.get_role, GLOBAL_LIBRARY_SCOPE, role_name) is None:
                await self._send_reply(
                    settings.drawing.missing_role_reply,
                    stream_id,
                    role_name,
                    section=settings.drawing,
                    key="missing_role_reply",
                    user_id=user_id,
                )
                return None
        return role_names

    async def _handle_drawing_submission(self, job: DrawingSubmitJob, stream_id: str) -> bool:
        """提交前校验素材并写入持久队列，不在这里调用绘图 API。"""
        settings = job.settings
        candidate = job.candidate
        store = self._store
        task_store = self._task_store
        guard = self._guard
        if store is None or task_store is None or guard is None:
            raise RuntimeError("绘图任务系统尚未初始化")
        source_user_id = str(job.message["message_info"]["user_info"]["user_id"])
        account_id = str(job.message.get("account_id") or "")
        user_id = source_user_id
        group = job.message["message_info"].get("group_info") or {}
        group_id = str(group.get("group_id") or "")
        is_admin = guard.is_admin(settings, user_id)

        active = next(
            (task for task in await asyncio.to_thread(task_store.list_current, 1000) if task.requester_id == user_id),
            None,
        )
        if active is not None and not is_admin and not job.bot_initiated:
            await self._send_keyed_text(
                settings.drawing,
                "active_task_reply",
                render_task_reply(settings.drawing.active_task_reply, active.id),
                stream_id,
                user_id,
            )
            return False
        group_denied = None
        if not job.bot_initiated:
            group_denied = await asyncio.to_thread(
                guard.check_group_quota, job.command_id, user_id, group_id
            )
        if group_denied:
            await self._send_keyed_text(
                settings.guard_replies,
                "group_quota_exceeded",
                group_denied,
                stream_id,
                user_id,
            )
            return False
        consume_user_quota = not job.bot_initiated and guard.consumes_user_quota(settings, job.command_id, group_id)
        if consume_user_quota:
            denied = await asyncio.to_thread(guard.check_quota, job.command_id, user_id)
            if denied:
                await self._send_keyed_text(self._settings_store.current().guard_replies, "quota_exceeded", denied, stream_id, user_id)
                return False
        queue_config = settings.task_queue
        if queue_config.max_waiting_tasks > 0:
            if await asyncio.to_thread(task_store.count_queued) >= queue_config.max_waiting_tasks:
                if not job.bot_initiated:
                    await self._send_keyed_text(
                        settings.drawing, "queue_full_reply", render_reply(settings.drawing.queue_full_reply, ""), stream_id, user_id
                    )
                return False

        is_free = candidate.kind == "free"
        if is_free:
            role_names = list(candidate.role_names)
            if role_names:
                role_names = await self._drawing_role_names(candidate, settings, stream_id, user_id)
                if role_names is None:
                    return False
            prompt = candidate.free_prompt.strip() or settings.drawing.fallback_prompt.strip() or "发挥创意"
        else:
            role_names = await self._drawing_role_names(candidate, settings, stream_id, user_id)
            if role_names is None:
                return False
        limits = ImageLimits(
            max_image_bytes=settings.library.max_image_mb * 1024**2,
        )
        reference = b""
        references: List[bytes] = []
        if job.reference_images is not None:
            references = job.reference_images
        else:
            try:
                if is_free:
                    references = await MessageImageResolver(self.ctx, limits).resolve_many(job.message, stream_id)
                else:
                    reference = await MessageImageResolver(self.ctx, limits).resolve(job.message, stream_id)
                    references = [reference]
            except MissingImageError:
                if not is_free:
                    if not job.bot_initiated:
                        await self._send_keyed_text(
                            settings.drawing, "missing_reference_reply", render_reply(settings.drawing.missing_reference_reply, ""), stream_id, user_id
                        )
                    return False
            except ImageInputError as error:
                self.ctx.logger.warning("小花绘绘图参考图未通过校验", exc_info=True)
                if not job.bot_initiated:
                    await self._send_keyed_text(
                        settings.replies,
                        self._image_error_key(error),
                        self._image_error_text(settings, error),
                        stream_id,
                        user_id,
                    )
                return False
        if references:
            reference = references[0]

        api_store = self._require_drawing_api_store()
        api = await asyncio.to_thread(
            api_store.resolve,
            "group" if group_id else "private",
            group_id or user_id,
        )
        if api is None:
            api = await asyncio.to_thread(api_store.current)
        if not api.configured:
            if not job.bot_initiated:
                await self._send_keyed_text(
                    settings.drawing, "api_missing_reply", render_reply(settings.drawing.api_missing_reply, ""), stream_id, user_id
                )
            return False
        if not is_free:
            base_prompt = {
                "replace": settings.drawing.replace_prompt,
                "together": settings.drawing.together_prompt,
                "group": settings.drawing.group_prompt,
            }[candidate.kind]
            prompt = base_prompt.strip()
            if (
                candidate.kind in {"together", "group"}
                and settings.drawing.role_mapping_enabled
                and role_names
            ):
                lines = [f"图{index} = {role_name}" for index, role_name in enumerate(role_names, start=2)]
                header = settings.drawing.role_mapping_header.strip()
                if header:
                    lines.insert(0, header)
                prompt = f"{prompt}\n" + "\n".join(lines)
            if candidate.extra_prompt:
                prefix = settings.drawing.extra_prompt_prefix.strip()
                prompt = f"{prompt}\n{prefix}{candidate.extra_prompt}" if prefix else f"{prompt}\n{candidate.extra_prompt}"
        message_id = str(job.message.get("message_id") or "")
        account_id = str(job.message.get("account_id") or "")
        scope = str(job.message.get("scope") or "")
        source_key = ":".join(
            (
                "qq",
                account_id,
                scope,
                "group" if group_id else "private",
                group_id or user_id,
                message_id or uuid.uuid4().hex,
            )
        )
        user_info = job.message.get("message_info", {}).get("user_info", {})
        requester_group_name = str(user_info.get("user_cardname") or "").strip()
        requester_qq_name = str(user_info.get("user_nickname") or "").strip()
        if requester_qq_name == user_id:
            requester_qq_name = ""
        task_size = api.size
        if task_size == "reference":
            size_reference = references[0] if references else b""
            if size_reference:
                task_size = await asyncio.to_thread(
                    OpenAIImageClient().resolve_size, api, size_reference
                )
            else:
                task_size = "auto"
        remaining = -1
        try:
            async with self._task_submit_lock:
                task = await asyncio.to_thread(
                    task_store.create_task,
                    command_id=job.command_id,
                    kind=candidate.kind,
                    requester_id=user_id,
                    requester_group_name="小花" if job.bot_initiated else requester_group_name,
                    requester_qq_name="小花" if job.bot_initiated else requester_qq_name,
                    group_id=group_id,
                    account_id=account_id,
                    scope=scope,
                    source_message_id=message_id,
                    source_key=source_key,
                    role_names=role_names,
                    extra_prompt=candidate.extra_prompt,
                    final_prompt=prompt,
                    reference_image=reference,
                    reference_images=references if is_free else None,
                    api_model=api.model,
                    api_size=task_size,
                    api_profile_id=api.profile_id,
                    max_waiting_tasks=queue_config.max_waiting_tasks,
                    allow_multiple=is_admin or job.bot_initiated,
                )
                if not job.bot_initiated:
                    try:
                        group_window = await asyncio.to_thread(
                            guard.record_group_success, job.command_id, user_id, group_id
                        )
                        if group_window:
                            await asyncio.to_thread(task_store.set_group_quota, task.id, group_window)
                        if consume_user_quota:
                            window = await asyncio.to_thread(guard.record_success, job.command_id, user_id)
                            if window:
                                await asyncio.to_thread(task_store.set_quota, task.id, window)
                        remaining = await asyncio.to_thread(
                            guard.remaining_quota, job.command_id, user_id, group_id
                        )
                    except Exception:
                        self.ctx.logger.exception("小花绘任务次数记录失败：任务 #%s", task.id)
        except ActiveTaskError:
            active = next(
                (
                    item
                    for item in await asyncio.to_thread(task_store.list_current, 1000)
                    if item.requester_id == user_id
                ),
                None,
            )
            await self._send_keyed_text(
                settings.drawing,
                "active_task_reply",
                render_task_reply(settings.drawing.active_task_reply, active.id if active else -1),
                stream_id,
                user_id,
            )
            return False
        except QueueFullError:
            if not job.bot_initiated:
                await self._send_keyed_text(
                    settings.drawing, "queue_full_reply", render_reply(settings.drawing.queue_full_reply, ""), stream_id, user_id
                )
            return False
        except DuplicateTaskError:
            if not job.bot_initiated:
                await self._send_keyed_text(
                    settings.drawing, "duplicate_task_reply", render_reply(settings.drawing.duplicate_task_reply, ""), stream_id, user_id
                )
            return False

        position = 0
        if not job.bot_initiated:
            position = await asyncio.to_thread(task_store.queue_position, task.id)
            await self._send_keyed_text(
                settings.drawing,
                "submitted_reply",
                render_task_reply(settings.drawing.submitted_reply, task.id, position, remaining),
                stream_id,
                user_id,
            )
        self._task_wakeup.set()
        self.ctx.logger.info(
            "小花绘任务已入队：#%s 类型=%s 角色=%s 排队位置=%s",
            task.id,
            DRAWING_KIND_LABELS[candidate.kind],
            "、".join(role_names),
            position,
        )
        return True

    async def _handle_video_submission(self, job: VideoSubmitJob, stream_id: str) -> bool:
        settings = job.settings
        store = self._store
        task_store = self._video_task_store
        api_store = self._video_api_store
        guard = self._guard
        if store is None or task_store is None or api_store is None or guard is None:
            raise RuntimeError("视频任务系统尚未初始化")
        user_id = str(job.message["message_info"]["user_info"]["user_id"])
        group_info = job.message["message_info"].get("group_info") or {}
        group_id = str(group_info.get("group_id") or "") if isinstance(group_info, dict) else ""
        account_id = str(job.message.get("account_id") or "")
        scope = str(job.message.get("scope") or "")
        denied = await asyncio.to_thread(guard.check_quota, job.command_id, user_id)
        if denied:
            await self._send_video_text(denied, stream_id)
            return False
        api = await asyncio.to_thread(
            api_store.resolve, "group" if group_id else "private", group_id or user_id
        )
        if api is None or not api.configured:
            await self._send_video_text(pick_reply(settings.video.api_missing_reply), stream_id)
            return False
        try:
            images, videos = await MessageVideoResolver(
                self.ctx, ImageLimits(max_image_bytes=30 * 1024**2)
            ).resolve(job.message, stream_id)
            if job.reference_images is not None:
                images = [VideoAsset("image", data, 0.0, ".png") for data in job.reference_images]
            if job.reference_videos is not None:
                videos = [VideoAsset("video", data, 0.0, ".mp4") for data in job.reference_videos]
            animated_images: List[VideoAsset] = []
            still_images: List[VideoAsset] = []
            for asset in images:
                if asset.is_gif and asset.duration_seconds > 0:
                    converted = await asyncio.to_thread(
                        gif_to_mp4, asset.data, asset.width, asset.height
                    )
                    animated_images.append(
                        VideoAsset(
                            "video", converted, asset.duration_seconds, ".mp4",
                            asset.width, asset.height, asset.fps,
                        )
                    )
                else:
                    still_images.append(asset)
            images = still_images
            videos.extend(animated_images)
            role_images: List[bytes] = []
            for role_name in job.candidate.role_names:
                image = await asyncio.to_thread(store.get, GLOBAL_LIBRARY_SCOPE, role_name)
                if image is None:
                    await self._send_video_text(
                        pick_reply(settings.video.role_missing_reply).format(角色名=role_name), stream_id
                    )
                    return False
                role_images.append(image)
        except (VideoMediaError, ImageInputError) as error:
            await self._send_video_text(str(error), stream_id)
            return False
        max_images = min(settings.video.max_images, api.max_images)
        if len(images) + len(role_images) > max_images:
            await self._send_video_text(
                pick_reply(settings.video.image_limit_reply).format(数量=max_images), stream_id
            )
            return False
        if not images and not videos and job.candidate.seconds is None:
            await self._send_video_text(pick_reply(settings.video.missing_assets_reply), stream_id)
            return False
        seconds = job.candidate.seconds
        if seconds is None:
            first_duration = next((asset.duration_seconds for asset in [*videos, *images] if asset.duration_seconds > 0), 0.0)
            seconds = first_duration or settings.video.default_seconds
        seconds = min(max(float(seconds), api.min_seconds), api.max_seconds)
        primary = next((asset for asset in [*videos, *images] if asset.width > 0), None)
        aspect_ratio = resolve_aspect_ratio(
            api.model,
            api.aspect_ratio,
            primary.width if primary is not None else 0,
            primary.height if primary is not None else 0,
        )
        prompt = job.candidate.prompt.strip()
        if not prompt:
            await self._send_video_text(pick_reply(settings.video.missing_assets_reply), stream_id)
            return False
        source_key = ":".join(
            ("qq-video", account_id, scope, "group" if group_id else "private", group_id or user_id,
             str(job.message.get("message_id") or uuid.uuid4().hex))
        )
        user_info = job.message["message_info"].get("user_info") or {}
        requester_group_name = str(user_info.get("user_cardname") or "").strip()
        requester_qq_name = str(user_info.get("user_nickname") or "").strip()
        queue = settings.video_queue
        if queue.max_waiting_tasks > 0:
            if await asyncio.to_thread(task_store.count_queued) >= queue.max_waiting_tasks:
                await self._send_video_text(pick_reply(settings.video.queue_full_reply), stream_id)
                return False
        all_images = [asset.data for asset in images] + role_images
        source_gif_asset = animated_images[0] if animated_images else None
        try:
            task = await asyncio.to_thread(
                task_store.create,
                command_id=job.command_id, mode="generate", requester_id=user_id,
                requester_group_name=requester_group_name, requester_qq_name=requester_qq_name, group_id=group_id,
                account_id=account_id, scope=scope,
                source_message_id=str(job.message.get("message_id") or ""), source_key=source_key,
                prompt=prompt, final_prompt=prompt, role_names=list(job.candidate.role_names),
                api_profile_id=api.profile_id, api_model=api.model, resolution=api.resolution,
                aspect_ratio=aspect_ratio, seconds=seconds, images=all_images,
                videos=[asset.data for asset in videos], source_gif=bool(source_gif_asset),
                source_gif_width=source_gif_asset.width if source_gif_asset else 0,
                source_gif_height=source_gif_asset.height if source_gif_asset else 0,
                source_gif_duration_ms=(
                    int(round(source_gif_asset.duration_seconds * 1000)) if source_gif_asset else 0
                ),
                source_gif_fps=source_gif_asset.fps if source_gif_asset else 0,
                max_waiting=queue.max_waiting_tasks,
            )
        except VideoQueueFullError:
            await self._send_video_text(pick_reply(settings.video.queue_full_reply), stream_id)
            return False
        except VideoActiveTaskError:
            await self._send_video_text(pick_reply(settings.video.active_task_reply), stream_id)
            return False
        except VideoTaskError as error:
            await self._send_video_text(str(error), stream_id)
            return False
        window = await asyncio.to_thread(guard.record_success, job.command_id, user_id)
        task = await asyncio.to_thread(task_store.get, task.id)
        if window:
            with task_store._connection() as connection, connection:
                connection.execute("UPDATE video_tasks SET quota_counted=1,group_quota_window_start=? WHERE id=?", (window, task.id))
        else:
            with task_store._connection() as connection, connection:
                connection.execute("UPDATE video_tasks SET quota_counted=1 WHERE id=?", (task.id,))
        remaining = await asyncio.to_thread(guard.remaining_quota, job.command_id, user_id, group_id)
        await self._send_video_text(
            render_task_reply(settings.video.submitted_reply, task.id, 0, remaining), stream_id
        )
        self._video_wakeup.set()
        return True

    async def _send_video_text(self, text: str, stream_id: str) -> None:
        if text and not await self.ctx.send.text(text, stream_id, storage_message=True):
            raise ReplyDeliveryError("视频提示发送失败")

    async def _run_video_scheduler(self) -> None:
        while True:
            try:
                settings = self._settings_store.current() if self._settings_store is not None else None
                store = self._video_task_store
                if settings is None or store is None:
                    await asyncio.sleep(2)
                    continue
                config = settings.video_queue
                if len(self._video_running) < config.max_concurrent_tasks:
                    remaining = config.task_interval_seconds - (time.monotonic() - self._last_video_finished_at)
                    if remaining > 0:
                        await asyncio.sleep(remaining)
                    task = await asyncio.to_thread(store.claim_next)
                    if task is not None:
                        running = asyncio.create_task(self._process_video_task(task))
                        self._video_running.add(running)
                        running.add_done_callback(self._video_running.discard)
                        continue
                try:
                    await asyncio.wait_for(self._video_wakeup.wait(), timeout=config.poll_interval_seconds)
                    self._video_wakeup.clear()
                except asyncio.TimeoutError:
                    pass
            except asyncio.CancelledError:
                raise
            except Exception:
                self.ctx.logger.exception("视频任务调度失败")
                await asyncio.sleep(5)

    async def _run_video_maintenance(self) -> None:
        while True:
            try:
                await asyncio.sleep(3600)
                settings = self._settings_store.current() if self._settings_store is not None else None
                store = self._video_task_store
                if settings is not None and store is not None and settings.video_queue.output_retention_days > 0:
                    removed = await asyncio.to_thread(store.purge_outputs, settings.video_queue.output_retention_days)
                    if removed:
                        self.ctx.logger.info("清理了 %s 个过期视频任务产物", removed)
            except asyncio.CancelledError:
                raise
            except Exception:
                self.ctx.logger.exception("视频任务维护失败")

    async def _process_video_task(self, task: VideoTaskRecord) -> None:
        settings = self._settings_store.current() if self._settings_store is not None else None
        timeout = settings.video_queue.task_timeout_seconds if settings is not None else 1800
        try:
            await asyncio.wait_for(self._execute_video_task(task), timeout=timeout)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            self.ctx.logger.exception("视频任务 #%s 失败", task.id)
            await self._fail_video_task(task, str(error))
        finally:
            self._last_video_finished_at = time.monotonic()

    async def _execute_video_task(self, task: VideoTaskRecord) -> None:
        store = self._video_task_store
        if store is None:
            raise RuntimeError("视频任务存储尚未初始化")
        message = self._video_task_message(task)
        stream_id = await self._open_chat(message)
        api_store = self._video_api_store
        if api_store is None:
            raise VideoApiError("视频 API 设置尚未初始化")
        api = await asyncio.to_thread(api_store.get, task.api_profile_id) if task.api_profile_id else await asyncio.to_thread(api_store.current)
        if api is None:
            raise VideoApiError("视频 API 配置不存在")
        images = [Path(path).read_bytes() for path in task.reference_paths[: task.image_count]]
        videos = [Path(path).read_bytes() for path in task.reference_paths[task.image_count :]]
        aspect_ratio = task.aspect_ratio
        if not aspect_ratio or aspect_ratio.lower() == "auto":
            width = height = 0
            if videos:
                width, height = _mp4_dimensions(videos[0])
            elif images:
                try:
                    with Image.open(io.BytesIO(images[0])) as image:
                        width, height = image.size
                except (UnidentifiedImageError, OSError):
                    width = height = 0
            aspect_ratio = resolve_aspect_ratio(task.api_model, "Auto", width, height)
            await asyncio.to_thread(store.set_aspect_ratio, task.id, aspect_ratio)
        client = VideoClient(
            replace(
                api,
                model=task.api_model or api.model,
                resolution=task.resolution or api.resolution,
                aspect_ratio=aspect_ratio,
            )
        )
        async_id = task.api_async_task_id
        if not async_id:
            await asyncio.to_thread(store.set_stage, task.id, "submitting")
            async_id = await asyncio.to_thread(client.submit, task.final_prompt, task.seconds, images=images, videos=videos)
            await asyncio.to_thread(store.set_async, task.id, async_id, "queued")
        await asyncio.to_thread(store.set_stage, task.id, "polling")
        deadline = time.monotonic() + api.timeout_seconds
        poll_failures = 0
        while True:
            try:
                response = await asyncio.to_thread(client.poll, async_id)
            except VideoApiError as error:
                message = str(error)
                retryable = any(
                    marker in message
                    for marker in ("429", "500", "502", "503", "504", "超时", "timed out", "连接失败")
                )
                if not retryable or poll_failures >= 4:
                    raise
                poll_failures += 1
                self.ctx.logger.warning(
                    "视频任务 #%s 轮询失败，%s 秒后重试（%s/5）：%s",
                    task.id,
                    poll_failures * 5,
                    poll_failures,
                    message,
                )
                await asyncio.sleep(poll_failures * 5)
                continue
            poll_failures = 0
            status = str(response.get("status") or "").lower()
            await asyncio.to_thread(store.note_poll, task.id, response, status)
            if status == "completed":
                await asyncio.to_thread(store.set_stage, task.id, "downloading")
                data = await asyncio.to_thread(client.download, async_id)
                output_dir = self.ctx.paths.data_dir / "videos" / datetime.now().strftime("%Y-%m-%d")
                output_dir.mkdir(parents=True, exist_ok=True)
                output_path = output_dir / f"{time.strftime('%H%M%S')}-{task.id}.mp4"
                output_path.write_bytes(data)
                duration_seconds = probe_video_duration(data)
                finished = await asyncio.to_thread(
                    store.succeed,
                    task.id,
                    str(output_path),
                    "",
                    {
                        "content_type": "video/mp4",
                        "size": len(data),
                        "duration_ms": int(round(duration_seconds * 1000)),
                    },
                    response,
                )
                try:
                    await self._send_video_completion(finished, stream_id, data)
                except Exception:
                    self.ctx.logger.exception("视频任务 #%s 结果发送失败，文件已保存", task.id)
                return
            if status == "failed":
                raise VideoApiError(str(response.get("error") or "视频生成失败"))
            if time.monotonic() > deadline:
                raise VideoApiError("视频任务轮询超时")
            await asyncio.sleep(api.poll_interval_seconds)

    async def _fail_video_task(self, task: VideoTaskRecord, error: str) -> None:
        store = self._video_task_store
        if store is None:
            return
        try:
            record = await asyncio.to_thread(store.fail, task.id, error)
        except Exception:
            return
        if record.quota_counted and not record.quota_refunded and self._guard is not None:
            try:
                await asyncio.to_thread(
                    self._guard.refund_task, record.id, record.command_id, record.requester_id, record.group_quota_window_start
                )
                with store._connection() as connection, connection:
                    connection.execute("UPDATE video_tasks SET quota_refunded=1 WHERE id=?", (record.id,))
            except Exception:
                self.ctx.logger.exception("视频任务 #%s 退还次数失败", task.id)
        settings = self._settings_store.current() if self._settings_store is not None else None
        if settings is not None:
            try:
                await self._send_video_text(
                    render_task_fail_reply(settings.video.task_failed_reply, record.id, error), await self._open_chat(self._video_task_message(record))
                )
            except Exception:
                self.ctx.logger.exception("视频任务失败提示发送失败")

    async def _send_video_completion(self, task: VideoTaskRecord, stream_id: str, data: bytes) -> None:
        settings = self._settings_store.current() if self._settings_store is not None else None
        if settings is not None:
            duration_ms = int(task.output_meta.get("duration_ms") or 0)
            gif_output = task.source_gif and (
                settings is None or settings.video.gif_output_enabled
            )
            gif_duration_ms = task.source_gif_duration_ms if gif_output else 0
            displayed_duration_ms = min(duration_ms, gif_duration_ms) if gif_duration_ms > 0 else duration_ms
            elapsed_seconds = (
                int(task.duration_ms / 1000)
                if task.duration_ms > 0
                else (max(0, task.finished_at - task.started_at) if task.started_at else 0)
            )
            text = render_task_reply(
                settings.video.completion_reply,
                task.id,
                elapsed_seconds=elapsed_seconds,
                model_name=task.api_model,
                video_duration_seconds=displayed_duration_ms / 1000 if displayed_duration_ms > 0 else None,
            )
            await self._send_video_text(text, stream_id)
        if task.source_gif and (settings is None or settings.video.gif_output_enabled):
            gif_fps = (
                task.source_gif_fps
                if settings is None or settings.video.gif_use_source_fps
                else 12
            )
            gif_width = (
                task.source_gif_width
                if settings is None or settings.video.gif_use_source_resolution
                else 0
            )
            gif_height = (
                task.source_gif_height
                if settings is None or settings.video.gif_use_source_resolution
                else 0
            )
            try:
                gif = await asyncio.to_thread(
                    mp4_to_gif,
                    data,
                    gif_fps or 12,
                    gif_width,
                    gif_height,
                    task.source_gif_duration_ms / 1000 if task.source_gif_duration_ms > 0 else 0,
                )
                if await self.ctx.send.image(
                    base64.b64encode(gif).decode("ascii"), stream_id, storage_message=False
                ):
                    return
            except Exception:
                self.ctx.logger.exception("GIF 输出转换或发送失败，回退到视频发送")
        encoded = base64.b64encode(data).decode("ascii")
        try:
            sent = await self.ctx.send.custom(
                "video",
                {"binary_data_base64": encoded, "name": f"video-{task.id}.mp4"},
                stream_id,
                storage_message=False,
            )
        except Exception:
            sent = False
        if not sent:
            try:
                sent = await self.ctx.send.custom(
                    "file",
                    {"file": f"base64://{encoded}", "name": f"video-{task.id}.mp4"},
                    stream_id,
                    storage_message=False,
                )
            except Exception:
                sent = False
        if not sent:
            raise ReplyDeliveryError("视频发送失败")

    def _video_task_message(self, task: VideoTaskRecord) -> Dict[str, Any]:
        user_info = {"user_id": task.requester_id, "user_nickname": task.requester_qq_name}
        info: Dict[str, Any] = {"user_info": user_info}
        if task.group_id:
            info["group_info"] = {"group_id": task.group_id, "group_name": task.requester_group_name}
        return {
            "platform": "qq", "account_id": task.account_id, "scope": task.scope,
            "session_id": "", "message_id": task.source_message_id, "message_info": info,
            "raw_message": [], "message": [],
        }


    async def _run_task_scheduler(self) -> None:
        """按配置并发数领取持久队列中的任务；配置可热更新。"""
        while True:
            try:
                settings = self._settings_store.current() if self._settings_store is not None else None
                task_store = self._task_store
                if settings is None or task_store is None:
                    await asyncio.sleep(2)
                    continue
                config = settings.task_queue
                if not config.queue_paused and len(self._task_running) < config.max_concurrent_tasks:
                    remaining = config.task_interval_seconds - (time.monotonic() - self._last_task_finished_at)
                    if remaining > 0:
                        await asyncio.sleep(remaining)
                    async with self._task_submit_lock:
                        task = await asyncio.to_thread(task_store.claim_next)
                    if task is not None:
                        worker = asyncio.create_task(
                            self._process_drawing_task(task), name=f"little-flower-draw.task-{task.id}"
                        )
                        self._task_running.add(worker)
                        worker.add_done_callback(self._task_running.discard)
                        continue
                try:
                    await asyncio.wait_for(self._task_wakeup.wait(), timeout=max(1, config.poll_interval_seconds))
                except asyncio.TimeoutError:
                    pass
                self._task_wakeup.clear()
            except asyncio.CancelledError:
                raise
            except Exception:
                self.ctx.logger.exception("小花绘任务调度器异常")
                await asyncio.sleep(2)

    async def _run_task_maintenance(self) -> None:
        """按配置定期清理历史记录和过期输出图。"""
        while True:
            try:
                settings = self._settings_store.current() if self._settings_store is not None else None
                store = self._task_store
                if settings is not None and store is not None:
                    config = settings.task_queue
                    if config.history_retention_days > 0:
                        removed = await asyncio.to_thread(store.purge_history, config.history_retention_days)
                        if removed:
                            self.ctx.logger.info("小花绘清理了 %s 个过期历史任务", removed)
                    if config.output_retention_days > 0:
                        removed = await asyncio.to_thread(store.purge_images, config.output_retention_days)
                        if removed:
                            self.ctx.logger.info("小花绘清理了 %s 个过期任务图片", removed)
            except asyncio.CancelledError:
                raise
            except Exception:
                self.ctx.logger.exception("小花绘任务历史清理失败")
            await asyncio.sleep(3600)

    async def _process_drawing_task(self, task: TaskRecord) -> None:
        settings = self._settings_store.current() if self._settings_store is not None else None
        timeout = settings.task_queue.task_timeout_seconds if settings is not None else 600
        if task.api_profile_id and self._drawing_api_store is not None:
            api = await asyncio.to_thread(self._drawing_api_store.get, task.api_profile_id)
            if api is not None and (task.api_async_task_id or api.async_tasks):
                timeout = max(timeout, api.async_timeout_seconds)
        elif task.api_async_task_id:
            timeout = max(timeout, 1800)
        task_store = self._task_store
        retry_count = 0
        try:
            while True:
                try:
                    await asyncio.wait_for(self._execute_drawing_task(task), timeout=timeout)
                    return
                except DrawingApiError as error:
                    self.ctx.logger.warning("小花绘任务 #%s API 调用失败：%s", task.id, error)
                    if error.status_code == 502 and retry_count < API_502_RETRY_LIMIT:
                        retry_count += 1
                        self.ctx.logger.info(
                            "小花绘任务 #%s 遇到上游 502，自动重试 %s/%s",
                            task.id,
                            retry_count,
                            API_502_RETRY_LIMIT,
                        )
                        if task_store is not None:
                            await asyncio.to_thread(task_store.note_attempt, task.id)
                            await asyncio.to_thread(task_store.set_stage, task.id, "retrying")
                        await asyncio.sleep(API_502_RETRY_DELAY)
                        continue
                    if error.content_rejected or error.status_code in {400, 451}:
                        await self._fail_task(task, str(error), reply_key="image_rejected_reply")
                    else:
                        await self._fail_task(task, str(error))
                    return
                except asyncio.TimeoutError:
                    await self._fail_task(task, "任务执行超时")
                    return
                except asyncio.CancelledError:
                    raise
                except Exception as error:
                    self.ctx.logger.exception("小花绘任务 #%s 执行失败", task.id)
                    await self._fail_task(task, str(error))
                    return
        finally:
            self._last_task_finished_at = time.monotonic()

    def _task_message(self, task: TaskRecord) -> Dict[str, Any]:
        info: Dict[str, Any] = {"user_info": {"user_id": task.requester_id, "user_nickname": ""}}
        if task.group_id:
            info["group_info"] = {"group_id": task.group_id, "group_name": ""}
        return {
            "platform": "qq",
            "account_id": task.account_id,
            "scope": task.scope,
            "message_id": task.source_message_id,
            "message_info": info,
        }

    async def _execute_drawing_task(self, task: TaskRecord) -> None:
        store = self._store
        task_store = self._task_store
        if store is None or task_store is None:
            raise RuntimeError("绘图任务系统尚未初始化")
        message = self._task_message(task)
        stream_id = await self._open_chat(message)
        await asyncio.to_thread(task_store.set_stage, task.id, "preparing")
        try:
            reference_paths = task.reference_paths or ([task.reference_path] if task.reference_path else [])
            references = [
                await asyncio.to_thread(Path(path).read_bytes) for path in reference_paths
            ]
        except OSError as error:
            raise DrawingApiError("任务参考图已丢失") from error
        role_images: List[bytes] = []
        for role_name in task.role_names:
            image = await asyncio.to_thread(store.get, GLOBAL_LIBRARY_SCOPE, role_name)
            if image is None:
                raise DrawingApiError(f"角色「{role_name}」已不存在")
            role_images.append(image)
        api_store = self._require_drawing_api_store()
        if task.api_profile_id:
            api = await asyncio.to_thread(api_store.get, task.api_profile_id)
            if api is None:
                raise DrawingApiError("任务使用的绘图 API 配置已删除")
        else:
            api = await asyncio.to_thread(api_store.current)
        if not api.configured:
            raise DrawingApiError("绘图 API 尚未配置")
        run_config = api.model_copy(
            update={
                "model": task.api_model,
                "size": task.api_size,
                "provider": api.effective_provider,
            }
        )
        if task.kind == "free" and not references and not role_images:
            request_images: List[bytes] = []
        elif task.kind == "free":
            request_images = [*references, *role_images]
        else:
            if not references:
                raise DrawingApiError("任务参考图已丢失")
            request_images = [references[0], *role_images]
        if run_config.async_tasks or task.api_async_task_id:
            if run_config.provider != "openai":
                raise DrawingApiError("异步任务仅支持 OpenAI 兼容图片接口")
            request_endpoint = run_config.async_tasks_endpoint
            request_content_type = "multipart/form-data" if request_images else "application/json"
        elif run_config.provider == "google":
            request_endpoint = run_config.google_endpoint
            request_content_type = "application/json"
        elif not request_images:
            request_endpoint = run_config.generation_endpoint
            request_content_type = "application/json"
        else:
            request_endpoint = run_config.endpoint
            request_content_type = "multipart/form-data"
        image_info = []
        for index, image in enumerate(request_images, start=1):
            try:
                with Image.open(io.BytesIO(image)) as opened:
                    image_format = (opened.format or "").upper()
            except (UnidentifiedImageError, OSError):
                image_format = ""
            extension = {"PNG": "png", "JPEG": "jpg", "WEBP": "webp"}.get(image_format, "png")
            content_type = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}[extension]
            image_info.append(
                {
                    "field": "inline_data" if run_config.provider == "google" else (
                        "image[]" if request_content_type == "multipart/form-data" else ""
                    ),
                    "filename": f"image{index}.{extension}",
                    "content_type": content_type,
                    "bytes": len(image),
                }
            )
        request_info = {
            "method": "POST",
            "url": request_endpoint,
            "provider": run_config.provider,
            "mode": "async" if (run_config.async_tasks or task.api_async_task_id) else "sync",
            "async_task_id": task.api_async_task_id,
            "content_type": request_content_type,
            "model": task.api_model,
            "size": task.api_size,
            "quality": run_config.quality,
            "complexity": run_config.complexity,
            "aspect_ratio": run_config.aspect_ratio,
            "image_size": run_config.image_size,
            "response_format": run_config.effective_response_format,
            "output_format": "png",
            "n": 1,
            "timeout_seconds": run_config.timeout_seconds,
            "profile_id": api.profile_id,
            "profile_name": api.name,
            "prompt_chars": len(task.final_prompt),
            "image_count": len(request_images),
            "images": image_info,
        }
        if run_config.provider == "google":
            request_info["response_modalities"] = ["TEXT", "IMAGE"]
            request_info["aspect_ratio"] = run_config.google_aspect_ratio
            request_info["image_size"] = run_config.google_image_size
        try:
            await asyncio.to_thread(task_store.set_api_request, task.id, request_info)
        except Exception:
            self.ctx.logger.exception("小花绘任务 #%s 记录 API 请求信息失败", task.id)
        await asyncio.to_thread(task_store.set_stage, task.id, "calling_api")
        try:
            if run_config.async_tasks or task.api_async_task_id:
                result = await self._execute_async_generation(
                    task, run_config, request_images, request_info
                )
            elif run_config.provider == "google":
                result = await asyncio.to_thread(
                    OpenAIImageClient().generate_google,
                    run_config,
                    task.final_prompt,
                    request_images,
                )
            elif not request_images:
                result = await asyncio.to_thread(
                    OpenAIImageClient().generate_text, run_config, task.final_prompt
                )
            else:
                result = await asyncio.to_thread(
                    OpenAIImageClient().generate,
                    run_config,
                    task.final_prompt,
                    request_images,
                )
        except DrawingApiError as error:
            try:
                await asyncio.to_thread(
                    task_store.append_api_attempt,
                    task.id,
                    {
                        "at": int(time.time()),
                        "status": "failed",
                        "status_code": error.status_code,
                        "request": request_info,
                        "response": error.response,
                        "error": str(error),
                    },
                )
            except Exception:
                self.ctx.logger.exception("小花绘任务 #%s 记录失败 API 响应失败", task.id)
            raise
        try:
            await asyncio.to_thread(
                task_store.append_api_attempt,
                task.id,
                {
                    "at": int(time.time()),
                    "status": "succeeded",
                    "status_code": 200,
                    "request": request_info,
                    "response": result.response,
                    "error": "",
                },
            )
        except Exception:
            self.ctx.logger.exception("小花绘任务 #%s 记录成功 API 响应失败", task.id)
        await asyncio.to_thread(task_store.set_stage, task.id, "saving")
        path = await asyncio.to_thread(
            self._save_drawing_image,
            result.image,
            task.kind,
            self.ctx.paths.data_dir / "drawings",
        )
        await asyncio.to_thread(task_store.succeed, task.id, str(path), result.response)
        try:
            await self._send_completion(task, stream_id, result.image)
        except Exception:
            self.ctx.logger.exception("小花绘任务 #%s 结果发送失败，可在任务历史查看", task.id)
        self.ctx.logger.info(
            "小花绘任务 #%s 完成：类型=%s 角色=%s 输出=%s",
            task.id,
            DRAWING_KIND_LABELS[task.kind],
            "、".join(task.role_names),
            path,
        )

    async def _execute_async_generation(
        self,
        task: TaskRecord,
        config: DrawingApiConfig,
        images: List[bytes],
        request_info: Dict[str, Any],
    ) -> DrawingResult:
        """提交或恢复异步任务，轮询到完成并下载结果。"""
        task_store = self._task_store
        if task_store is None:
            raise RuntimeError("绘图任务存储尚未初始化")
        client = OpenAIImageClient()
        latest = await asyncio.to_thread(task_store.get, task.id)
        async_task_id = latest.api_async_task_id if latest is not None else task.api_async_task_id
        if not async_task_id:
            await asyncio.to_thread(task_store.set_stage, task.id, "submitting_api")
            submitted = await asyncio.to_thread(
                client.submit_async_task, config, task.final_prompt, images
            )
            async_task_id = str(submitted["id"])
            status = str(submitted.get("status") or "queued")
            await asyncio.to_thread(
                task_store.set_async_task, task.id, async_task_id, status
            )
            request_info["async_task_id"] = async_task_id
            try:
                await asyncio.to_thread(task_store.set_api_request, task.id, request_info)
            except Exception:
                self.ctx.logger.exception("小花绘任务 #%s 记录异步任务 ID 失败", task.id)
        else:
            await asyncio.to_thread(task_store.set_stage, task.id, "recovering_api")

        deadline = time.monotonic() + config.async_timeout_seconds
        last_status = ""
        while time.monotonic() < deadline:
            await asyncio.to_thread(task_store.set_stage, task.id, "polling_api")
            payload = await asyncio.to_thread(client.get_async_task, config, async_task_id)
            status = str(payload.get("status") or "")
            if status and status != last_status:
                last_status = status
                await asyncio.to_thread(task_store.set_async_status, task.id, status)
            if status == "completed":
                result = await asyncio.to_thread(client.download_async_result, config, payload)
                await asyncio.to_thread(task_store.set_async_status, task.id, "completed")
                return DrawingResult(
                    image=result.image,
                    prompt=task.final_prompt,
                    response=result.response,
                )
            if status == "failed":
                error = payload.get("error") if isinstance(payload.get("error"), dict) else {}
                message = str(error.get("message") or "异步图片任务失败")
                code = str(error.get("code") or "")
                raise DrawingApiError(
                    f"异步图片任务失败: {message}",
                    status_code=int(payload.get("status_code") or 500),
                    response=payload,
                    content_rejected=_is_content_rejection(f"{code} {message}"),
                )
            await asyncio.sleep(2.5)
        raise DrawingApiError(
            f"异步任务 {async_task_id} 等待超时，最后状态：{last_status or '未知'}"
        )

    async def _send_completion(self, task: TaskRecord, stream_id: str, image: bytes) -> None:
        """发送任务结果；模型主动发起的任务只发送结果图片并唤醒聊天循环。"""
        if task.requester_group_name == "小花" or (
            task.account_id and task.requester_id == task.account_id
        ):
            if not await self.ctx.send.image(
                base64.b64encode(image).decode("ascii"), stream_id, storage_message=False
            ):
                raise ReplyDeliveryError("绘图结果图片发送失败")
            if task.requester_group_name == "小花":
                await self._wake_after_tool_image(task, stream_id, image)
            return
        settings = self._settings_store.current() if self._settings_store is not None else None
        template = (
            pick_reply(settings.drawing.completion_reply)
            if settings is not None
            else "任务 #{任务ID} 画好啦喵～（{模型名字}）"
        )
        remaining = -1
        if self._guard is not None:
            try:
                remaining = await asyncio.to_thread(
                    self._guard.remaining_quota, task.command_id, task.requester_id, task.group_id
                )
            except Exception:
                self.ctx.logger.exception("读取任务 #%s 剩余次数失败", task.id)
        text = render_task_reply(
            template,
            task.id,
            0,
            remaining,
            max(0, int(time.time() - task.started_at)) if task.started_at else 0,
            model_name=task.api_model,
        )
        if "{任务ID}" not in template:
            text = f"任务 #{task.id} {text}"
        segments = []
        if settings is not None and self._reply_uses_at(settings.drawing, "completion_reply") and task.group_id:
            segments.append({"type": "at", "data": {"target_user_id": task.requester_id}})
        segments.append({"type": "text", "data": text})
        if len(segments) > 1:
            if not await self.ctx.send.hybrid(segments, stream_id, storage_message=True):
                raise ReplyDeliveryError("绘图结果回复发送失败")
        elif not await self.ctx.send.text(text, stream_id, storage_message=True):
            raise ReplyDeliveryError("绘图结果回复发送失败")
        if not await self.ctx.send.image(
            base64.b64encode(image).decode("ascii"), stream_id, storage_message=False
        ):
            raise ReplyDeliveryError("绘图结果图片发送失败")

    async def _wake_after_tool_image(self, task: TaskRecord, stream_id: str, image: bytes) -> None:
        """把工具生成的图片加入 Maisaka 上下文，并主动开启一轮自然回复。"""
        try:
            appended = await self.ctx.maisaka.context.append(
                stream_id,
                [{"type": "image", "content": base64.b64encode(image).decode("ascii")}],
                visible_text="小花绘已生成并发送图片",
                source_kind="little_flower_draw",
            )
            if isinstance(appended, dict) and appended.get("success") is False:
                self.ctx.logger.warning(
                    "小花绘任务 #%s 图片加入上下文失败：%s",
                    task.id,
                    appended.get("error") or appended,
                )
            triggered = await self.ctx.maisaka.proactive.trigger(
                stream_id,
                "图片已经生成并发送，请结合图片自然回应；不要重复固定的任务完成提示。",
                reason=f"little_flower_draw_task_{task.id}",
            )
            if isinstance(triggered, dict) and triggered.get("success") is False:
                self.ctx.logger.warning(
                    "小花绘任务 #%s 唤醒聊天循环失败：%s",
                    task.id,
                    triggered.get("error") or triggered,
                )
        except Exception:
            self.ctx.logger.exception("小花绘任务 #%s 唤醒聊天循环失败", task.id)

    async def _refund_task(self, task: TaskRecord) -> None:
        if (not task.quota_counted and task.group_quota_window_start <= 0) or task.quota_refunded:
            return
        guard = self._guard
        task_store = self._task_store
        if guard is None or task_store is None:
            return
        try:
            if task.quota_counted:
                await asyncio.to_thread(
                    guard.refund_task, task.id, task.command_id, task.requester_id, task.quota_window_start
                )
            if task.group_quota_window_start > 0:
                await asyncio.to_thread(
                    guard.refund_group_task,
                    task.id,
                    task.command_id,
                    task.group_id,
                    task.group_quota_window_start,
                )
            await asyncio.to_thread(task_store.mark_refunded, task.id)
        except Exception:
            self.ctx.logger.exception("小花绘任务 #%s 退还次数失败", task.id)

    async def _fail_task(
        self, task: TaskRecord, error: str, notify: bool = True, reply_key: str = "task_failed_reply"
    ) -> None:
        task_store = self._task_store
        if task_store is None:
            return
        current = await asyncio.to_thread(task_store.get, task.id)
        if current is None or current.status not in {"queued", "running"}:
            return
        record = await asyncio.to_thread(task_store.fail, task.id, error)
        await self._refund_task(record)
        if notify and record.requester_id != record.account_id:
            try:
                stream_id = await self._open_chat(self._task_message(record))
                settings = self._settings_store.current()
                if reply_key == "image_rejected_reply":
                    text = render_task_reply(settings.drawing.image_rejected_reply, record.id)
                else:
                    text = render_task_fail_reply(
                        settings.drawing.task_failed_reply, record.id, error[:800]
                    )
                await self._send_keyed_text(
                    settings.drawing,
                    reply_key,
                    text,
                    stream_id,
                    record.requester_id,
                )
            except Exception:
                self.ctx.logger.exception("小花绘任务 #%s 失败提示未能送达", record.id)

    @staticmethod
    def _save_drawing_image(image: bytes, kind: str, root: Optional[Path] = None) -> Path:
        root = (root or (Path(__file__).resolve().parent / "drawings")).resolve()
        now = datetime.now()
        directory = root / now.strftime("%Y-%m-%d")
        directory.mkdir(parents=True, exist_ok=True)
        try:
            with Image.open(io.BytesIO(image)) as source:
                suffix = {"JPEG": "jpg", "WEBP": "webp", "PNG": "png"}.get((source.format or "PNG").upper(), "png")
        except (UnidentifiedImageError, OSError) as error:
            raise RuntimeError("绘图结果不是有效图片") from error
        path = (directory / f"{now:%H%M%S-%f}-{kind}.{suffix}").resolve()
        if not path.is_relative_to(root):
            raise RuntimeError("绘图结果保存路径越界")
        path.write_bytes(image)
        return path

    async def _handle_job(self, job: LibraryJob, stream_id: str) -> bool:
        """执行一次角色库请求，返回是否真正成功；失败或未找到不消耗次数。"""
        settings = job.settings
        role_name = job.request.role_name
        user_id = str(job.message["message_info"]["user_info"]["user_id"])
        store = self._store
        if store is None:
            raise RuntimeError("角色库尚未初始化")
        if job.request.action == "help":
            sections = (
                (
                    "角色库",
                    (
                        ("登记角色", settings.keywords.register_templates),
                        ("查看角色", settings.keywords.view_templates),
                        ("角色列表", settings.keywords.list_templates),
                        ("排行榜", settings.keywords.ranking_templates),
                        ("烧鸡排行榜", settings.keywords.violation_ranking_templates),
                    ),
                ),
                (
                    "绘图",
                    (
                        ("单角色替换", settings.drawing.replace_templates),
                        ("双角色替换", settings.drawing.together_templates),
                        ("多人替换", settings.drawing.group_templates),
                        ("自由绘画", settings.drawing.free_templates),
                    ),
                ),
                ("帮助", (("帮助", settings.keywords.help_templates),)),
            )
            image = await asyncio.to_thread(
                render_help_image,
                pick_reply(settings.replies.help_title),
                sections,
                pick_reply(settings.replies.help_footer),
                "模板开头的 @ 表示要先 @ 小花；更多别名可在插件设置里查看。",
            )
            await self._send_help_image(settings.replies, image, stream_id, user_id)
            return True
        if job.request.action == "ranking":
            counts = await asyncio.to_thread(self._require_task_store().role_draw_counts)
            known_roles = set(await asyncio.to_thread(store.list_names, GLOBAL_LIBRARY_SCOPE))
            counts = [(name, count) for name, count in counts if name in known_roles]
            total = sum(count for _, count in counts)
            image = await asyncio.to_thread(
                render_ranking_image,
                "小猪排行榜",
                counts,
                f"共 {len(counts)} 个角色 · {total} 次成功绘图",
                "失败、取消和自由绘画不计入。",
            )
            await self._send_image_only(image, stream_id, "排行榜")
            return True
        if job.request.action == "violation_ranking":
            counts = await asyncio.to_thread(self._require_task_store().role_violation_counts)
            known_roles = set(await asyncio.to_thread(store.list_names, GLOBAL_LIBRARY_SCOPE))
            counts = [(name, count) for name, count in counts if name in known_roles]
            total = sum(count for _, count in counts)
            image = await asyncio.to_thread(
                render_ranking_image,
                "烧鸡排行榜",
                counts,
                f"共 {len(counts)} 个角色 · {total} 次不合规",
                "仅统计图片或提示词不合规的历史任务，角色库中已不存在的角色不计入。",
            )
            await self._send_image_only(image, stream_id, "烧鸡排行榜")
            return True
        if job.request.action == "list":
            names = await asyncio.to_thread(store.list_names, GLOBAL_LIBRARY_SCOPE)
            if names:
                text = render_list_reply(settings.replies.list_reply, len(names), "、".join(names))
                key = "list_reply"
            else:
                text = pick_reply(settings.replies.list_empty_reply)
                key = "list_empty_reply"
            await self._send_keyed_text(settings.replies, key, text, stream_id, user_id)
            return True
        if not valid_role_name(role_name, settings.library.max_name_length):
            await self._send_reply(
                settings.replies.invalid_name,
                stream_id,
                role_name,
                section=settings.replies,
                key="invalid_name",
                user_id=user_id,
            )
            return False
        if job.request.action == "register":
            limits = ImageLimits(
                max_image_bytes=settings.library.max_image_mb * 1024**2,
            )
            try:
                image = await MessageImageResolver(self.ctx, limits).resolve(job.message, stream_id)
            except MissingImageError:
                await self._send_reply(
                    settings.replies.missing_image,
                    stream_id,
                    role_name,
                    section=settings.replies,
                    key="missing_image",
                    user_id=user_id,
                )
                return False
            except ImageInputError as error:
                self.ctx.logger.warning("小花绘登记图片未通过校验", exc_info=True)
                await self._send_keyed_text(
                    settings.replies,
                    self._image_error_key(error),
                    self._image_error_text(settings, error),
                    stream_id,
                    user_id,
                )
                return False
            overwritten = await self._save_role(store, role_name, user_id, image)
            template = settings.replies.overwritten if overwritten else settings.replies.registered
            await self._send_reply(
                template,
                stream_id,
                role_name,
                section=settings.replies,
                key="overwritten" if overwritten else "registered",
                user_id=user_id,
            )
            return True

        image = await asyncio.to_thread(store.get, GLOBAL_LIBRARY_SCOPE, role_name)
        if image is None:
            await self._send_reply(
                settings.replies.not_found,
                stream_id,
                role_name,
                section=settings.replies,
                key="not_found",
                user_id=user_id,
            )
            return False
        await self._send_role_view(
            settings.replies,
            render_reply(settings.replies.view, role_name),
            image,
            stream_id,
            user_id,
        )
        return True

    async def _save_role(self, store: RoleStore, role_name: str, owner_id: str, image: bytes) -> bool:
        # 线程中的 SQLite 写入无法通过取消协程停止；卸载前必须等待事务收尾。
        write = asyncio.create_task(asyncio.to_thread(store.save, GLOBAL_LIBRARY_SCOPE, role_name, owner_id, image))
        self._pending_writes.add(write)
        try:
            return await asyncio.shield(write)
        finally:
            if write.done():
                self._pending_writes.discard(write)

    async def _finish_pending_writes(self) -> None:
        if self._pending_writes:
            results = await asyncio.gather(*self._pending_writes, return_exceptions=True)
            self._pending_writes.clear()
            for result in results:
                if isinstance(result, BaseException):
                    self.ctx.logger.error("小花绘等待中的图库事务写入失败：%s", result)

    async def _send_reply(
        self,
        template: Any,
        stream_id: str,
        role_name: str,
        *,
        section: Any,
        key: str,
        user_id: str,
    ) -> None:
        await self._send_keyed_text(
            section, key, render_reply(template, role_name), stream_id, user_id
        )

    @staticmethod
    def _image_error_text(settings: WebUISettings, error: ImageInputError) -> str:
        if isinstance(error, ImageTooLargeError):
            return render_image_size_reply(
                settings.replies.image_too_large,
                f"{error.actual_bytes / 1024**2:.1f}MB",
                f"{error.max_bytes / 1024**2:.1f}MB",
            )
        if isinstance(error, UnsupportedImageFormatError):
            return render_image_format_reply(settings.replies.image_invalid_format, error.image_format)
        if isinstance(error, CorruptImageError):
            return pick_reply(settings.replies.image_corrupt)
        template = pick_reply(settings.replies.invalid_image)
        text = render_image_reason_reply(template, str(error))
        return text if "{原因}" in template else f"{text}：{error}"

    @staticmethod
    def _image_error_key(error: ImageInputError) -> str:
        if isinstance(error, ImageTooLargeError):
            return "image_too_large"
        if isinstance(error, UnsupportedImageFormatError):
            return "image_invalid_format"
        if isinstance(error, CorruptImageError):
            return "image_corrupt"
        return "invalid_image"

    def _require_store(self) -> RoleStore:
        if self._store is None:
            raise RuntimeError("角色库尚未初始化")
        return self._store

    def _require_settings_store(self) -> WebUISettingsStore:
        if self._settings_store is None:
            raise RuntimeError("WebUI 设置尚未初始化")
        return self._settings_store

    def _require_drawing_api_store(self) -> DrawingApiStore:
        if self._drawing_api_store is None:
            raise RuntimeError("绘图 API 设置尚未初始化")
        return self._drawing_api_store

    def _require_task_store(self) -> DrawingTaskStore:
        if self._task_store is None:
            raise RuntimeError("绘图任务存储尚未初始化")
        return self._task_store

    @staticmethod
    def _task_summary(record: TaskRecord, queue_position: int = 0) -> Dict[str, Any]:
        return {
            "id": record.id,
            "status": record.status,
            "stage": record.stage,
            "command_id": record.command_id,
            "kind": record.kind,
            "requester_id": record.requester_id,
            "requester_group_name": record.requester_group_name,
            "requester_qq_name": record.requester_qq_name,
            "group_id": record.group_id,
            "role_names": record.role_names,
            "api_model": record.api_model,
            "api_size": record.api_size,
            "api_profile_id": record.api_profile_id,
            "created_at": record.created_at,
            "started_at": record.started_at,
            "finished_at": record.finished_at,
            "duration_ms": record.duration_ms,
            "total_tokens": record.total_tokens,
            "cost": record.cost,
            "cost_currency": record.cost_currency,
            "attempts": record.attempts,
            "error": record.error,
            "queue_position": queue_position,
            "output_available": bool(record.output_path and Path(record.output_path).is_file()),
            "reference_available": bool(record.reference_path and Path(record.reference_path).is_file()),
            "can_cancel": record.status == "queued",
            "can_retry": record.status in {"failed", "cancelled"},
        }

    @property
    def _webui_cache_dir(self) -> Path:
        return self.ctx.paths.runtime_dir / CACHE_DIR_NAME

    @API("webui_settings", description="读取 WebUI 管理的权限、白名单和提示文案", version="1")
    async def webui_settings(self) -> Dict[str, Any]:
        settings = await asyncio.to_thread(self._require_settings_store().current)
        return settings.model_dump(mode="json")

    @API("webui_config_export", description="把文本配置导出到 data_dir/exports", version="1")
    async def webui_config_export(self) -> Dict[str, Any]:
        settings = await asyncio.to_thread(self._require_settings_store().current)
        payload = settings.model_dump(mode="json")
        payload.pop("task_queue", None)
        data = {
            "format": "little-flower-draw-config",
            "version": 1,
            "exported_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            "settings": payload,
        }
        text = json.dumps(data, ensure_ascii=False, indent=2)
        export_dir = self.ctx.paths.data_dir / "exports"
        filename = f"little-flower-draw-config-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}.json"
        path = export_dir / filename
        await asyncio.to_thread(export_dir.mkdir, parents=True, exist_ok=True)
        await asyncio.to_thread(path.write_text, text, encoding="utf-8")
        return {"path": str(path), "filename": filename, "json": text}

    @API("webui_settings_save", description="保存 WebUI 管理的权限、白名单和提示文案", version="1")
    async def webui_settings_save(self, settings_json: str) -> Dict[str, Any]:
        try:
            raw = json.loads(settings_json)
        except json.JSONDecodeError:
            return {"saved": False, "error": "设置数据不是有效的 JSON"}
        if not isinstance(raw, dict):
            return {"saved": False, "error": "设置数据必须是 JSON 对象"}
        current = await asyncio.to_thread(self._require_settings_store().current)
        merged = current.model_dump(mode="json")
        _merge_settings(merged, raw)
        try:
            settings = WebUISettings.model_validate(merged)
        except ValueError as error:
            return {"saved": False, "error": str(error)}
        await asyncio.to_thread(self._require_settings_store().save, settings)
        return {"saved": True}

    @API("webui_video_api", description="读取视频 API 配置", version="1")
    async def webui_video_api(self) -> Dict[str, Any]:
        store = self._video_api_store
        if store is None:
            raise RuntimeError("视频 API 设置尚未初始化")
        config = await asyncio.to_thread(store.current)
        payload = config.public()
        payload["configured"] = config.configured
        payload["active_id"] = await asyncio.to_thread(store.active_id)
        return payload

    @API("webui_video_models", description="查询视频接口可用模型", version="1")
    async def webui_video_models(self, base_url: str = "", api_key: str = "") -> Dict[str, Any]:
        store = self._video_api_store
        if store is None:
            raise RuntimeError("视频 API 设置尚未初始化")
        current = await asyncio.to_thread(store.current)
        try:
            models = await asyncio.to_thread(
                fetch_models,
                base_url.strip() or current.base_url,
                api_key.strip() or current.api_key,
                30,
                "openai",
            )
        except Exception as error:
            return {"success": False, "error": str(error), "models": []}
        return {"success": True, "models": models}

    @API("webui_video_api_save", description="保存视频 API 配置", version="1")
    async def webui_video_api_save(self, api_json: str) -> Dict[str, Any]:
        store = self._video_api_store
        if store is None:
            raise RuntimeError("视频 API 设置尚未初始化")
        try:
            raw = json.loads(api_json)
            if not isinstance(raw, dict):
                raise ValueError("视频 API 配置必须是对象")
            current = await asyncio.to_thread(store.current)
            if not raw.get("api_key"):
                raw["api_key"] = current.api_key
            config = VideoApiConfig(**raw)
        except (json.JSONDecodeError, TypeError, ValueError) as error:
            return {"saved": False, "error": str(error)}
        await asyncio.to_thread(store.save, config)
        return {"saved": True, "configured": config.configured}

    def _video_task_summary(self, task: VideoTaskRecord, queue_position: int = 0) -> Dict[str, Any]:
        return {
            "id": task.id, "status": task.status, "stage": task.stage, "kind": task.mode,
            "requester_id": task.requester_id, "requester_qq_name": task.requester_qq_name,
            "requester_group_name": task.requester_group_name, "group_id": task.group_id,
            "prompt": task.prompt, "api_model": task.api_model, "resolution": task.resolution,
            "aspect_ratio": task.aspect_ratio, "seconds": task.seconds,
            "image_count": task.image_count, "video_count": task.video_count,
            "source_gif": task.source_gif,
            "api_profile_id": task.api_profile_id, "api_async_status": task.api_async_status,
            "api_async_task_id": task.api_async_task_id,
            "output_path": task.output_path, "error": task.error, "created_at": task.created_at,
            "started_at": task.started_at, "finished_at": task.finished_at,
            "duration_ms": task.duration_ms, "queue_position": queue_position,
            "output_duration_ms": int(task.output_meta.get("duration_ms") or 0),
        }

    @API("webui_video_current_tasks", description="读取排队中和生成中的视频任务", version="1")
    async def webui_video_current_tasks(self) -> Dict[str, Any]:
        store = self._video_task_store
        if store is None:
            raise RuntimeError("视频任务存储尚未初始化")
        tasks = await asyncio.to_thread(store.list_current)
        payload = [self._video_task_summary(task, await asyncio.to_thread(store.queue_position, task.id)) for task in tasks]
        settings = await asyncio.to_thread(self._require_settings_store().current)
        return {"tasks": payload, "config": settings.video_queue.model_dump(mode="json")}

    @API("webui_video_task_history", description="分页读取视频历史", version="1")
    async def webui_video_task_history(
        self, page: int = 1, page_size: int = 20, status: str = "", query: str = ""
    ) -> Dict[str, Any]:
        store = self._video_task_store
        if store is None:
            raise RuntimeError("视频任务存储尚未初始化")
        page = max(1, page)
        page_size = min(50, max(5, page_size))
        tasks, total = await asyncio.to_thread(store.list_history, page, page_size, status, query)
        return {
            "tasks": [self._video_task_summary(task) for task in tasks],
            "total": total,
            "page": page,
            "pages": max(1, (total + page_size - 1) // page_size),
        }

    @API("webui_video_task_resend", description="重新发送已完成视频任务的结果", version="1")
    async def webui_video_task_resend(self, task_id: int) -> Dict[str, Any]:
        store = self._video_task_store
        if store is None:
            raise RuntimeError("视频任务存储尚未初始化")
        task = await asyncio.to_thread(store.get, task_id)
        if task is None or task.status != "succeeded" or not task.output_path:
            return {"sent": False, "error": "任务没有可发送的视频"}
        path = Path(task.output_path)
        if not path.is_file():
            return {"sent": False, "error": "视频文件已过期"}
        stream_id = await self._open_chat(self._video_task_message(task))
        await self._send_video_completion(task, stream_id, await asyncio.to_thread(path.read_bytes))
        return {"sent": True}

    @API("webui_video_task_redownload", description="重新查询并下载已有上游任务的视频结果", version="1")
    async def webui_video_task_redownload(self, task_id: int) -> Dict[str, Any]:
        store = self._video_task_store
        api_store = self._video_api_store
        if store is None or api_store is None:
            raise RuntimeError("视频任务系统尚未初始化")
        task = await asyncio.to_thread(store.get, task_id)
        if task is None or not task.api_async_task_id:
            return {"downloaded": False, "error": "任务没有可恢复的上游任务 ID"}
        api = await asyncio.to_thread(api_store.get, task.api_profile_id) if task.api_profile_id else await asyncio.to_thread(api_store.current)
        if api is None:
            return {"downloaded": False, "error": "视频 API 配置不存在"}
        client = VideoClient(api)
        try:
            status = await asyncio.to_thread(client.poll, task.api_async_task_id)
            if str(status.get("status") or "").lower() != "completed":
                return {"downloaded": False, "error": f"上游仍在 {status.get('status') or '未知'} 状态"}
            data = await asyncio.to_thread(client.download, task.api_async_task_id)
        except Exception as error:
            return {"downloaded": False, "error": str(error)}
        output_dir = self.ctx.paths.data_dir / "videos" / datetime.now().strftime("%Y-%m-%d")
        output_dir.mkdir(parents=True, exist_ok=True)
        output_path = output_dir / f"{time.strftime('%H%M%S')}-{task.id}.mp4"
        output_path.write_bytes(data)
        duration = probe_video_duration(data)
        finished = await asyncio.to_thread(
            store.succeed,
            task.id,
            str(output_path),
            "",
            {"content_type": "video/mp4", "size": len(data), "duration_ms": int(round(duration * 1000))},
            status,
        )
        stream_id = await self._open_chat(self._video_task_message(finished))
        await self._send_video_completion(finished, stream_id, data)
        return {"downloaded": True, "task_id": finished.id, "duration_ms": int(round(duration * 1000))}

    @API("webui_video_task_open", description="在本机打开视频文件或所在文件夹", version="1")
    async def webui_video_task_open(self, task_id: int, target: str = "folder") -> Dict[str, Any]:
        store = self._video_task_store
        if store is None:
            raise RuntimeError("视频任务存储尚未初始化")
        task = await asyncio.to_thread(store.get, task_id)
        if task is None or not task.output_path:
            return {"opened": False, "error": "任务没有视频文件"}
        path = Path(task.output_path)
        videos_root = (self.ctx.paths.data_dir / "videos").resolve()
        try:
            resolved = path.resolve()
        except OSError:
            return {"opened": False, "error": "视频路径无效"}
        if not resolved.is_relative_to(videos_root) or not resolved.is_file():
            return {"opened": False, "error": "视频文件不存在或不在视频目录内"}
        if sys.platform != "win32":
            return {"opened": False, "error": "当前运行环境不是 Windows"}
        try:
            if target == "player":
                await asyncio.to_thread(os.startfile, str(resolved))
            else:
                await asyncio.to_thread(
                    subprocess.Popen, ["explorer.exe", "/select,", str(resolved)]
                )
        except OSError as error:
            return {"opened": False, "error": str(error)}
        return {"opened": True}

    @API("webui_video_task_cancel", description="取消排队中的视频任务", version="1")
    async def webui_video_task_cancel(self, task_id: int) -> Dict[str, Any]:
        store = self._video_task_store
        if store is None:
            raise RuntimeError("视频任务存储尚未初始化")
        task = await asyncio.to_thread(store.cancel, task_id)
        if task is None:
            return {"cancelled": False, "error": "任务不存在或已开始执行"}
        if task.quota_counted and not task.quota_refunded and self._guard is not None:
            await asyncio.to_thread(
                self._guard.refund_task, task.id, task.command_id, task.requester_id, task.group_quota_window_start
            )
            with store._connection() as connection, connection:
                connection.execute("UPDATE video_tasks SET quota_refunded=1 WHERE id=?", (task.id,))
        return {"cancelled": True}

    @API("webui_drawing_api", description="读取 OpenAI 兼容绘图 API 配置", version="1")
    async def webui_drawing_api(self) -> Dict[str, Any]:
        store = self._require_drawing_api_store()
        config = await asyncio.to_thread(store.current)
        payload = config.model_dump(mode="json")
        payload["configured"] = config.configured
        payload["endpoint"] = config.endpoint if config.base_url else ""
        payload["google_endpoint"] = config.google_endpoint if config.base_url else ""
        payload["active_id"] = await asyncio.to_thread(store.active_id)
        profiles = []
        for profile in await asyncio.to_thread(store.list_profiles):
            item = profile.model_dump(mode="json")
            item["configured"] = profile.configured
            item["endpoint"] = profile.endpoint if profile.base_url else ""
            item["google_endpoint"] = profile.google_endpoint if profile.base_url else ""
            profiles.append(item)
        payload["profiles"] = profiles
        payload["routes"] = [
            route.model_dump(mode="json")
            for route in await asyncio.to_thread(store.list_routes)
        ]
        return payload

    @API("webui_drawing_api_save", description="保存 OpenAI 兼容绘图 API 配置", version="1")
    async def webui_drawing_api_save(self, api_json: str) -> Dict[str, Any]:
        try:
            raw = json.loads(api_json)
            if not isinstance(raw, dict):
                raise ValueError("API 配置必须是 JSON 对象")
            config = DrawingApiConfig.model_validate(raw)
        except (json.JSONDecodeError, ValueError) as error:
            return {"saved": False, "error": str(error)}
        await asyncio.to_thread(self._require_drawing_api_store().save, config)
        return {"saved": True, "configured": config.configured}

    @API("webui_drawing_api_save_profile", description="保存一套绘图 API 配置但不切换当前配置", version="1")
    async def webui_drawing_api_save_profile(self, api_json: str) -> Dict[str, Any]:
        try:
            raw = json.loads(api_json)
            if not isinstance(raw, dict):
                raise ValueError("API 配置必须是 JSON 对象")
            config = DrawingApiConfig.model_validate(raw)
        except (json.JSONDecodeError, ValueError) as error:
            return {"saved": False, "error": str(error)}
        await asyncio.to_thread(self._require_drawing_api_store().save_profile, config)
        return {"saved": True, "configured": config.configured}

    @API("webui_drawing_api_activate", description="切换当前绘图 API 配置", version="1")
    async def webui_drawing_api_activate(self, profile_id: str) -> Dict[str, Any]:
        try:
            config = await asyncio.to_thread(self._require_drawing_api_store().set_active, profile_id)
        except ValueError as error:
            return {"activated": False, "error": str(error)}
        return {"activated": True, "profile_id": config.profile_id}

    @API("webui_drawing_api_delete", description="删除一套绘图 API 配置", version="1")
    async def webui_drawing_api_delete(self, profile_id: str) -> Dict[str, Any]:
        try:
            await asyncio.to_thread(self._require_drawing_api_store().delete_profile, profile_id)
        except ValueError as error:
            return {"deleted": False, "error": str(error)}
        return {"deleted": True}

    @API("webui_drawing_api_routes_save", description="保存群聊和私聊的 API 指定规则", version="1")
    async def webui_drawing_api_routes_save(self, routes_json: str) -> Dict[str, Any]:
        try:
            raw = json.loads(routes_json)
            if not isinstance(raw, list):
                raise ValueError("路由配置必须是 JSON 数组")
            routes = [DrawingApiRoute.model_validate(item) for item in raw]
        except (json.JSONDecodeError, ValueError) as error:
            return {"saved": False, "error": str(error)}
        try:
            saved = await asyncio.to_thread(
                self._require_drawing_api_store().save_routes, routes
            )
        except ValueError as error:
            return {"saved": False, "error": str(error)}
        return {
            "saved": True,
            "routes": [route.model_dump(mode="json") for route in saved],
        }

    @API("webui_drawing_models", description="查询 OpenAI 兼容或 Google 接口的可用模型", version="1")
    async def webui_drawing_models(
        self, base_url: str = "", api_key: str = "", provider: str = "openai"
    ) -> Dict[str, Any]:
        try:
            config = DrawingApiConfig(base_url=base_url, api_key=api_key, provider=provider)
            models = await asyncio.to_thread(
                fetch_models, config.base_url, config.api_key, 30, config.provider
            )
        except (ValueError, DrawingApiError) as error:
            return {"models": [], "error": str(error)}
        return {"models": models}

    @API("webui_current_tasks", description="读取排队中和执行中的绘图任务", version="1")
    async def webui_current_tasks(self) -> Dict[str, Any]:
        store = self._require_task_store()
        tasks = await asyncio.to_thread(store.list_current, 100)
        payload = []
        for task in tasks:
            position = await asyncio.to_thread(store.queue_position, task.id) if task.status == "queued" else 0
            payload.append(self._task_summary(task, position))
        settings = await asyncio.to_thread(self._require_settings_store().current)
        return {
            "tasks": payload,
            "counts": {
                "queued": sum(1 for task in tasks if task.status == "queued"),
                "running": sum(1 for task in tasks if task.status == "running"),
            },
            "config": settings.task_queue.model_dump(mode="json"),
        }

    @API("webui_task_history", description="分页读取已完成、失败和取消的任务", version="1")
    async def webui_task_history(
        self, page: int = 1, page_size: int = 20, status: str = "", query: str = ""
    ) -> Dict[str, Any]:
        page = max(1, page)
        page_size = min(50, max(5, page_size))
        store = self._require_task_store()
        tasks, total = await asyncio.to_thread(store.list_history, page, page_size, status, query)
        pages = max(1, (total + page_size - 1) // page_size)
        payload = [self._task_summary(task) for task in tasks]
        semaphore = asyncio.Semaphore(4)

        async def add_thumbnail(item: Dict[str, Any], task: TaskRecord) -> None:
            async with semaphore:
                item["thumbnail"] = await self._task_thumbnail_data(task)

        await asyncio.gather(
            *(add_thumbnail(item, task) for item, task in zip(payload[:20], tasks[:20]))
        )
        return {
            "tasks": payload,
            "total": total,
            "page": page,
            "pages": pages,
            "page_size": page_size,
        }

    @API("webui_task_detail", description="读取单个绘图任务详情", version="1")
    async def webui_task_detail(self, task_id: int) -> Dict[str, Any]:
        task = await asyncio.to_thread(self._require_task_store().get, task_id)
        if task is None:
            raise ValueError("任务不存在")
        payload = self._task_summary(task)
        payload.update(
            {
                "extra_prompt": task.extra_prompt,
                "final_prompt": task.final_prompt,
                "api_model": task.api_model,
                "api_size": task.api_size,
                "api_profile_id": task.api_profile_id,
                "api_request": task.api_request,
                "api_attempts": task.api_attempts,
                "api_response": task.api_response,
                "duration_ms": task.duration_ms,
                "role_count": task.role_count,
                "reference_count": task.reference_count,
                "prompt_chars": task.prompt_chars,
                "input_tokens": task.input_tokens,
                "output_tokens": task.output_tokens,
                "total_tokens": task.total_tokens,
                "cached_tokens": task.cached_tokens,
                "cost": task.cost,
                "cost_currency": task.cost_currency,
                "error_code": task.error_code,
                "api_attempt_count": task.api_attempt_count,
                "quota_counted": task.quota_counted,
                "quota_refunded": task.quota_refunded,
                "source_message_id": task.source_message_id,
            }
        )
        return payload

    @API("webui_drawing_stats", description="读取绘图任务汇总统计", version="1")
    async def webui_drawing_stats(self, days: int = 30) -> Dict[str, Any]:
        return await asyncio.to_thread(self._require_task_store().stats_summary, days)

    @API("webui_task_cancel", description="取消排队中的绘图任务并退还次数", version="1")
    async def webui_task_cancel(self, task_id: int) -> Dict[str, Any]:
        task = await asyncio.to_thread(self._require_task_store().cancel, task_id)
        if task is None:
            return {"cancelled": False, "error": "任务不存在或已开始执行"}
        await self._refund_task(task)
        return {"cancelled": True}

    @API("webui_task_retry", description="把失败或取消的历史任务重新排队，保留原任务 ID", version="1")
    async def webui_task_retry(self, task_id: int, api_profile_id: str = "") -> Dict[str, Any]:
        store = self._require_task_store()
        old = await asyncio.to_thread(store.get, task_id)
        if old is None:
            return {"retried": False, "error": "任务不存在"}
        if old.status not in {"failed", "cancelled"}:
            return {"retried": False, "error": "只有失败或取消的任务可以重试"}
        if old.reference_path and not all(
            Path(path).is_file() for path in (old.reference_paths or [old.reference_path])
        ):
            return {"retried": False, "error": "原任务参考图已丢失"}
        api_profile_id = api_profile_id.strip()
        api_model = old.api_model
        api_size = old.api_size
        if api_profile_id:
            profile = await asyncio.to_thread(self._require_drawing_api_store().get, api_profile_id)
            if profile is None:
                return {"retried": False, "error": "选择的绘图 API 配置不存在"}
            if not profile.configured:
                return {"retried": False, "error": "选择的绘图 API 尚未配置完整"}
            api_model = profile.model
            api_size = profile.size
        guard = self._guard
        if guard is None:
            raise RuntimeError("绘图权限守卫尚未初始化")
        group_denied = await asyncio.to_thread(
            guard.check_group_quota, old.command_id, old.requester_id, old.group_id
        )
        if group_denied:
            return {"retried": False, "error": group_denied}
        consume_user_quota = guard.consumes_user_quota(
            await asyncio.to_thread(self._require_settings_store().current),
            old.command_id,
            old.group_id,
        )
        if consume_user_quota:
            denied = await asyncio.to_thread(guard.check_quota, old.command_id, old.requester_id)
            if denied:
                return {"retried": False, "error": denied}
        settings = await asyncio.to_thread(self._require_settings_store().current)
        async with self._task_submit_lock:
            current = await asyncio.to_thread(store.list_current, 1000)
            if (
                any(task.requester_id == old.requester_id for task in current)
                and not guard.is_admin(settings, old.requester_id)
            ):
                return {"retried": False, "error": "该用户还有进行中的任务"}
            if settings.task_queue.max_waiting_tasks > 0:
                if await asyncio.to_thread(store.count_queued) >= settings.task_queue.max_waiting_tasks:
                    return {"retried": False, "error": "队列已满，请稍后再试"}
            task = await asyncio.to_thread(
                store.retry,
                old.id,
                api_profile_id or None,
                api_model,
                api_size,
            )
            if task is None:
                return {"retried": False, "error": "任务状态已变化，无法重试"}
            try:
                group_window = await asyncio.to_thread(
                    guard.record_group_success, old.command_id, old.requester_id, old.group_id
                )
                if group_window:
                    await asyncio.to_thread(store.set_group_quota, task.id, group_window)
                if consume_user_quota:
                    window = await asyncio.to_thread(guard.record_success, old.command_id, old.requester_id)
                    if window:
                        await asyncio.to_thread(store.set_quota, task.id, window)
            except Exception:
                self.ctx.logger.exception("小花绘重试任务次数记录失败：任务 #%s", task.id)
        self._task_wakeup.set()
        return {"retried": True, "task_id": task.id}

    @API("webui_task_delete", description="批量删除终态历史任务及其文件", version="1")
    async def webui_task_delete(self, ids_json: str) -> Dict[str, Any]:
        try:
            raw = json.loads(ids_json)
            ids = [int(value) for value in raw] if isinstance(raw, list) else []
        except (json.JSONDecodeError, TypeError, ValueError):
            return {"deleted": 0, "error": "任务 ID 列表无效"}
        if not ids:
            return {"deleted": 0, "error": "没有选择任务"}
        deleted = await asyncio.to_thread(self._require_task_store().delete_tasks, ids)
        return {"deleted": deleted}

    async def _task_thumbnail_data(
        self, task: TaskRecord, size: str = "card"
    ) -> Optional[str]:
        path_value = task.output_path if task.output_path and Path(task.output_path).is_file() else ""
        if not path_value:
            path_value = task.reference_path
        if not path_value or not Path(path_value).is_file():
            return None
        try:
            thumb = await asyncio.to_thread(
                render_path_cached,
                self._webui_cache_dir,
                Path(path_value),
                "preview" if size == "detail" else "thumb",
            )
            return data_url(thumb)
        except Exception:
            return None

    @API("webui_task_thumbnail", description="读取任务输出图或参考图的压缩预览", version="1")
    async def webui_task_thumbnail(
        self, task_id: int, kind: str = "output", size: str = "card"
    ) -> Dict[str, Any]:
        task = await asyncio.to_thread(self._require_task_store().get, task_id)
        if task is None:
            return {"image": None, "error": "任务不存在"}
        if kind == "reference":
            path = task.reference_path
        elif kind == "output":
            path = task.output_path
        else:
            return {"image": None, "error": "不支持的图片类型"}
        if not path or not Path(path).is_file():
            return {"image": None, "error": "任务没有可预览的图片"}
        try:
            thumb = await asyncio.to_thread(
                render_path_cached,
                self._webui_cache_dir,
                Path(path),
                "preview" if size == "detail" else "thumb",
            )
            return {"image": data_url(thumb)}
        except Exception as error:
            return {"image": None, "error": str(error)}

    @API("webui_roles", description="分页读取角色库列表与统计", version="1")
    async def webui_roles(
        self, query: str = "", page: int = 1, page_size: int = 20, sort: str = "name"
    ) -> Dict[str, Any]:
        payload = await asyncio.to_thread(
            list_payload, self._require_store(), GLOBAL_LIBRARY_SCOPE, query, page, page_size, sort
        )
        settings = await asyncio.to_thread(self._require_settings_store().current)
        payload["register_template"] = settings.keywords.register_templates[0]
        return payload

    @API("webui_role_detail", description="读取角色详情与压缩预览", version="1")
    async def webui_role_detail(self, name: str) -> Dict[str, Any]:
        return await asyncio.to_thread(
            detail_payload, self._require_store(), GLOBAL_LIBRARY_SCOPE, name, self._webui_cache_dir
        )

    @API("webui_role_thumbnail", description="按需读取角色列表缩略图", version="1")
    async def webui_role_thumbnail(self, name: str) -> Dict[str, Any]:
        return await asyncio.to_thread(
            thumbnail_payload, self._require_store(), GLOBAL_LIBRARY_SCOPE, name, self._webui_cache_dir
        )

    @API("webui_role_delete", description="删除角色及其唯一图片", version="1")
    async def webui_role_delete(self, name: str) -> Dict[str, Any]:
        deleted = await asyncio.to_thread(self._require_store().delete, GLOBAL_LIBRARY_SCOPE, name)
        if not deleted:
            raise ValueError("角色不存在")
        return {"deleted": True}

    @API("webui_role_rename", description="重命名角色并保留创建者和图片", version="1")
    async def webui_role_rename(self, old_name: str, new_name: str) -> Dict[str, Any]:
        settings = await asyncio.to_thread(self._require_settings_store().current)
        new_name = unicodedata.normalize("NFC", new_name.strip())
        if not valid_role_name(new_name, settings.library.max_name_length):
            raise ValueError("新角色名不合法")
        renamed = await asyncio.to_thread(self._require_store().rename, GLOBAL_LIBRARY_SCOPE, old_name, new_name)
        if not renamed:
            raise ValueError("角色不存在")
        return {"renamed": old_name != new_name}

    @API("webui_role_set_image", description="用 WebUI 上传的图片新建或替换角色", version="1")
    async def webui_role_set_image(self, upload_id: str, name: str) -> Dict[str, Any]:
        settings = await asyncio.to_thread(self._require_settings_store().current)
        name = unicodedata.normalize("NFC", name.strip())
        if not valid_role_name(name, settings.library.max_name_length):
            raise ValueError("角色名不合法")
        uploads_dir = (self.ctx.paths.data_dir / "uploads").resolve()
        upload = await self.ctx.webui.claim_upload(upload_id)
        upload_path = Path(str(upload.get("path") or "")).resolve()
        if not upload_path.is_relative_to(uploads_dir) or not upload_path.is_file():
            raise RuntimeError("WebUI 上传文件不在插件上传目录内")
        try:
            image = await asyncio.to_thread(upload_path.read_bytes)
            limits = ImageLimits(
                max_image_bytes=settings.library.max_image_mb * 1024**2,
            )
            await asyncio.to_thread(validate_image, image, limits)
            overwritten = await asyncio.to_thread(
                self._require_store().save, GLOBAL_LIBRARY_SCOPE, name, "webui", image
            )
        except ImageInputError as error:
            return {"saved": False, "error": self._image_error_text(settings, error)}
        finally:
            await asyncio.to_thread(upload_path.unlink, missing_ok=True)
        return {"saved": True, "overwritten": overwritten}


def create_plugin() -> LittleFlowerDrawPlugin:
    return LittleFlowerDrawPlugin()
