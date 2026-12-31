from builtins import ExceptionGroup
from typing import Any, Mapping, Tuple, Optional, Type
from pathlib import Path
import asyncio
import json
import math
import random
import time
from datetime import datetime
from zoneinfo import ZoneInfo
import httpx
from maibot_sdk import API, Command, HookHandler, MaiBotPlugin, Tool
from maibot_sdk.types import ErrorPolicy, HookMode, HookOrder
from maibot_sdk.context import PluginContext

from .config import GeminiDrawerConfig
from .core.budget import DRAW_COMMAND_TIMEOUT_MS, VIDEO_COMMAND_TIMEOUT_MS, MediaDeliveryUncertain
from .core.managers import data_manager, key_manager
from .core.storage import initialize_storage, migrate_legacy_config
from .core.autonomous import AutonomousQuota, ordinary_chat, recent_visual_details, status_selfie_scene
from .core.guards import evaluate_access
from .core.webui import DrawerWebUI
from .core.gallery_update import update_gallery
from .core.channel_test import ChannelTests
from .core.history import history_store
from .core.image_source import resolve_message_image_at
from .core.persona_match import VERDICT_TEXT, PersonaMatcher, read_reference
from .core.persona_hint import SELF_IMAGE_TOOL as _SELF_IMAGE_TOOL, AppearanceMemory, build_hint, find_candidate
from .utils import configure_policy
from .utils.version import get_plugin_version
from .utils.config_file import _atomic_write_text

from .commands.help_command import HelpCommand
from .commands.draw_commands import (
    DRAW_COMMAND_PREFIXES,
    CustomDrawCommand, TextToImageCommand, TextPresetDrawCommand, UniversalPromptCommand,
    MultiImageDrawCommand, RandomPromptDrawCommand, RandomTextDrawCommand, VideoGenerateCommand,
    TextToVideoCommand
)
from .commands.admin_commands import (
    ChannelAddKeyCommand, ChannelListKeysCommand, ChannelResetKeyCommand,
    ChannelDeleteKeyCommand, ChannelSetKeyErrorLimitCommand, ChannelUpdateModelCommand,
    AddPromptCommand, DeletePromptCommand, ViewPromptCommand, ModifyPromptCommand,
    AddChannelCommand, DeleteChannelCommand, ToggleChannelCommand,
    ListChannelsCommand, ChannelSetStreamCommand, ChannelSetVideoCommand,
    ChannelSetResponseFormatCommand, ChannelSetProtocolCommand,
    SyncBananaPromptsCommand, ToggleBananaRestrictedCommand, BananaPromptSearchCommand
)
from .commands.actions import ImageGenerateAction, SelfieGenerateAction, SelfieVideoAction, is_command_message


# 组件 RPC 超时（DRAW_COMMAND_TIMEOUT_MS / VIDEO_COMMAND_TIMEOUT_MS）统一定义在
# core/budget.py，命令层用同一份常量建立整体时间预算，避免两边漂移。
BANANA_PROMPTS_URL = "https://raw.githubusercontent.com/unknowlei/nanobanana-website/main/public/data.json"

#: 工具描述里的命令排除提示；与 Action 的排除集合共用同一份定义（P2-9）
_COMMAND_HINT = "、".join(DRAW_COMMAND_PREFIXES)
#: 媒体冷却表的条目上限，防止长期按会话数增长（P1-6）
_MEDIA_COOLDOWN_MAX_ENTRIES = 2048
# 回执丢失后的保护独立于可关闭的普通媒体冷却，覆盖后续 Planner 自动重试。
_VIDEO_DELIVERY_GUARD_SECONDS = 600.0
_REPLY_TTL = 180.0


# ── Compatibility wrapper classes ──

class CompatUserInfo:
    def __init__(self, user_id: str, nickname: str, cardname: str = None):
        self.user_id = str(user_id) if user_id is not None else ""
        self.user_nickname = nickname or ""
        self.user_cardname = cardname

class CompatGroupInfo:
    def __init__(self, group_id: str, group_name: str):
        self.group_id = str(group_id) if group_id is not None else ""
        self.group_name = group_name or ""

class CompatMessageInfo:
    def __init__(self, user_info: CompatUserInfo, group_info: CompatGroupInfo = None, additional_config: dict = None):
        self.user_info = user_info
        self.group_info = group_info
        self.additional_config = additional_config or {}

class CompatMessageSegment:
    def __init__(self, seg_type: str, data: Any, *, binary_hash: Optional[str] = None,
                 binary_data_base64: Optional[str] = None):
        self.type = seg_type
        self.data = data
        self.hash = binary_hash
        self.binary_data_base64 = binary_data_base64

class CompatChatStream:
    def __init__(self, stream_id: str, platform: str, user_info=None, group_info=None):
        self.stream_id = stream_id
        self.platform = platform
        self.user_info = user_info
        self.group_info = group_info

class CompatMessageString(str):
    @property
    def components(self):
        return []

class CompatMessage:
    def deepcopy(self):
        import copy
        return copy.deepcopy(self)

    def __init__(self, raw_data: Any):
        if raw_data is not None and not isinstance(raw_data, dict):
            if hasattr(raw_data, "model_dump"):
                try:
                    raw_data = raw_data.model_dump()
                except Exception:
                    pass
            elif hasattr(raw_data, "dict"):
                try:
                    raw_data = raw_data.dict()
                except Exception:
                    pass

        self._raw_data = raw_data

        def _get_val(keys, default=None):
            if not isinstance(raw_data, dict):
                return default
            for k in keys:
                if k in raw_data:
                    return raw_data[k]
            return default

        # 1. Basic text and ID properties
        self.message_id = str(_get_val(["message_id", "id", "session_id"], ""))
        self.session_id = str(_get_val(["session_id", "stream_id", "message_id"], ""))
        self.account_id = _get_val(["account_id"])
        self.reply_to = _get_val(["reply_to"])
        self.processed_plain_text = _get_val(["processed_plain_text", "plain_text", "display_message"], "")
        self.platform = _get_val(["platform"], "qq")

        ts_val = _get_val(["time", "timestamp"])
        if ts_val:
            try:
                from datetime import datetime
                self.timestamp = datetime.fromtimestamp(float(ts_val))
            except Exception:
                from datetime import datetime
                self.timestamp = datetime.now()
        else:
            from datetime import datetime
            self.timestamp = datetime.now()

        # 2. Re-construct message_info
        msg_info = _get_val(["message_info", "message_base_info"], {})
        if not isinstance(msg_info, dict):
            msg_info = {}

        u_info = msg_info.get("user_info", {})
        if not isinstance(u_info, dict):
            u_info = {}

        user_id = u_info.get("user_id") or msg_info.get("user_id") or _get_val(["user_id"], "")
        user_nickname = u_info.get("user_nickname") or msg_info.get("user_nickname") or _get_val(["user_nickname"], "")
        user_cardname = u_info.get("user_cardname") or msg_info.get("user_cardname") or _get_val(["user_cardname"], None)

        compat_user = CompatUserInfo(user_id, user_nickname, user_cardname)

        g_info = msg_info.get("group_info", None)
        if not isinstance(g_info, dict):
            g_info = {}

        group_id = None
        group_name = ""
        if g_info and g_info.get("group_id"):
            group_id = g_info.get("group_id")
            group_name = g_info.get("group_name", "")
        elif "group_id" in msg_info and msg_info.get("group_id"):
            group_id = msg_info.get("group_id")
            group_name = msg_info.get("group_name", "")
        elif _get_val(["group_id"]):
            group_id = _get_val(["group_id"])
            group_name = _get_val(["group_name"], "")

        compat_group = None
        if group_id:
            compat_group = CompatGroupInfo(group_id, group_name)

        additional_config = msg_info.get("additional_config", {})
        self.message_info = CompatMessageInfo(compat_user, compat_group, additional_config)

        # 3. chat_id and user_id attributes directly on message
        self.chat_id = group_id if group_id else user_id
        self.user_id = user_id
        self.message_type = "group" if group_id else "private"

        # 4. Message segments / raw_message
        raw_segments = _get_val(["message_segments", "raw_message", "message_segment"], [])
        if not isinstance(raw_segments, list):
            raw_segments = [raw_segments]

        compat_segments = []
        for seg in raw_segments:
            if not seg:
                continue
            if not isinstance(seg, dict):
                if hasattr(seg, "model_dump"):
                    try:
                        seg = seg.model_dump()
                    except Exception:
                        pass
                elif hasattr(seg, "dict"):
                    try:
                        seg = seg.dict()
                    except Exception:
                        pass
            if isinstance(seg, dict):
                s_type = seg.get("type", "text")
                s_data = seg.get("data", {})

                if isinstance(s_data, dict):
                    for key in ["url", "binary_data_base64", "hash"]:
                        if key in seg and key not in s_data:
                            s_data[key] = seg[key]

                base64_val = seg.get("binary_data_base64")
                if base64_val and (not s_data or (isinstance(s_data, dict) and not s_data.get("url"))):
                    s_data = base64_val

                compat_segments.append(CompatMessageSegment(
                    s_type, s_data, binary_hash=seg.get("hash"), binary_data_base64=base64_val
                ))

        if not compat_segments and self.processed_plain_text:
            compat_segments.append(CompatMessageSegment("text", self.processed_plain_text))

        # processed_plain_text 包含宿主生成的图片/表情描述，不能作为指令原文。
        # 只拼接文字段，保留用户自己的括号和换行；媒体数据仍由消息段取图。
        self.raw_message = CompatMessageString("".join(
            seg.data for seg in compat_segments if seg.type == "text" and isinstance(seg.data, str)
        ))

        if len(compat_segments) == 1:
            self.message_segment = compat_segments[0]
        else:
            self.message_segment = CompatMessageSegment("seglist", compat_segments)

        # 5. chat_stream compat
        self.chat_stream = CompatChatStream(
            stream_id=self.session_id,
            platform=self.platform,
            user_info=compat_user,
            group_info=compat_group
        )

        # 6. reply message compat
        self.reply = None
        for seg in compat_segments:
            if seg.type == "reply":
                reply_data = seg.data
                if isinstance(reply_data, dict):
                    target_id = reply_data.get("target_message_id")
                    target_content = reply_data.get("target_message_content")
                    sender_id = reply_data.get("target_message_sender_id")
                    sender_nickname = reply_data.get("target_message_sender_nickname") or sender_id
                    sender_cardname = reply_data.get("target_message_sender_cardname")

                    mini_msg = {
                        "message_id": target_id,
                        "processed_plain_text": target_content,
                        "platform": self.platform,
                        "message_info": {
                            "user_info": {
                                "user_id": sender_id,
                                "user_nickname": sender_nickname,
                                "user_cardname": sender_cardname
                            }
                        }
                    }
                    self.reply = CompatMessage(mini_msg)
                break


def to_compat_message(message: Any) -> Any:
    if message is None:
        return None
    if isinstance(message, CompatMessage):
        return message
    return CompatMessage(message)


class GeminiDrawerPlugin(MaiBotPlugin):
    config_model = GeminiDrawerConfig

    _MEDIA_TOOLS = frozenset({"gemini_generate_image", "gemini_selfie", "gemini_selfie_video"})
    _REPLY_GUARD_TEXT = (
        "媒体仍在生成或发送中。禁止声称图片/视频已经发送、已经拍好或让用户查收；"
        "只能说明正在准备并请对方稍等。只有在工具明确返回发送成功后，才可以使用完成时态。"
    )

    def __init__(self) -> None:
        super().__init__()
        # 按 stream_id 计数而不是布尔值。当前媒体 Tool 同步执行，同会话不会真的并发，
        # 但计数保证了任何一条路径提前结束都不会误清掉其他任务的保护状态。
        self._media_pending: dict[str, int] = {}
        # 上一次成功发出媒体的时间戳。图片发完后对话循环不会停，下一轮 Planner
        # 常常还在处理同一条用户消息，于是又拍一张——pending 那时已经清零，拦不住。
        self._media_last_sent_at: dict[str, float] = {}
        self._autonomous_quota: Optional[AutonomousQuota] = None
        self._persona_matcher = PersonaMatcher()
        self._appearance = AppearanceMemory()
        self._bot_names: tuple[str, ...] = ()
        self._hinted: dict[str, str] = {}
        self._chat_replies: dict[tuple[str, str], tuple[float, str]] = {}
        self._status_photos: set[str] = set()
        self._video_delivery_uncertain_until: dict[str, float] = {}
        self._video_failure_until: dict[str, float] = {}
        self._video_guard_path: Optional[Path] = None
        self._video_guard_load_error = False
        self._video_guard_lock = asyncio.Lock()
        self._storage_root: Optional[Path] = None
        self._storage_ready = False
        self._webui = DrawerWebUI(data_manager, key_manager)
        self._channel_tests = ChannelTests(self._webui)
        self._gallery_update_task: Optional[asyncio.Task] = None
        self._gallery_update_state: dict[str, Any] = {"job_id": "", "status": "idle", "message": ""}
        self._banana_update_task: Optional[asyncio.Task] = None
        self._banana_update_state: dict[str, Any] = {"job_id": "", "status": "idle", "message": ""}
        #: 插件持有的后台任务（如失败消息的延迟撤回）；卸载时统一取消（P1-5）
        self._background_tasks: set[asyncio.Task] = set()

    async def _load_video_guards(self, path: Path) -> None:
        """将持久化的墙钟期限换为本进程单调时钟，重载不释放在途任务。"""
        self._video_guard_path = path
        try:
            def read():
                if not path.exists():
                    return {"version": 1, "failed": {}, "uncertain": {}}
                return json.loads(path.read_text(encoding="utf-8"))
            saved = await asyncio.to_thread(read)
            if not isinstance(saved, dict) or saved.get("version") != 1:
                raise ValueError("视频保护记录格式错误")
            now, wall = time.monotonic(), time.time()
            restored = {}
            for key in ("failed", "uncertain"):
                rows = saved.get(key)
                if not isinstance(rows, dict):
                    raise ValueError("视频保护记录格式错误")
                restored[key] = {}
                for stream_id, until in rows.items():
                    if type(until) not in (int, float) or not math.isfinite(until):
                        raise ValueError("视频保护期限无效")
                    if until > wall:
                        restored[key][stream_id] = now + min(until - wall, 1200.0)
            self._video_failure_until = restored["failed"]
            self._video_delivery_uncertain_until = restored["uncertain"]
            self._video_guard_load_error = False
        except (OSError, ValueError, TypeError) as exc:
            self._video_guard_load_error = True
            self._get_logger().error(f"[GeminiDrawer] 视频保护记录读取失败，暂停新视频任务: {type(exc).__name__}")

    async def _save_video_guards(self) -> bool:
        """串行原子保存，写入失败不允许开始新的收费视频任务。"""
        if self._video_guard_load_error:
            return False
        if self._video_guard_path is None:
            return True
        async with self._video_guard_lock:
            now, wall = time.monotonic(), time.time()
            saved = {"version": 1}
            for key, table in (("failed", self._video_failure_until),
                               ("uncertain", self._video_delivery_uncertain_until)):
                active = sorted(((sid, until) for sid, until in table.items() if until > now),
                                key=lambda item: item[1], reverse=True)[:_MEDIA_COOLDOWN_MAX_ENTRIES]
                table.clear()
                table.update(active)
                saved[key] = {sid: wall + until - now for sid, until in active}
            try:
                await asyncio.to_thread(_atomic_write_text, self._video_guard_path, json.dumps(saved))
                return True
            except OSError as exc:
                self._get_logger().error(f"[GeminiDrawer] 视频保护记录保存失败: {type(exc).__name__}")
                return False

    async def _webui_call(self, method, **kwargs: Any) -> dict[str, Any]:
        # 文件解析与写入在工作线程执行，不占用插件的消息处理循环。
        try:
            return {"ok": True, **await asyncio.to_thread(method, **kwargs)}
        except ValueError as exc:
            return {"ok": False, "message": str(exc)}
        except OSError:
            return {"ok": False, "message": "保存失败，请检查数据目录权限或磁盘空间，刷新列表核实结果后再试。"}

    @API("drawer_list", description="读取绘图管理页面的分页数据", version="1")
    async def drawer_list(self, kind: str, search: str = "", page: int = 1,
                          channel: str = "", unassigned: bool = False, media_type: str = "all",
                          status: str = "all", prompt_status: str = "all", prompt_type: str = "all") -> dict[str, Any]:
        result = await self._webui_call(self._webui.list_records, kind=kind, search=search, page=page,
                                       channel=channel, unassigned=unassigned, media_type=media_type, status=status,
                                       prompt_status=prompt_status, prompt_type=prompt_type)
        if result["ok"] and kind == "channels":
            for row in result["rows"]:
                row["test"] = self._channel_tests.status(row["id"], previews=False)
        return result

    @API("drawer_statistics", description="汇总图片生成请求和渠道尝试", version="1")
    async def drawer_statistics(self, period: str = "24h") -> dict[str, Any]:
        return await self._webui_call(self._webui.statistics, period=period)

    @API("drawer_test_channel", description="后台测试单个渠道的真实生成能力", version="1")
    async def drawer_test_channel(self, record_id: str, version: str, request_id: str,
                                  prompt: str = "", use_reference: bool = False) -> dict[str, Any]:
        try:
            proxy = self.config.proxy.proxy_url if self.config.proxy.enable else None
            result = await self._channel_tests.start(record_id, version, request_id, prompt, use_reference, proxy)
            return {"ok": True, **result}
        except ValueError as exc:
            return {"ok": False, "message": str(exc)}
        except OSError:
            return {"ok": False, "message": "无法读取渠道配置，请检查数据目录权限。"}

    @API("drawer_channel_test_status", description="读取渠道生成测试结果", version="1")
    async def drawer_channel_test_status(self, record_id: str, job_id: str = "") -> dict[str, Any]:
        try:
            return {"ok": True, **self._channel_tests.status(record_id, job_id)}
        except ValueError as exc:
            return {"ok": False, "message": str(exc)}

    @API("drawer_detail", description="读取单条绘图数据；Key 不返回明文", version="1")
    async def drawer_detail(self, kind: str, record_id: str) -> dict[str, Any]:
        return await self._webui_call(self._webui.detail, kind=kind, record_id=record_id)

    @API("drawer_save", description="保存单条记录到原 JSON 文件", version="1")
    async def drawer_save(self, kind: str, record_id: str, version: str, payload: str) -> dict[str, Any]:
        try:
            record = json.loads(payload)
        except ValueError:
            return {"ok": False, "message": "记录内容不是有效的 JSON。"}
        return await self._webui_call(self._webui.change, kind=kind, operation="save", record_id=record_id,
                                      version=version, payload=record)

    @API("drawer_set_prompt_type", description="设置扩展词条的参考图类型或恢复自动识别", version="1")
    async def drawer_set_prompt_type(self, kind: str, record_id: str, version: str, prompt_type: str) -> dict[str, Any]:
        return await self._webui_call(self._webui.set_prompt_type, kind=kind, record_id=record_id,
                                      version=version, prompt_type=prompt_type)

    @API("drawer_set_prompt_enabled", description="启用或禁用单条提示词", version="1")
    async def drawer_set_prompt_enabled(self, kind: str, record_id: str, version: str, enabled: bool) -> dict[str, Any]:
        return await self._webui_call(self._webui.set_prompt_enabled, kind=kind, record_id=record_id,
                                      version=version, enabled=enabled)

    @API("drawer_delete", description="从原 JSON 文件删除单条记录", version="1")
    async def drawer_delete(self, kind: str, record_id: str, version: str) -> dict[str, Any]:
        return await self._webui_call(self._webui.change, kind=kind, operation="delete", record_id=record_id,
                                      version=version, payload={})

    @API("drawer_reset_key", description="启用 Key 并清零错误次数", version="1")
    async def drawer_reset_key(self, record_id: str, version: str) -> dict[str, Any]:
        return await self._webui_call(self._webui.change, kind="keys", operation="reset", record_id=record_id,
                                      version=version, payload={})

    @API("drawer_update_banana", description="后台更新大香蕉只读词库", version="1")
    async def drawer_update_banana(self) -> dict[str, Any]:
        if self._banana_update_task is None or self._banana_update_task.done():
            self._banana_update_state = {"job_id": f"banana-{time.time_ns()}", "status": "running", "message": "正在更新词库…"}
            self._banana_update_task = asyncio.create_task(self._run_banana_update())
        return {"ok": True, **self._banana_update_state}

    @API("drawer_banana_update_status", description="读取词库更新进度", version="1")
    async def drawer_banana_update_status(self, job_id: str = "") -> dict[str, Any]:
        if job_id and job_id != self._banana_update_state["job_id"]:
            return {"ok": False, "message": "更新任务已变化或插件已重载，请刷新页面核对词库。"}
        return {"ok": True, **self._banana_update_state}

    async def _run_banana_update(self) -> None:
        try:
            success, message = await self.sync_banana_website_prompts()
            self._banana_update_state.update(status="success" if success else "error", message=message)
        except asyncio.CancelledError:
            self._banana_update_state.update(status="error", message="更新已因插件重载中断，请刷新后重试。")
            raise
        except Exception:
            self._banana_update_state.update(status="error", message="更新失败，请查看插件日志并重试。")

    @API("drawer_update_gallery", description="后台更新提示词画廊", version="1")
    async def drawer_update_gallery(self) -> dict[str, Any]:
        if self._gallery_update_task is None or self._gallery_update_task.done():
            self._gallery_update_state = {
                "job_id": f"gallery-{time.time_ns()}", "status": "running", "message": "正在检查画廊版本…",
            }
            self._gallery_update_task = asyncio.create_task(self._run_gallery_update())
        return {"ok": True, **self._gallery_update_state}

    @API("drawer_gallery_update_status", description="读取画廊更新进度", version="1")
    async def drawer_gallery_update_status(self, job_id: str = "") -> dict[str, Any]:
        if job_id and job_id != self._gallery_update_state["job_id"]:
            return {"ok": False, "message": "更新任务已变化或插件已重载，请刷新页面核对画廊。"}
        return {"ok": True, **self._gallery_update_state}

    async def _run_gallery_update(self) -> None:
        state = self._gallery_update_state
        try:
            proxy = self.config.proxy.proxy_url if self.config.proxy.enable else None
            async with asyncio.timeout(600):
                result = await update_gallery(data_manager.gallery, proxy, lambda msg: state.update(message=msg))
            state.update(status="success", message=result)
        except asyncio.CancelledError:
            state.update(status="error", message="画廊更新已中断，原词库未修改。")
            raise
        except Exception as exc:
            # 不把可能含有代理凭证的请求地址写入页面。
            while isinstance(exc, ExceptionGroup):
                exc = exc.exceptions[0]
            if isinstance(exc, (httpx.HTTPError, TimeoutError)):
                reason = "下载失败，请检查网络和代理后重试"
            elif isinstance(exc, OSError):
                reason = "文件写入失败，请检查数据目录权限和磁盘空间"
            else:
                reason = "数据校验或建库失败，请稍后重试"
            state.update(status="error", message=f"画廊{reason}。原词库未修改。")
            self.ctx.logger.warning(f"提示词画廊更新失败 ({type(exc).__name__})")

    def _begin_media_task(self, stream_id: str) -> None:
        key = str(stream_id or "").strip()
        if key:
            self._media_pending[key] = self._media_pending.get(key, 0) + 1

    def _end_media_task(self, stream_id: str) -> None:
        key = str(stream_id or "").strip()
        if not key:
            return
        remaining = self._media_pending.get(key, 0) - 1
        if remaining > 0:
            self._media_pending[key] = remaining
        else:
            self._media_pending.pop(key, None)

    def _media_is_pending(self, stream_id: str) -> bool:
        return self._media_pending.get(str(stream_id or "").strip(), 0) > 0

    def _media_cooldown_seconds(self) -> float:
        try:
            return max(0.0, float(self.config.behavior.media_cooldown_seconds))
        except Exception:
            return 0.0

    def _media_cooldown_remaining(self, stream_id: str) -> float:
        """返回该会话距离可以再次发送媒体还差几秒；0 表示不受限。"""
        cooldown = self._media_cooldown_seconds()
        if cooldown <= 0:
            return 0.0
        last_sent = self._media_last_sent_at.get(str(stream_id or "").strip())
        if last_sent is None:
            return 0.0
        return max(0.0, cooldown - (time.monotonic() - last_sent))

    def _mark_media_sent(self, stream_id: str) -> None:
        key = str(stream_id or "").strip()
        if not key:
            return
        cooldown = self._media_cooldown_seconds()
        if cooldown <= 0:
            # 冷却关闭时无需保留历史时间戳
            self._media_last_sent_at.clear()
            return
        now = time.monotonic()
        self._prune_media_cooldown(now, cooldown)
        self._media_last_sent_at[key] = now

    def _prune_media_cooldown(self, now: float, cooldown: float) -> None:
        """按冷却期限回收过期条目，并限制表大小，避免长期按会话数增长（P1-6）。"""
        for stale in [k for k, ts in self._media_last_sent_at.items() if now - ts >= cooldown]:
            self._media_last_sent_at.pop(stale, None)
        overflow = len(self._media_last_sent_at) - _MEDIA_COOLDOWN_MAX_ENTRIES
        if overflow > 0:
            oldest = sorted(self._media_last_sent_at.items(), key=lambda item: item[1])[:overflow]
            for stale, _ in oldest:
                self._media_last_sent_at.pop(stale, None)

    def track_background_task(self, task: Any) -> asyncio.Task:
        """登记插件后台任务；完成时自动移除，卸载时统一取消（P1-5）。

        接受 Task 或协程：协程会先包装成 Task，避免调用方漏掉 create_task。
        """
        if not isinstance(task, asyncio.Task):
            task = asyncio.create_task(task)
        self._background_tasks.add(task)
        task.add_done_callback(self._on_background_task_done)
        return task

    def _on_background_task_done(self, task: asyncio.Task) -> None:
        self._background_tasks.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            self._get_logger().warning(
                f"[GeminiDrawer] 后台任务异常: {type(exc).__name__}: {exc}"
            )

    async def _cancel_background_tasks(self) -> None:
        """取消并等待所有在途后台任务，确保卸载后不再发起查询/撤回。"""
        pending = [task for task in self._background_tasks if not task.done()]
        for task in pending:
            task.cancel()
        for task in pending:
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                self._get_logger().warning(f"[GeminiDrawer] 后台任务结束时出错: {exc}")

    def _apply_download_policy(self) -> None:
        """把配置里的下载地址策略应用到 utils.net（P1-7）。"""
        try:
            behavior = getattr(self.config, "behavior", None)
            configure_policy(
                allow_private_hosts=bool(getattr(behavior, "allow_private_media_hosts", False)),
                host_allowlist=getattr(behavior, "media_host_allowlist", None) or (),
            )
        except Exception as exc:
            self.ctx.logger.warning(f"[GeminiDrawer] 应用下载地址策略失败，沿用默认策略: {exc}")

    def get_components(self) -> list[dict[str, Any]]:
        components = super().get_components()
        for component in components:
            metadata = component.get("metadata")
            if not isinstance(metadata, dict):
                continue

            nested_metadata = metadata.get("metadata")
            if not isinstance(nested_metadata, dict):
                continue

            for key, value in nested_metadata.items():
                metadata.setdefault(key, value)
        return components

    def _set_context(self, ctx: PluginContext) -> None:
        super()._set_context(ctx)
        self._storage_root = Path(ctx.paths.data_dir)
        # 将上下文注入到全局兼容层持有者中，确保 legacy api 能顺利获取上下文
        from maibot_sdk.compat import _context_holder
        _context_holder.set_context(ctx)

    def normalize_plugin_config(self, config_data: Optional[Mapping[str, Any]]) -> Tuple[dict[str, Any], bool]:
        # 先验证普通配置。校验失败时保留原 TOML 和数据，不能开始迁移。
        normalized, changed = super().normalize_plugin_config(config_data)
        if self._storage_root is not None and not self._storage_ready:
            initialize_storage(self._storage_root, Path(__file__).parent, key_manager, data_manager)
            self._storage_ready = True
        migrated = migrate_legacy_config(
            config_data or {}, key_manager, data_manager, Path(__file__).parent / "config.toml"
        )
        return normalized, changed or migrated

    async def on_load(self) -> None:
        try:
            await asyncio.to_thread(history_store().recover_interrupted)
        except (OSError, ValueError) as exc:
            self.ctx.logger.warning("[GeminiDrawer] 绘图记录恢复失败: %s", type(exc).__name__)
        await self._load_video_guards(data_manager.data_dir / "video_retry_guard.json")
        self._autonomous_quota = AutonomousQuota(data_manager.data_dir / "autonomous_quota.json")
        if self._autonomous_quota.error:
            self.ctx.logger.error("[GeminiDrawer] 主动绘图记录读取失败，已暂停主动绘图")
        elif self.config.autonomous.enabled:
            cfg = self.config.autonomous
            self.ctx.logger.info(
                f"[GeminiDrawer] 聊天状态照配置：私聊 {cfg.private_probability:.1%}，群聊 {cfg.group_probability:.1%}，"
                f"同会话间隔 {cfg.cooldown_seconds} 秒，每日每会话 {cfg.daily_limit} 次，全局 {cfg.global_daily_limit} 次"
            )

        # 初始化自拍目录
        try:
            if self.config.selfie.enable:
                plugin_dir = Path(__file__).parent
                assets_dir = plugin_dir / "assets"
                if not assets_dir.exists():
                    assets_dir.mkdir(parents=True, exist_ok=True)
                    self.ctx.logger.info(f"[GeminiDrawer] Auto-created assets directory at: {assets_dir}")
        except Exception as e:
            self.ctx.logger.warning(f"[GeminiDrawer] Failed to initialize selfie directory: {e}")

        if self._persona_enabled():
            self.track_background_task(self._prepare_appearance())

        if self.config.behavior.banana_sync_on_load:
            self.ctx.logger.info("[GeminiDrawer] 正在从大香蕉云端同步扩展词库...")
            success, msg = await self.sync_banana_website_prompts()
            if success:
                self.ctx.logger.info(f"[GeminiDrawer] {msg}")
            else:
                self.ctx.logger.warning(f"[GeminiDrawer] 大香蕉扩展词库自动同步失败: {msg}")
        else:
            self.ctx.logger.info("[GeminiDrawer] 已跳过大香蕉扩展词库自动同步，可使用 /渠道同步大香蕉 手动同步")

        # 下载地址策略：默认拒绝内网/回环目标，管理员可在配置中显式放行（P1-7）。
        # 兼容层 config_api 的缓存不再由本插件写入：插件自身配置读取全部走实例
        # 配置，写入 global_cfg={} 反而会清掉同 runner 其他旧插件的共享缓存（P2-2）。
        self._apply_download_policy()

        # 版本号以 _manifest.json 为准；config 里的 plugin.version 只是宿主
        # 持久化副本，发版时容易落后（读不到清单时再退回它）
        plugin_version = get_plugin_version(self.config.plugin.version)
        self.ctx.logger.info(f"Gemini Drawer 插件 v{plugin_version} 已成功以原生 v1.0 架构加载！")

    async def sync_banana_website_prompts(self) -> Tuple[bool, str]:
        """同步大香蕉提示词到独立 banana_prompts.json，不修改 data.json。"""
        proxy = self.config.proxy.proxy_url if self.config.proxy.enable else None
        try:
            client_kwargs = {
                "timeout": 15.0,
                "follow_redirects": True,
            }
            if proxy:
                client_kwargs["proxy"] = proxy

            async with httpx.AsyncClient(**client_kwargs) as client:
                response = await client.get(BANANA_PROMPTS_URL)

            return await asyncio.to_thread(self._save_banana_response, response)
        except httpx.TimeoutException:
            return False, "同步超时：访问大香蕉 GitHub raw 超过 15 秒"
        except httpx.HTTPError as e:
            return False, f"同步网络异常: {e}"
        except Exception as e:
            return False, f"同步发生未知异常: {e}"

    @staticmethod
    def _save_banana_response(response: httpx.Response) -> Tuple[bool, str]:
        """在线程中解析、校验并写入词库，避免大 JSON 阻塞插件事件循环。"""
        if response.status_code != 200:
            return False, f"下载云端词库失败，HTTP 状态码: {response.status_code}"

        try:
            web_data = response.json()
        except ValueError as e:
            return False, f"云端词库不是有效 JSON: {e}"

        if not isinstance(web_data, dict):
            return False, "云端词库格式错误：顶层不是对象"

        sections = web_data.get("sections")
        if not isinstance(sections, list):
            return False, "云端词库格式错误：sections 不是列表"

        prompts = {}
        seen_keys = set()
        total_prompt_count = 0
        restricted_count = 0
        duplicate_count = 0
        skipped_count = 0

        for section in sections:
            if not isinstance(section, dict):
                continue
            section_id = str(section.get("id") or "").strip()
            section_title = str(section.get("title") or section_id or "未分类").strip()
            is_restricted = bool(section.get("isRestricted", False))
            section_prompts = section.get("prompts", [])
            if not isinstance(section_prompts, list):
                continue

            for prompt in section_prompts:
                total_prompt_count += 1
                if not isinstance(prompt, dict):
                    skipped_count += 1
                    continue

                prompt_id = str(prompt.get("id") or "").strip()
                title = str(prompt.get("title") or "").strip()
                content = prompt.get("content")
                if not isinstance(content, str):
                    skipped_count += 1
                    continue
                content = content.strip()
                if not title or not content:
                    skipped_count += 1
                    continue

                key = f"大香蕉/{section_title}/{title}"
                if key in seen_keys:
                    duplicate_count += 1
                    short_id = prompt_id[-6:] if prompt_id else str(duplicate_count)
                    key = f"{key}#{short_id}"
                    while key in seen_keys:
                        duplicate_count += 1
                        key = f"大香蕉/{section_title}/{title}#{short_id}-{duplicate_count}"
                seen_keys.add(key)

                if is_restricted:
                    restricted_count += 1

                prompts[key] = {
                    "content": content,
                    "prompt_id": prompt_id,
                    "source_title": title,
                    "section_id": section_id,
                    "section_title": section_title,
                    "restricted": is_restricted,
                }

        if not prompts:
            return False, f"同步失败：未解析到有效提示词，跳过 {skipped_count} 条"

        from datetime import datetime, timezone
        banana_data = {
            "schema_version": 1,
            "source_url": BANANA_PROMPTS_URL,
            "synced_at": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
            "remote_last_updated": web_data.get("lastUpdated"),
            "prompts": prompts,
        }
        data_manager.save_banana_data(banana_data)

        return (
            True,
            "大香蕉词库同步完成："
            f"sections={len(sections)}，远端prompts={total_prompt_count}，"
            f"保存={len(prompts)}，restricted={restricted_count}，"
            f"重名处理={duplicate_count}，跳过={skipped_count}，"
            f"remote_last_updated={web_data.get('lastUpdated') or '未知'}"
        )

    async def on_unload(self) -> None:
        await self._channel_tests.close()
        for task in (self._banana_update_task, self._gallery_update_task):
            if task is not None and not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
        await self._cancel_background_tasks()
        await self._save_video_guards()
        self._chat_replies.clear()
        self._media_pending.clear()
        self._media_last_sent_at.clear()
        self._video_delivery_uncertain_until.clear()
        self._video_failure_until.clear()
        self.ctx.logger.info("Gemini Drawer 插件已卸载")

    async def on_config_update(self, scope: str, config_data: dict[str, Any], version: str) -> None:
        self.ctx.logger.info("Gemini Drawer 配置热更新: scope=%s version=%s", scope, version)
        # 热更新后重新应用下载地址策略（P1-7）
        self._apply_download_policy()

        if self._persona_enabled():
            self.track_background_task(self._prepare_appearance())

    def _persona_enabled(self) -> bool:
        return self.config.plugin.enabled and self.config.general.enable_gemini_drawer and self.config.selfie.enable

    def _reference_path(self) -> Path:
        return Path(__file__).parent / "assets" / self.config.selfie.reference_image_path

    async def _prepare_appearance(self) -> None:
        nickname = await self.ctx.config.get("bot.nickname", "")
        aliases = await self.ctx.config.get("bot.alias_names", [])
        self._bot_names = tuple(name for name in (nickname, *aliases) if name)
        try:
            digest, data = await asyncio.to_thread(read_reference, self._reference_path())
        except (OSError, ValueError) as exc:
            self._get_logger().warning("[GeminiDrawer] 人设底图读取失败：%s", type(exc).__name__)
            return
        await self._appearance.refresh(
            digest, data, data_manager.data_dir / "persona_traits.json", self.ctx.llm, self._get_logger()
        )

    def _can_identify(self, group_id: Any, user_id: Any) -> bool:
        config = self.get_plugin_config_data()

        def get_config(key: str, default: Any = None) -> Any:
            section, field = key.split(".", 1)
            return config.get(section, {}).get(field, default)

        return (not self.config.behavior.admin_only_mode or bool(user_id)) and evaluate_access(
            get_config, group_id=group_id, user_id=user_id
        ).allowed

    @HookHandler(
        "maisaka.planner.before_request",
        name="gemini_drawer_identify_hint",
        description="新图或引用图片涉及自身形象时，提示 Planner 按需比对",
        mode=HookMode.BLOCKING,
        order=HookOrder.LATE,
        error_policy=ErrorPolicy.SKIP,
    )
    async def hint_identify_self(self, **kwargs: Any) -> dict[str, Any]:
        skip = {"action": "continue"}
        items = kwargs.get("items")
        sid = str(kwargs.get("session_id") or "")
        if not self._persona_enabled() or not sid or not isinstance(items, list):
            return skip
        tools = {t["function"]["name"] for t in kwargs.get("tool_definitions", []) if "function" in t}
        deferred = _SELF_IMAGE_TOOL not in tools
        if deferred and not ("tool_search" in tools and any(
            _SELF_IMAGE_TOOL in part.get("text", "")
            for item in items if item.get("item_type") == "SystemMessageItem" for part in item["parts"]
        )):
            return skip
        candidate = find_candidate(items, sid, self._bot_names)
        if not candidate or self._hinted.get(sid) == candidate.anchor:
            return skip
        # Planner 的消息头没有群号和 QQ，受限会话只读取提问消息的元数据。
        if self.config.general.blacklist_groups or self.config.behavior.admin_only_mode:
            async with asyncio.timeout(1):
                raw = await self.ctx.message.get_by_id(candidate.anchor, stream_id=sid, include_binary_data=False)
            if not raw or raw.get("session_id") != sid:
                return skip
            info = raw.get("message_info") or {}
            if not self._can_identify(
                (info.get("group_info") or {}).get("group_id"), (info.get("user_info") or {}).get("user_id")
            ):
                return skip
        try:
            digest, data = await asyncio.to_thread(read_reference, self._reference_path())
        except (OSError, ValueError):
            return skip
        features = self._appearance.text if digest == self._appearance.digest else ""
        if not features:
            self.track_background_task(self._appearance.refresh(
                digest, data, data_manager.data_dir / "persona_traits.json", self.ctx.llm, self._get_logger()
            ))
        # 加到本轮末尾的规划指令，不改变长期系统提示或历史消息。
        tail = items[-1]
        if tail.get("item_type") != "UserMessageItem":
            return skip
        hint = build_hint(candidate, features, deferred)
        kwargs["items"] = [*items[:-1], {**tail, "parts": [*tail["parts"], {"type": "text", "text": hint}]}]
        self._hinted.pop(sid, None)
        self._hinted[sid] = candidate.anchor
        if len(self._hinted) > 1024:
            self._hinted.pop(next(iter(self._hinted)))
        return {"action": "continue", "modified_kwargs": kwargs}

    @staticmethod
    def _item_tool_name(item: Any) -> str:
        """读取序列化 Item 中的工具名，非工具调用返回空串。"""
        if not isinstance(item, dict) or item.get("item_type") != "FunctionCallItem":
            return ""
        tool_call = item.get("tool_call")
        if not isinstance(tool_call, dict):
            return ""
        return str(tool_call.get("func_name") or "").strip().rsplit(".", 1)[-1]

    def _autonomous_blocked(self, stream_id: str) -> str:
        if not stream_id:
            return "无法确定目标会话，本次未提交。"
        if not self.config.plugin.enabled or not self.config.general.enable_gemini_drawer or not self.config.autonomous.enabled:
            return "自主绘图未开启。"
        if not self.config.selfie.enable:
            return "人设自拍未开启。"
        if self._autonomous_quota is None:
            return "主动绘图记录尚未初始化，本次未提交。"
        if self._media_is_pending(stream_id) or self._media_cooldown_remaining(stream_id) > 0:
            return "当前有媒体正在生成或刚刚发送，请继续自然聊天。"
        return self._autonomous_quota.blocked(stream_id, self.config.autonomous, time.time())

    @HookHandler(
        "maisaka.reply.before_post_process",
        name="gemini_drawer_mark_chat_reply",
        description="标记有回复对象的正常聊天，等待平台确认发送",
        mode=HookMode.BLOCKING,
        order=HookOrder.LATE,
        error_policy=ErrorPolicy.SKIP,
    )
    async def mark_chat_reply(self, **kwargs: Any) -> dict[str, Any]:
        sid = str(kwargs.get("session_id") or "").strip()
        target = str(kwargs.get("reply_message_id") or "").strip()
        reply = str(kwargs.get("response") or "").strip()
        if not target or not reply or self._autonomous_blocked(sid) or not ordinary_chat(reply):
            return {"action": "continue"}

        # 回复可能被拆成多段，也可能被后续插件取消。只保留短期、有限的回复标记。
        now = time.monotonic()
        while self._chat_replies:
            oldest = next(iter(self._chat_replies))
            if len(self._chat_replies) < 512 and now - self._chat_replies[oldest][0] < _REPLY_TTL:
                break
            self._chat_replies.pop(oldest)
        self._chat_replies.pop((sid, target), None)
        self._chat_replies[sid, target] = (now, reply[:400])
        return {"action": "continue"}

    @HookHandler(
        "send_service.after_send",
        name="gemini_autonomous_draw",
        description="普通聊天回复送达后按私聊或群聊概率分享一张当前状态照",
        mode=HookMode.OBSERVE,
        error_policy=ErrorPolicy.SKIP,
    )
    async def handle_autonomous_draw(self, **kwargs: Any) -> None:
        message = kwargs.get("message") or {}
        sid = str(message.get("session_id") or "").strip()
        # reply_to 即使不显示引用也指向原始来信，后续分段的可见引用则可能指向上一段。
        target = str(message.get("reply_to") or kwargs.get("reply_message_id") or "").strip()
        pending = self._chat_replies.pop((sid, target), None)
        if not pending or not kwargs.get("sent") or time.monotonic() - pending[0] >= _REPLY_TTL:
            return
        segments = message.get("raw_message") or []
        info = message.get("message_info") or {}
        # TTS 会在发送前把整条正常回复替换为语音。只认带有两项转换标记的语音，
        # 仍用拆分前的回复构图，不读取音频，也不让独立语音命令和混合附件触发。
        extra = info.get("additional_config") or {}
        is_tts = (
            extra.get("tts_normal_reply") is True and extra.get("tts_proactive_voice") is True
            and len(segments) == 1 and segments[0].get("type") == "voice"
        )
        if not is_tts:
            if any(s.get("type") not in {"text", "reply", "at"} for s in segments):
                return
            if not any(s.get("type") == "text" and str(s.get("data") or "").strip() for s in segments):
                return
        if self._autonomous_blocked(sid):
            return

        group_id = str((info.get("group_info") or {}).get("group_id") or "")
        bot_id = str((info.get("user_info") or {}).get("user_id") or message.get("account_id") or "")
        cfg = self.config.autonomous
        probability = cfg.group_probability if group_id else cfg.private_probability
        if probability <= 0:
            return
        hit = random.random() < probability
        self._get_logger().info(
            "[GeminiDrawer] 状态照抽签 %s%s回复，概率 %.1f%%，%s",
            "群聊" if group_id else "私聊", "语音" if is_tts else "文字",
            probability * 100, "命中" if hit else "未命中",
        )
        if not hit:
            return
        # 在 Hook 返回后才查原消息和绘图，避免慢渠道拖住正常对话。
        self.track_background_task(self._share_status_photo(sid, target, group_id, bot_id, pending[1]))

    async def _share_status_photo(self, sid: str, target: str, group_id: str, bot_id: str, reply: str) -> None:
        # 出站消息的 user_info 是机器人。使用本会话内的原始来信核对发言人和群号。
        try:
            async with asyncio.timeout(5):
                raw = await self.ctx.message.get_by_id(target, stream_id=sid, include_binary_data=False)
        except Exception as exc:
            self._get_logger().warning("[GeminiDrawer] 状态照无法核对原消息，已跳过: %s", type(exc).__name__)
            return
        if not isinstance(raw, dict) or raw.get("success") is False:
            self._get_logger().warning("[GeminiDrawer] 未查到本会话的原消息，已跳过状态照")
            return
        if raw.get("is_command") or raw.get("is_notify"):
            return
        source = to_compat_message(raw)
        group = source.message_info.group_info
        user_id = str(source.user_id or "").strip()
        if source.session_id != sid or source.message_id != target:
            return
        if (group.group_id if group else "") != group_id or not user_id or user_id == bot_id:
            return
        if not ordinary_chat(source.raw_message) or is_command_message(source):
            return

        config = self.get_plugin_config_data()

        def get_config(key: str, default: Any = None) -> Any:
            section, field = key.split(".", 1)
            return config.get(section, {}).get(field, default)

        if not evaluate_access(get_config, group_id=group_id, user_id=user_id).allowed:
            return
        reference = Path(__file__).parent / "assets" / self.config.selfie.reference_image_path
        if not await asyncio.to_thread(reference.is_file):
            self._get_logger().warning("[GeminiDrawer] 缺少人设底图，已跳过状态照")
            return
        try:
            recent = await asyncio.to_thread(history_store().recent_status_prompts, user_id, group_id)
        except (OSError, ValueError) as exc:
            self._get_logger().warning("[GeminiDrawer] 读取近期状态照失败，本次不参考历史: %s", type(exc).__name__)
            recent = ()
        # 查询期间可能有其他媒体开始生成或配置改变，提交前再次检查。
        quota = self._autonomous_quota
        cfg = self.config.autonomous
        if quota is None or self._autonomous_blocked(sid):
            return
        if (cfg.group_probability if group_id else cfg.private_probability) <= 0:
            return
        now = time.time()
        reason = await quota.reserve(sid, cfg, now)
        if reason:
            self._get_logger().warning("[GeminiDrawer] 状态照未提交: %s", reason)
            return
        scene = status_selfie_scene(reply, datetime.fromtimestamp(now, ZoneInfo(cfg.timezone)), recent)
        self._get_logger().info("[GeminiDrawer] %s触发聊天状态照", "群聊" if group_id else "私聊")
        self._status_photos.add(sid)
        try:
            result = await self._run_media_tool(
                "gemini_autonomous_draw", SelfieGenerateAction, sid, "selfie",
                {"requested_action": scene, "autonomous_reply": reply, "single_image_only": True,
                 "recent_visual_details": recent_visual_details(recent)},
                user_id=user_id, group_id=group_id,
            )
            if not result.get("success"):
                self._get_logger().warning("[GeminiDrawer] 状态照未确认送达，请查看绘图记录")
        finally:
            self._status_photos.discard(sid)

    @HookHandler(
        "maisaka.planner.after_response",
        name="gemini_drawer_suppress_parallel_reply",
        description="生成或识图工具与 reply 同轮出现时延后回复，并去掉重复的媒体生成调用",
        mode=HookMode.BLOCKING,
        order=HookOrder.LATE,
        error_policy=ErrorPolicy.SKIP,
    )
    async def suppress_parallel_media_reply(self, **kwargs: Any) -> dict[str, Any]:
        # 宿主对 Hook 失败只记进 dispatch_result.errors，调用方不会打日志。
        # 一旦 output_items 的结构发生变化，这里必须自己喊出来，否则会静默退回旧行为。
        try:
            output_items = kwargs.get("output_items")
            if not isinstance(output_items, list):
                return {"action": "continue"}

            tool_name = self._item_tool_name
            reply_dependent_tools = self._MEDIA_TOOLS | {_SELF_IMAGE_TOOL}
            if not any(tool_name(item) in reply_dependent_tools for item in output_items):
                return {"action": "continue"}

            filtered_items: list[Any] = []
            removed_reply = 0
            removed_duplicate = 0
            seen_media = False
            for item in output_items:
                name = tool_name(item)
                if name == "reply":
                    # 下一轮再根据媒体发送回执或识图结果回复。
                    removed_reply += 1
                    continue
                if name in self._MEDIA_TOOLS:
                    # 串行执行会在第一次结束时清掉 pending，同轮的第二次调用
                    # 靠 _run_media_tool 的去重拦不住，只能在这里掐掉。
                    if seen_media:
                        removed_duplicate += 1
                        continue
                    seen_media = True
                filtered_items.append(item)

            if not removed_reply and not removed_duplicate:
                return {"action": "continue"}

            kwargs["output_items"] = filtered_items
            self._get_logger().warning(
                f"[GeminiDrawer] 已延后 reply {removed_reply} 个，"
                f"已过滤重复媒体生成调用 {removed_duplicate} 个"
            )
            return {"action": "continue", "modified_kwargs": kwargs}
        except Exception as exc:
            self._get_logger().error(
                f"[GeminiDrawer] 同轮 reply 过滤失败，本轮回退为宿主默认行为: {exc}",
                exc_info=True,
            )
            return {"action": "continue"}

    @HookHandler(
        "maisaka.replyer.before_request",
        name="gemini_drawer_pending_media_guard",
        description="媒体生成期间约束 Replyer 使用进行时，禁止提前声称已经发送",
        mode=HookMode.BLOCKING,
        order=HookOrder.LATE,
        error_policy=ErrorPolicy.SKIP,
    )
    async def guard_pending_media_reply(self, **kwargs: Any) -> dict[str, Any]:
        # 兜底防线：正常路径下 suppress_parallel_media_reply 已经摘掉同轮 reply，
        # 且媒体工具同步阻塞期间该会话不会再跑 replyer，所以这里通常不触发。
        # 保留它是为了在上面那个 Hook 失效时仍有约束，不要因为"没见它生效"就删掉。
        try:
            stream_id = str(kwargs.get("session_id") or kwargs.get("stream_id") or "").strip()
            # 状态照在普通回复之后静默生成，下一轮聊天无需告知用户正在准备图片。
            if stream_id in self._status_photos or not self._media_is_pending(stream_id):
                return {"action": "continue"}

            existing = str(kwargs.get("extra_prompt") or "").strip()
            kwargs["extra_prompt"] = (
                f"{existing}\n\n{self._REPLY_GUARD_TEXT}".strip()
                if existing
                else self._REPLY_GUARD_TEXT
            )
            self._get_logger().warning(
                "[GeminiDrawer] 媒体生成期间仍触发了 Replyer，已注入禁止提前宣称发送的约束"
            )
            return {"action": "continue", "modified_kwargs": kwargs}
        except Exception as exc:
            self._get_logger().error(
                f"[GeminiDrawer] 注入媒体等待约束失败: {exc}",
                exc_info=True,
            )
            return {"action": "continue"}

    # ── 命令/动作运行桥接函数 ──

    async def _run_command(self, cmd_cls: Type[Any], stream_id: str, message: Any, matched_groups: Any) -> Tuple[bool, Optional[str], bool]:
        from maibot_sdk.compat import _context_holder
        token = _context_holder.activate_plugin(self.ctx.plugin_id)
        try:
            compat_msg = to_compat_message(message)
            instance = cmd_cls(message=compat_msg, plugin_config=self.get_plugin_config_data())
            instance._stream_id = stream_id
            instance.ctx = self.ctx  # 注入上下文，允许使用跨插件 API
            instance.plugin = self  # 注入插件实例，供原生命令调用插件级辅助方法
            if matched_groups:
                instance.set_matched_groups(matched_groups)
            res = await instance.execute()
            if isinstance(res, tuple):
                success = res[0]
                reply = res[1] if len(res) > 1 else None
                stop = res[2] if len(res) > 2 else True
                if isinstance(stop, int):
                    stop = bool(stop)
                return success, reply, stop
            return True, None, True
        finally:
            _context_holder.deactivate_plugin(token)

    async def _run_action(self, action_cls: Type[Any], stream_id: str, **kwargs: Any) -> Tuple[bool, str]:
        from maibot_sdk.compat import _context_holder
        token = _context_holder.activate_plugin(self.ctx.plugin_id)
        try:
            instance = action_cls()
            action_data = kwargs.get("action_data")
            if not isinstance(action_data, dict):
                action_data = {
                    key: value
                    for key, value in kwargs.items()
                    if key in {"prompt", "requested_action"}
                }
            instance.action_data = action_data
            instance.wait_message = kwargs.get("wait_message", "")
            instance.action_reasoning = kwargs.get("action_reasoning", "")
            instance.cycle_timers = kwargs.get("cycle_timers", {})
            instance.thinking_id = kwargs.get("thinking_id", "")
            instance.chat_stream = kwargs.get("chat_stream", None)
            instance.plugin_config = self.get_plugin_config_data()

            raw_action_msg = kwargs.get("action_message", None)
            instance.action_message = to_compat_message(raw_action_msg)

            instance._stream_id = stream_id
            for attr in (
                "chat_id",
                "user_id",
                "message",
                "message_id",
                "platform",
                "group_id",
                "group_name",
                "user_nickname",
                "is_group",
                "target_id",
            ):
                if attr in kwargs:
                    val = kwargs[attr]
                    if attr == "message" and val is not None:
                        val = to_compat_message(val)
                    setattr(instance, attr, val)
            
            instance.ctx = self.ctx
            return await instance.execute()
        finally:
            _context_holder.deactivate_plugin(token)

    def _pick_wait_message(self, kind: str) -> str:
        """从配置里随机取一条等待提示；该提示绕过 replyer，固定文案会出戏。"""
        try:
            candidates = getattr(self.config.wait_notice, f"{kind}_messages", None) or []
        except Exception as exc:
            self._get_logger().warning(f"[GeminiDrawer] 读取{kind}等待提示配置失败: {exc}")
            return ""
        normalized = [str(item).strip() for item in candidates if str(item).strip()]
        return random.choice(normalized) if normalized else ""

    async def _run_media_tool(
        self,
        tool_name: str,
        action_cls: Type[Any],
        stream_id: str,
        wait_kind: str,
        action_data: dict[str, Any],
        **kwargs: Any,
    ) -> dict[str, Any]:
        stream_id = str(stream_id or kwargs.get("chat_id") or "").strip()
        if not stream_id:
            return {
                "name": tool_name,
                "success": False,
                "content": "无法确定目标会话，媒体任务未执行",
                "error": "缺少 stream_id",
            }

        if self._media_is_pending(stream_id):
            # 必须返回失败：宿主只看 success 字段，返回成功会让模型顺着说"已经发了"，
            # 正好复现这次要修的问题。
            reason = "当前会话已有媒体任务正在生成，本次未提交，也没有任何内容被发送。"
            return {
                "name": tool_name,
                "success": False,
                "content": reason,
                "error": reason,
            }

        is_video = tool_name == "gemini_selfie_video"
        if is_video and (self._video_guard_load_error or self._video_failure_until.get(stream_id, 0) > time.monotonic()):
            reason = (
                "上次视频任务已经失败或执行被中断，本次自动重复调用已拦截，未创建新视频任务。"
                "保护期为10分钟；请如实说明本次未确认成功，不要声称已拍好或已发送，"
                "不要自动重试，只有用户在保护期结束后重新明确要求才可再次调用。"
            ) if not self._video_guard_load_error else "视频保护记录读取失败，已暂停新视频任务，请管理员检查。"
            return {"name": tool_name, "success": False, "content": reason, "error": reason,
                    "retryable": False, "generation_status": "not_retried"}

        if tool_name == "gemini_selfie_video":
            now = time.monotonic()
            self._video_delivery_uncertain_until = {
                key: until for key, until in self._video_delivery_uncertain_until.items() if until > now
            }
            if stream_id in self._video_delivery_uncertain_until:
                reason = str(MediaDeliveryUncertain()) + "本次重复调用已拦截，没有创建新的视频任务。"
                return {
                    "name": tool_name, "success": False, "content": reason, "error": reason,
                    "delivery_status": "unknown", "retryable": False,
                }

        remaining = self._media_cooldown_remaining(stream_id)
        if remaining > 0:
            # 跨轮防连发。媒体发完后对话循环不会暂停，下一轮 Planner 往往还在处理
            # 同一条用户消息，会再拍一张——Tool 描述里的软约束挡不住，这里硬拦。
            reason = (
                f"刚刚已经发过一张，冷却中（还需 {remaining:.0f} 秒），本次未提交，"
                "也没有任何内容被发送。不要重复发送，请用文字回应；"
                "只有用户在冷却结束后再次明确要求，才重新调用本工具。"
            )
            self._get_logger().info(
                f"[GeminiDrawer] {tool_name} 命中防连发冷却，剩余 {remaining:.1f} 秒，已拒绝本次调用"
            )
            return {
                "name": tool_name,
                "success": False,
                "content": reason,
                "error": reason,
            }

        self._begin_media_task(stream_id)
        completed_success = False
        delivery_unknown = False
        if is_video:
            # 先落盘再生成：即使运行时在失败返回前重启，也不能再次创建任务。
            self._video_failure_until[stream_id] = time.monotonic() + VIDEO_COMMAND_TIMEOUT_MS / 1000 + _VIDEO_DELIVERY_GUARD_SECONDS
        try:
            if is_video and not await self._save_video_guards():
                reason = "视频保护记录保存失败，未创建视频任务，禁止自动重试。"
                return {"name": tool_name, "success": False, "content": reason, "error": reason, "retryable": False}
            success, message = await self._run_action(
                action_cls,
                stream_id,
                action_data=action_data,
                wait_message=self._pick_wait_message(wait_kind),
                **kwargs,
            )
            if isinstance(message, MediaDeliveryUncertain):
                delivery_unknown = True
                self._video_delivery_uncertain_until[stream_id] = time.monotonic() + _VIDEO_DELIVERY_GUARD_SECONDS
                if len(self._video_delivery_uncertain_until) > _MEDIA_COOLDOWN_MAX_ENTRIES:
                    oldest = min(self._video_delivery_uncertain_until, key=self._video_delivery_uncertain_until.get)
                    self._video_delivery_uncertain_until.pop(oldest, None)
                return {
                    "name": tool_name, "success": False, "content": str(message), "error": str(message),
                    "delivery_status": "unknown", "retryable": False,
                }
            completed_success = bool(success)
            if success:
                # 只在真正发出去之后才起算冷却，生成失败时用户应该能立刻重试。
                self._mark_media_sent(stream_id)
            result = {
                "name": tool_name,
                "success": bool(success),
                "content": str(message or ""),
            }
            if not success:
                if is_video:
                    result["retryable"] = False
                    result["content"] += "；本次视频请求已结束，10分钟内禁止自动再次调用或重新生成，请等待用户重新明确要求。"
                result["error"] = str(message or "媒体任务执行失败")
            return result
        finally:
            if is_video:
                if completed_success or delivery_unknown:
                    self._video_failure_until.pop(stream_id, None)
                else:
                    self._video_failure_until[stream_id] = time.monotonic() + _VIDEO_DELIVERY_GUARD_SECONDS
                await self._save_video_guards()
            self._end_media_task(stream_id)

    # ── 用户与绘图指令 ──

    @Command("gemini_custom_draw", description=CustomDrawCommand.command_description, pattern=CustomDrawCommand.command_pattern, timeout_ms=DRAW_COMMAND_TIMEOUT_MS)
    async def handle_custom_draw(self, stream_id: str = "", message: Any = None, **kwargs: Any):
        return await self._run_command(CustomDrawCommand, stream_id, message, kwargs.get("matched_groups"))

    @Command("gemini_text_draw", description=TextToImageCommand.command_description, pattern=TextToImageCommand.command_pattern, timeout_ms=DRAW_COMMAND_TIMEOUT_MS)
    async def handle_text_draw(self, stream_id: str = "", message: Any = None, **kwargs: Any):
        return await self._run_command(TextToImageCommand, stream_id, message, kwargs.get("matched_groups"))

    @Command("gemini_text_preset_draw", description=TextPresetDrawCommand.command_description, pattern=TextPresetDrawCommand.command_pattern, timeout_ms=DRAW_COMMAND_TIMEOUT_MS)
    async def handle_text_preset_draw(self, stream_id: str = "", message: Any = None, **kwargs: Any):
        return await self._run_command(TextPresetDrawCommand, stream_id, message, kwargs.get("matched_groups"))

    @Command("gemini_universal_prompt", description=UniversalPromptCommand.command_description, pattern=UniversalPromptCommand.command_pattern, timeout_ms=DRAW_COMMAND_TIMEOUT_MS)
    async def handle_universal_prompt(self, stream_id: str = "", message: Any = None, **kwargs: Any):
        return await self._run_command(UniversalPromptCommand, stream_id, message, kwargs.get("matched_groups"))

    @Command("gemini_multi_image_draw", description=MultiImageDrawCommand.command_description, pattern=MultiImageDrawCommand.command_pattern, timeout_ms=DRAW_COMMAND_TIMEOUT_MS)
    async def handle_multi_image_draw(self, stream_id: str = "", message: Any = None, **kwargs: Any):
        return await self._run_command(MultiImageDrawCommand, stream_id, message, kwargs.get("matched_groups"))

    @Command("gemini_random_draw", description=RandomPromptDrawCommand.command_description, pattern=RandomPromptDrawCommand.command_pattern, timeout_ms=DRAW_COMMAND_TIMEOUT_MS)
    async def handle_random_draw(self, stream_id: str = "", message: Any = None, **kwargs: Any):
        return await self._run_command(RandomPromptDrawCommand, stream_id, message, kwargs.get("matched_groups"))

    @Command("gemini_random_text_draw", description=RandomTextDrawCommand.command_description, pattern=RandomTextDrawCommand.command_pattern, timeout_ms=DRAW_COMMAND_TIMEOUT_MS)
    async def handle_random_text_draw(self, stream_id: str = "", message: Any = None, **kwargs: Any):
        return await self._run_command(RandomTextDrawCommand, stream_id, message, kwargs.get("matched_groups"))

    @Command("gemini_video_generate", description=VideoGenerateCommand.command_description, pattern=VideoGenerateCommand.command_pattern, timeout_ms=VIDEO_COMMAND_TIMEOUT_MS)
    async def handle_video_generate(self, stream_id: str = "", message: Any = None, **kwargs: Any):
        return await self._run_command(VideoGenerateCommand, stream_id, message, kwargs.get("matched_groups"))

    @Command("gemini_text_to_video", description=TextToVideoCommand.command_description, pattern=TextToVideoCommand.command_pattern, timeout_ms=VIDEO_COMMAND_TIMEOUT_MS)
    async def handle_text_to_video(self, stream_id: str = "", message: Any = None, **kwargs: Any):
        return await self._run_command(TextToVideoCommand, stream_id, message, kwargs.get("matched_groups"))

    @Command("gemini_help", description=HelpCommand.command_description, pattern=HelpCommand.command_pattern)
    async def handle_help(self, stream_id: str = "", message: Any = None, **kwargs: Any):
        return await self._run_command(HelpCommand, stream_id, message, kwargs.get("matched_groups"))

    # ── 管理员指令 ──

    @Command("gemini_channel_add_key", description=ChannelAddKeyCommand.command_description, pattern=ChannelAddKeyCommand.command_pattern)
    async def handle_channel_add_key(self, stream_id: str = "", message: Any = None, **kwargs: Any):
        return await self._run_command(ChannelAddKeyCommand, stream_id, message, kwargs.get("matched_groups"))

    @Command("gemini_channel_list_keys", description=ChannelListKeysCommand.command_description, pattern=ChannelListKeysCommand.command_pattern)
    async def handle_channel_list_keys(self, stream_id: str = "", message: Any = None, **kwargs: Any):
        return await self._run_command(ChannelListKeysCommand, stream_id, message, kwargs.get("matched_groups"))

    @Command("gemini_channel_reset_key", description=ChannelResetKeyCommand.command_description, pattern=ChannelResetKeyCommand.command_pattern)
    async def handle_channel_reset_key(self, stream_id: str = "", message: Any = None, **kwargs: Any):
        return await self._run_command(ChannelResetKeyCommand, stream_id, message, kwargs.get("matched_groups"))

    @Command("gemini_channel_delete_key", description=ChannelDeleteKeyCommand.command_description, pattern=ChannelDeleteKeyCommand.command_pattern)
    async def handle_channel_delete_key(self, stream_id: str = "", message: Any = None, **kwargs: Any):
        return await self._run_command(ChannelDeleteKeyCommand, stream_id, message, kwargs.get("matched_groups"))

    @Command("gemini_channel_set_key_error_limit", description=ChannelSetKeyErrorLimitCommand.command_description, pattern=ChannelSetKeyErrorLimitCommand.command_pattern)
    async def handle_channel_set_key_error_limit(self, stream_id: str = "", message: Any = None, **kwargs: Any):
        return await self._run_command(ChannelSetKeyErrorLimitCommand, stream_id, message, kwargs.get("matched_groups"))

    @Command("gemini_channel_update_model", description=ChannelUpdateModelCommand.command_description, pattern=ChannelUpdateModelCommand.command_pattern)
    async def handle_channel_update_model(self, stream_id: str = "", message: Any = None, **kwargs: Any):
        return await self._run_command(ChannelUpdateModelCommand, stream_id, message, kwargs.get("matched_groups"))

    @Command("gemini_add_prompt", description=AddPromptCommand.command_description, pattern=AddPromptCommand.command_pattern)
    async def handle_add_prompt(self, stream_id: str = "", message: Any = None, **kwargs: Any):
        return await self._run_command(AddPromptCommand, stream_id, message, kwargs.get("matched_groups"))

    @Command("gemini_delete_prompt", description=DeletePromptCommand.command_description, pattern=DeletePromptCommand.command_pattern)
    async def handle_delete_prompt(self, stream_id: str = "", message: Any = None, **kwargs: Any):
        return await self._run_command(DeletePromptCommand, stream_id, message, kwargs.get("matched_groups"))

    @Command("gemini_view_prompt", description=ViewPromptCommand.command_description, pattern=ViewPromptCommand.command_pattern)
    async def handle_view_prompt(self, stream_id: str = "", message: Any = None, **kwargs: Any):
        return await self._run_command(ViewPromptCommand, stream_id, message, kwargs.get("matched_groups"))

    @Command("gemini_modify_prompt", description=ModifyPromptCommand.command_description, pattern=ModifyPromptCommand.command_pattern)
    async def handle_modify_prompt(self, stream_id: str = "", message: Any = None, **kwargs: Any):
        return await self._run_command(ModifyPromptCommand, stream_id, message, kwargs.get("matched_groups"))

    @Command("gemini_add_channel", description=AddChannelCommand.command_description, pattern=AddChannelCommand.command_pattern)
    async def handle_add_channel(self, stream_id: str = "", message: Any = None, **kwargs: Any):
        return await self._run_command(AddChannelCommand, stream_id, message, kwargs.get("matched_groups"))

    @Command("gemini_delete_channel", description=DeleteChannelCommand.command_description, pattern=DeleteChannelCommand.command_pattern)
    async def handle_delete_channel(self, stream_id: str = "", message: Any = None, **kwargs: Any):
        return await self._run_command(DeleteChannelCommand, stream_id, message, kwargs.get("matched_groups"))

    @Command("gemini_toggle_channel", description=ToggleChannelCommand.command_description, pattern=ToggleChannelCommand.command_pattern)
    async def handle_toggle_channel(self, stream_id: str = "", message: Any = None, **kwargs: Any):
        return await self._run_command(ToggleChannelCommand, stream_id, message, kwargs.get("matched_groups"))

    @Command("gemini_list_channels", description=ListChannelsCommand.command_description, pattern=ListChannelsCommand.command_pattern)
    async def handle_list_channels(self, stream_id: str = "", message: Any = None, **kwargs: Any):
        return await self._run_command(ListChannelsCommand, stream_id, message, kwargs.get("matched_groups"))

    @Command("gemini_channel_set_stream", description=ChannelSetStreamCommand.command_description, pattern=ChannelSetStreamCommand.command_pattern)
    async def handle_channel_set_stream(self, stream_id: str = "", message: Any = None, **kwargs: Any):
        return await self._run_command(ChannelSetStreamCommand, stream_id, message, kwargs.get("matched_groups"))

    @Command("gemini_channel_set_video", description=ChannelSetVideoCommand.command_description, pattern=ChannelSetVideoCommand.command_pattern)
    async def handle_channel_set_video(self, stream_id: str = "", message: Any = None, **kwargs: Any):
        return await self._run_command(ChannelSetVideoCommand, stream_id, message, kwargs.get("matched_groups"))

    @Command("gemini_channel_set_response_format", description=ChannelSetResponseFormatCommand.command_description, pattern=ChannelSetResponseFormatCommand.command_pattern)
    async def handle_channel_set_response_format(self, stream_id: str = "", message: Any = None, **kwargs: Any):
        return await self._run_command(ChannelSetResponseFormatCommand, stream_id, message, kwargs.get("matched_groups"))

    @Command("gemini_channel_set_protocol", description=ChannelSetProtocolCommand.command_description, pattern=ChannelSetProtocolCommand.command_pattern)
    async def handle_channel_set_protocol(self, stream_id: str = "", message: Any = None, **kwargs: Any):
        return await self._run_command(ChannelSetProtocolCommand, stream_id, message, kwargs.get("matched_groups"))

    @Command("gemini_sync_banana", description=SyncBananaPromptsCommand.command_description, pattern=SyncBananaPromptsCommand.command_pattern)
    async def handle_sync_banana(self, stream_id: str = "", message: Any = None, **kwargs: Any):
        return await self._run_command(SyncBananaPromptsCommand, stream_id, message, kwargs.get("matched_groups"))

    @Command("gemini_toggle_banana_restricted", description=ToggleBananaRestrictedCommand.command_description, pattern=ToggleBananaRestrictedCommand.command_pattern)
    async def handle_toggle_banana_restricted(self, stream_id: str = "", message: Any = None, **kwargs: Any):
        return await self._run_command(ToggleBananaRestrictedCommand, stream_id, message, kwargs.get("matched_groups"))

    @Command("gemini_search_banana_prompts", description=BananaPromptSearchCommand.command_description, pattern=BananaPromptSearchCommand.command_pattern)
    async def handle_search_banana_prompts(self, stream_id: str = "", message: Any = None, **kwargs: Any):
        return await self._run_command(BananaPromptSearchCommand, stream_id, message, kwargs.get("matched_groups"))

    # ── AI Tools ──

    @Tool(
        "gemini_generate_image",
        description=(
            "根据用户的明确要求生成并自行发送图片。适用于'画一张''生成图片''帮我画'等视觉请求，"
            "不适用于文字人设、故事或仅讨论图片。用户说'生成人设''写个人设'通常指文字角色设定而非图片，"
            "除非明确提到'画'或'图'；用户让别人或其他 AI 去做某事属于讨论，不是对你的绘图指令。"
            f"遇到 {_COMMAND_HINT} 等命令时不要调用。"
            "工具会先发送等待提示，然后一直等待到图片真正发送成功或明确失败才返回；调用本工具时不要在同一轮"
            "同时调用 reply，也不要在工具成功返回前声称图片已经发送或让用户查收。"
            "不要连续触发：如果刚刚已经发送过图片或正在生成中，即使话题还在继续也不要再次调用，"
            "除非用户在收到图片之后又一次明确提出新的绘图要求。"
        ),
        parameters={
            "prompt": {
                "type": "string",
                "description": "详细的图片描述，包括主体、风格、内容、构图和氛围",
                "required": True,
            }
        },
        timeout_ms=DRAW_COMMAND_TIMEOUT_MS
    )
    async def handle_generate_image(
        self, prompt: str = "", stream_id: str = "", **kwargs: Any
    ) -> dict[str, Any]:
        return await self._run_media_tool(
            "gemini_generate_image",
            ImageGenerateAction,
            stream_id,
            "image",
            {"prompt": prompt},
            **kwargs,
        )

    @Tool(
        "gemini_selfie",
        description=(
            "基于已配置的人设底图生成并自行发送角色自拍。当用户明确要求看你的照片、自拍或长什么样时使用。"
            "工具会先发送正在准备的提示，并等待自拍图片真正发送成功或明确失败才返回。"
            "用户指定了具体要求时完整保留其服装、动作、姿势和场景；用户只泛泛说‘发张自拍’‘看看照片’时，"
            "优先结合当前时段、季节、你的人设状态与刚聊的话题在 requested_action 中现场构思一个当下合理的自拍画面"
            "（只写画面氛围，不写具体年月日数字，也不写外貌和画风）；实在不想指定时可留空由插件随机兜底。"
            "调用本工具时不要同轮调用 reply，也不要提前说'已经发了''拍好了'或让用户查收。"
            "不要连续发：如果刚刚已经发送过自拍或正在生成中，即使用户还在夸奖或聊这张照片也不要再拍一张，"
            "只用文字回应即可；除非用户在收到照片之后又一次明确要求再来一张。"
        ),
        parameters={
            "requested_action": {
                "type": "string",
                "description": (
                    "完整自拍场景描述，只写服装、动作、姿势、表情、构图和场景"
                    "（如‘穿女仆装对镜自拍比心’‘傍晚在家戴耳机对着镜头随手自拍’）。"
                    "用户有具体要求时完整保留，全身照需明确写出全身构图；用户未指定具体要求时，优先结合当前时段、季节、人设与聊天话题现构思一个贴合当下的日常自拍（不要写具体年月日数字），"
                    "实在不想指定再传空字符串。人物外貌、发型发色和画风完全由人设底图决定，不要自行编造外貌、发型或额外指定画风"
                ),
                "required": False,
            }
        },
        timeout_ms=DRAW_COMMAND_TIMEOUT_MS
    )
    async def handle_selfie(
        self, requested_action: str = "", stream_id: str = "", **kwargs: Any
    ) -> dict[str, Any]:
        return await self._run_media_tool(
            "gemini_selfie",
            SelfieGenerateAction,
            stream_id,
            "selfie",
            {"requested_action": requested_action},
            **kwargs,
        )

    @Tool(
        _SELF_IMAGE_TOOL,
        description=(
            "比对聊天图片和人设底图，辨认自己。附图或引用图问‘这是你吗’‘像不像你’，"
            "或点名、调侃、晒同人图暗示图中是你时，先调用再认领或否认。"
            "即使只是发图，人物与你明显相似时也可主动确认。无关图片、单纯求自拍或绘图跳过。"
            "等结果返回后自行决定是否回复，不确定就别断言。"
        ),
        parameters={
            "message_id": {
                "type": "string",
                "description": "聊天上下文中附有待判断图片的 msg_id。引用图片时优先填写图片所在消息的 msg_id，也可填写带引用的提问消息 ID。",
                "required": True,
            },
            "image_index": {
                "type": "integer",
                "description": "同一条消息有多张图片时，选择用户问的那张，第一张填 0。未指明时看第一张。",
                "required": False,
            },
        },
        timeout_ms=25000,
    )
    async def handle_identify_self(
        self, message_id: str = "", image_index: int = 0, stream_id: str = "", **kwargs: Any
    ) -> dict[str, Any]:
        def unavailable(reason: str) -> dict[str, Any]:
            return {"name": _SELF_IMAGE_TOOL, "success": False, "content": reason, "error": reason, "retryable": False}

        stream_id = str(stream_id or kwargs.get("chat_id") or "").strip()
        if not stream_id or not isinstance(message_id, str) or not message_id.strip():
            return unavailable("没有找到要辨认的消息，请附上图片或引用那张图。")
        if type(image_index) is not int or image_index < 0:
            return unavailable("没有找到指定的图片序号。")
        if not self.config.plugin.enabled or not self.config.selfie.enable:
            return unavailable("当前没有开启人设自拍。")

        if not self._can_identify(kwargs.get("group_id"), kwargs.get("user_id")):
            return unavailable("当前会话无法使用自拍识图。")

        reference = self._reference_path()
        proxy = self.config.proxy.proxy_url if self.config.proxy.enable else None
        try:
            async with asyncio.timeout(20):
                raw = await self.ctx.message.get_by_id(message_id.strip(), stream_id=stream_id, include_binary_data=True)
                if not isinstance(raw, dict):
                    return unavailable("没有找到要辨认的消息，请重新附上那张图。")
                message = to_compat_message(raw)
                candidate = await resolve_message_image_at(message, image_index, proxy, self.ctx.logger, self.ctx)
                if candidate is None:
                    return unavailable("没有取到要辨认的那张图片，请重新附图。")
                verdict, cached = await self._persona_matcher.match(
                    reference, candidate, self.config.selfie.decision_model, proxy
                )
                self.ctx.logger.info("[GeminiDrawer] 自拍识图 %s，判定：%s", "命中缓存" if cached else "完成", verdict)
        except FileNotFoundError:
            return unavailable("没有找到人设底图，暂时无法比对。")
        except Exception as exc:
            detail = f"HTTP {exc.response.status_code}" if isinstance(exc, httpx.HTTPStatusError) else type(exc).__name__
            self.ctx.logger.warning("[GeminiDrawer] 自拍识图失败: %s", detail)
            return unavailable("这次没能完成图片比对，暂时无法确认。")
        return {"name": _SELF_IMAGE_TOOL, "success": True, "content": VERDICT_TEXT[verdict], "verdict": verdict}

    @Tool(
        "gemini_selfie_video",
        description=(
            "基于已配置的人设底图生成并自行发送角色视频。当用户明确要求看你的视频、动态或动作时使用。"
            "工具会先发送正在准备的提示，并等待视频真正发送成功或明确失败才返回。"
            "用户有具体要求时保留其动作与场景；用户只泛泛要看视频时，可结合当下聊天气氛在 requested_action 中构思一个"
            "适合 5 秒的简洁自然动作（不写外貌和画风），实在不想指定时可留空由插件随机兜底。"
            "调用本工具时不要同轮调用 reply，也不要在成功返回前声称视频已经发送或让用户查收。"
            "不要连续发：如果刚刚已经发送过视频或正在生成中，即使话题还在继续也不要再录一段，"
            "只用文字回应即可；除非用户在收到视频之后又一次明确要求。"
        ),
        parameters={
            "requested_action": {
                "type": "string",
                "description": (
                    "适合 5 秒图生视频的简洁动作与表情描述（如‘对着镜头微笑挥手’‘歪头眨眼比耶’）。"
                    "用户未指定时可结合当下气氛构思一个自然连贯的小动作，或传空字符串由插件随机兜底；"
                    "人物外貌与画风由人设底图决定，不要堆砌过多复杂切换或改写外貌画风"
                ),
                "required": False,
            }
        },
        timeout_ms=VIDEO_COMMAND_TIMEOUT_MS
    )
    async def handle_selfie_video(
        self, requested_action: str = "", stream_id: str = "", **kwargs: Any
    ) -> dict[str, Any]:
        return await self._run_media_tool(
            "gemini_selfie_video",
            SelfieVideoAction,
            stream_id,
            "video",
            {"requested_action": requested_action},
            **kwargs,
        )


def create_plugin() -> GeminiDrawerPlugin:
    return GeminiDrawerPlugin()
