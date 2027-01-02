import asyncio
import base64
from collections import OrderedDict
import random
import re
from pathlib import Path
from typing import Tuple, List, Dict, Optional, Any

from maibot_sdk.compat.base import BaseAction, ActionActivationType

from ..config import (
    DEFAULT_SELFIE_BASE_PROMPT,
    DEFAULT_SELFIE_POLISH_TEMPLATE,
    DEFAULT_SELFIE_VIDEO_BASE_PROMPT,
    DEFAULT_SELFIE_VIDEO_POLISH_TEMPLATE,
    LEGACY_SELFIE_BASE_PROMPT,
)
from ..core.autonomous import polished_status_scene, status_aspect_ratio, status_polish_request
from ..core.budget import (
    DRAW_COMMAND_TIMEOUT_MS,
    HOST_RETURN_MARGIN_SECONDS,
    VIDEO_COMMAND_TIMEOUT_MS,
    VIDEO_HOST_RETURN_MARGIN_SECONDS,
    BudgetExpiredError,
    MediaDeliveryUncertain,
    budgeted_entry,
    current_budget,
    TimeBudget,
)
from ..core.host_bridge import get_plugin_logger

from ..core.endpoints import build_drawing_endpoints
from ..core.image_source import extract_source_image
from ..core.guards import evaluate_access
from ..core.pipeline import run_drawing
from ..core.history import note_image_delivery, start_drawing, track_drawing_entry
from ..providers import DrawRequest
from ..utils import convert_if_gif, download_image, get_image_mime_type, interpret_send_result
from .base_commands import REFERENCE_IMAGE_TIMEOUT_SECONDS
from .draw_commands import DRAW_COMMAND_PREFIXES

logger = get_plugin_logger("plugin.gemini_drawer.action")

#: 这些前缀由专门的 Command 处理，Action 不应重复触发。
#: 与工具描述共用 commands/draw_commands.py 的同一份定义（P2-9）。
COMMAND_PREFIXES = DRAW_COMMAND_PREFIXES

#: 按 (action_name, stream_id) 记录近期抽过的兜底随机动作，避免短期内连抽重复。
_RECENT_RANDOM_ACTIONS: "OrderedDict[Tuple[str, str], List[str]]" = OrderedDict()
_RECENT_RANDOM_ACTIONS_MAX_KEYS = 512


def is_command_message(message: Any) -> bool:
    """检查消息是否是特定绘图指令 (/绘图, /多图, /bnn)，忽略 @mention"""
    if not message:
        return False

    def check_text(text: str) -> bool:
        return bool(text) and text.strip().startswith(COMMAND_PREFIXES)

    try:
        # 1. 尝试基于 Segments 判断 (忽略 At 后的第一个文本段)
        if hasattr(message, 'message_segment'):
            from ..core.image_source import normalize_segments

            for seg in normalize_segments(message.message_segment):
                seg_type = getattr(seg, 'type', None)
                if seg_type == 'at':
                    continue
                if seg_type == 'text':
                    data = getattr(seg, 'data', '')
                    if isinstance(data, str) and data.strip():
                        # 找到第一个非空文本段
                        return check_text(data)
    except Exception:
        pass

    # 2. 回退到基于 plain_text 判断
    try:
        msg_text = getattr(message, 'plain_text', '') or \
                   getattr(message, 'processed_plain_text', '') or \
                   getattr(message, 'display_message', '') or ''
        return check_text(msg_text)
    except Exception:
        return False


class _DrawActionMixin:
    """Action 侧共享的准入校验、绘图与发图逻辑。"""

    def _proxy(self) -> Optional[str]:
        return self.get_config("proxy.proxy_url") if self.get_config("proxy.enable") else None

    def _target_stream_id(self) -> str:
        return str(getattr(self, "_stream_id", "") or self.chat_id or "").strip()

    async def _send_text(self, text: str) -> bool:
        """统一走 ctx.send.text，避免混用已弃用的 BaseAction.send_text()。"""
        # 聊天状态照只分享成功生成的图片，不向聊天发送等待或报错消息。
        if self.action_data.get("autonomous_reply"):
            return False
        message = str(text or "").strip()
        stream_id = self._target_stream_id()
        if not message or not stream_id or not getattr(self, "ctx", None):
            return False
        try:
            await self.ctx.send.text(message, stream_id)
            return True
        except Exception as exc:
            logger.warning(f"发送{self.action_name}文本消息失败: {type(exc).__name__}")
            return False

    async def _send_wait_message(self) -> None:
        await self._send_text(getattr(self, "wait_message", ""))

    async def _send_image_data(self, image_b64: str) -> bool:
        """通过原生发送能力发图，并读取宿主返回的真实发送状态。"""
        stream_id = self._target_stream_id()
        if not stream_id or not getattr(self, "ctx", None):
            return False
        try:
            result = await self.ctx.send.image(
                image_b64,
                stream_id,
                return_details=True,
                sync_to_maisaka_history=True,
            )
        except Exception as exc:
            logger.error(f"图片发送失败: {type(exc).__name__}")
            return False

        return self._interpret_send_result(result)

    @staticmethod
    def _interpret_send_result(result: Any) -> bool:
        """判定 send 能力的返回值是否代表真的发出去了（实现见 utils.response）。"""
        return interpret_send_result(result)

    def _precheck(self, feature: str) -> Optional[Tuple[bool, str]]:
        """统一的 Action 准入校验；返回 None 表示放行。"""
        decision = evaluate_access(
            self.get_config, group_id=self.group_id, user_id=self.user_id
        )
        if not decision.allowed:
            logger.info(f"拒绝执行{feature} Action: {decision.reason}")
            return False, decision.reason

        if is_command_message(self.action_message):
            return False, "检测到指令前缀，忽略Action触发"

        return None

    async def _draw(self, prompt: str, images: List[bytes],
                    budget: Optional[TimeBudget] = None) -> Tuple[List[str], str]:
        # GIF 解码/转换是同步阻塞操作，放到工作线程，避免卡住事件循环。
        images = await asyncio.to_thread(lambda: [convert_if_gif(img) for img in images])
        request = DrawRequest(
            prompt=prompt,
            images=images,
            mime_types=[get_image_mime_type(img) for img in images],
            aspect_ratio=(status_aspect_ratio(self.action_data["requested_action"])
                          if self.action_data.get("autonomous_reply") else getattr(self, "_selfie_ratio", None)),
        )
        return await run_drawing(
            request=request,
            endpoints=(budget.drawing_endpoints if budget is not None and budget.drawing_endpoints is not None
                       else build_drawing_endpoints()),
            proxy=self._proxy(),
            logger=logger,
            debug_mode=self.get_config("behavior.debug_mode", False),
            budget=budget,
            server_error_backoff_seconds=self.get_config("behavior.server_error_backoff_seconds", 1800),
        )

    async def _send_images(self, img_data: List[str],
                           budget: Optional[TimeBudget] = None) -> int:
        """把 pipeline 返回的图片数据发出去，返回成功发送的张数。"""
        proxy = self._proxy()
        sent_count = 0
        # 即使第一张回执丢失也不再尝试投递下一张。
        for raw in (img_data[:1] if self.action_data.get("single_image_only") else img_data):
            if budget is not None and not budget.can_start(minimum=5.0):
                logger.warning("时间预算耗尽，剩余图片不再发送")
                break
            if raw.startswith(('http://', 'https://')):
                timeout = 60.0
                if budget is not None:
                    timeout = budget.stage_timeout(60.0, minimum=5.0)
                downloaded = await download_image(raw, proxy, timeout=timeout)
                image_b64 = base64.b64encode(downloaded).decode('utf-8') if downloaded else None
            elif 'base64,' in raw:
                image_b64 = raw.split('base64,', 1)[1]
            else:
                image_b64 = raw

            if not image_b64:
                continue
            if budget is not None and not budget.can_start(minimum=5.0):
                # 下载可能吃掉大部分预算：真正发送之前再检查一次（F1）。
                logger.warning("时间预算耗尽，剩余图片下载完成但不再发送")
                break
            async def send_image():
                result = await self._send_image_data(
                    image_b64.replace('\n', '').replace('\r', '').replace(' ', '')
                )
                if result and budget:
                    budget.media_sent = True
                await note_image_delivery(image_b64, bool(result))
                return result
            sent = await budget.run(send_image) if budget else await send_image()
            if sent:
                sent_count += 1
            else:
                logger.warning("图片发送接口返回失败，未计入已发送数量")
        return sent_count


class ImageGenerateAction(_DrawActionMixin, BaseAction):
    """
    自然语言绘图 Action
    允许用户通过自然语言描述触发绘图功能
    """

    # === 基本信息 ===
    action_name = "gemini_generate_image"
    action_description = "根据用户的描述生成一张图片。当用户想要绘画、画图、生成图片时使用。"
    activation_type = ActionActivationType.ALWAYS

    # === 功能描述 ===
    action_parameters = {
        "prompt": "详细的图片描述，包括风格、内容、氛围等"
    }

    action_require = [
        "当用户明确表示想要绘画、画图、生成图片、修改图片时使用",
        "适用于'画一张xx'、'生成xx图片'、'帮我画xx'等请求",
        "不适用于用户只是在讨论某个事物，但没有明确表示想要图片的情况",
        "不适用于用户要求生成文字内容（如人设描述、角色设定、故事、文案等），只适用于生成视觉图像",
        "当用户说'生成人设'、'写个人设'、'来个人设'时，通常是指文字角色设定，不是图片，除非明确提到'画'或'图'",
        "用户让别人或AI去做某事（如'叫ai给你生成xx'）属于建议或讨论，不是对本bot的绘图指令，不应触发",
        "如果用户只是说'发张图'但没说发什么，可以尝试生成一张通用的美图",
        "注意：如果遇到 /绘图、/文生图+、/bnn、/多图、/+ 等绘图指令，不要再调用此Action",
        "注意：不要连续触发，如果刚刚已经发送过图片或正在生成中，就不要再次触发此动作，除非用户再次主动要求"
    ]

    associated_types = ["image"]

    @track_drawing_entry
    @budgeted_entry(DRAW_COMMAND_TIMEOUT_MS)
    async def execute(self) -> Tuple[bool, str]:
        """执行绘图动作"""
        blocked = self._precheck("绘图")
        if blocked:
            return blocked

        # 运行时参数在 action_data 中；action_parameters 是类级 schema 描述，不可用于取值
        prompt = (self.action_data.get('prompt') or '').strip()
        if not prompt:
            return False, "没有提供绘图提示词"

        await start_drawing(prompt)
        # 预算先于等待提示建立：等待提示本身也消耗宿主 RPC 时间（F1）。
        budget = current_budget() or TimeBudget.from_rpc_timeout_ms(DRAW_COMMAND_TIMEOUT_MS)
        await self._send_wait_message()
        return await self._draw_and_send(prompt, budget)

    async def _draw_and_send(self, prompt: str,
                             budget: Optional[TimeBudget] = None) -> Tuple[bool, str]:
        logger.info("执行绘图 Action")

        try:
            # 有图则走图生图
            images = []
            if self.action_message and self.action_data.get("use_source_image", True):
                try:
                    # 参考图获取同样受整体预算约束（F1）；预算耗尽时取消本次生成。
                    timeout = REFERENCE_IMAGE_TIMEOUT_SECONDS
                    if budget is not None:
                        timeout = budget.stage_timeout(REFERENCE_IMAGE_TIMEOUT_SECONDS)
                    source = await asyncio.wait_for(
                        extract_source_image(
                            self.action_message, self._proxy(), logger, getattr(self, 'ctx', None)
                        ),
                        timeout=timeout,
                    )
                    if source:
                        logger.info("Action 检测到图片输入，将执行图生图模式。")
                        images.append(source)
                except BudgetExpiredError as e:
                    logger.warning(f"时间预算耗尽，已取消本次生成: {type(e).__name__}")
                    await self._send_text("❌ 生成耗时超出本次处理预算，已取消，请重试。")
                    return False, "生成超时未发送"
                except Exception as e:
                    logger.warning(f"尝试提取图片输入失败: {type(e).__name__}")

            img_data, error = await self._draw(prompt, images, budget=budget)

            if not img_data:
                await self._send_text(f"绘图失败了...\n错误: {error}")
                return False, f"绘图失败: {error}"

            if budget is not None and not budget.can_start(minimum=5.0):
                # 宿主 RPC 随时可能超时；期限耗尽后不得再开始发送。
                logger.warning("时间预算耗尽，已生成但不再发送图片")
                await self._send_text("❌ 生成耗时超出本次处理预算，图片未发送，请重试。")
                return False, "生成超时未发送"

            if await self._send_images(img_data, budget=budget) == 0:
                await self._send_text("图片生成成功，但处理失败。")
                return False, "图片生成成功，但发送失败"

            return True, "图片已经生成并发送"

        except Exception as e:
            logger.error(f"Action 绘图异常: {type(e).__name__}")
            await self._send_text(f"绘图过程中发生了错误: {e}")
            return False, f"绘图过程中发生错误: {e}"


class _SelfieActionBase(_DrawActionMixin, BaseAction):
    """自拍类工具的共享逻辑：底图定位、提示词润色与同步执行。"""

    #: 润色模板的配置键
    polish_template_key: str = "selfie.polish_template"
    polish_template_default: str = ""
    #: 未配置自定义 base_prompt 时的默认身份与画风约束
    default_identity_prompt: str = DEFAULT_SELFIE_BASE_PROMPT
    #: 润色结果的图片/视频引导前缀
    polish_prefix: str = "根据图中人物按以下要求生成图片"
    #: 润色后正文段落标签（图片用“画面要求”，视频用“动态要求”）
    polished_body_label: str = "画面要求"
    #: 当未提供动作且随机池留空时，交由润色模型自由发散的引导句与采样温度
    free_improvise_hint: str = (
        "请自由构思一个具体、生活化且有新鲜感的日常自拍场景（包含自然的服装搭配、具体小动作或小道具、"
        "轻松神态、自拍构图与合适光线），避免千篇一律的泛化动作"
    )
    polish_temperature: float = 0.5
    free_improvise_temperature: float = 0.85
    #: LLM 请求类型标签
    polish_request_type: str = "gemini_drawer.selfie_polish"
    #: 功能名（日志与提示用）
    feature_name: str = "自拍"
    #: 该工具对应组件的 RPC 超时与返回余量（子类可覆写，如视频）
    rpc_timeout_ms: int = DRAW_COMMAND_TIMEOUT_MS
    budget_reserve_seconds: float = HOST_RETURN_MARGIN_SECONDS
    #: 提示词润色的时间上限（会被整体预算进一步收敛）
    POLISH_TIMEOUT_SECONDS: float = 180.0

    async def _polish_with_budget(self, prompt: str, budget: Optional[TimeBudget]) -> str:
        """在整体预算内润色提示词；超时或预算耗尽时回退到原始提示词（F1）。"""
        try:
            timeout = self.POLISH_TIMEOUT_SECONDS
            if budget is not None:
                timeout = budget.stage_timeout(self.POLISH_TIMEOUT_SECONDS)
            return await asyncio.wait_for(self._polish_prompt(prompt), timeout=timeout)
        except (asyncio.TimeoutError, BudgetExpiredError):
            logger.warning(f"{self.feature_name}提示词润色超出时间预算，使用原始提示词")
            return prompt

    def _identity_prompt(self) -> str:
        """Return the configured identity constraint, falling back for legacy blank configs."""
        configured = str(self.get_config("selfie.base_prompt", "") or "").strip()
        return configured or self.default_identity_prompt

    @staticmethod
    def _render_polish_template(template: str, original_prompt: str) -> str:
        """安全替换模板占位符，避免自定义模板中出现其他花括号导致格式化失败。"""
        if "{original_prompt}" in template:
            return template.replace("{original_prompt}", original_prompt)
        return f"{template}\n\n原始要求：{original_prompt}"

    @staticmethod
    def _extract_scene_request(original_prompt: str, identity_prompt: str) -> str:
        """从组合提示词中剥离身份约束前缀，只把纯画面/动作要求交给润色模型。"""
        text = str(original_prompt or "").strip()
        if not identity_prompt:
            return text
        prefix = f"{identity_prompt},"
        if text.startswith(prefix):
            stripped = text[len(prefix):].strip()
            if stripped:
                return stripped
        return text

    def _assemble_polished_prompt(self, polished: str, identity_prompt: str) -> str:
        """统一拼装身份约束与润色结果，确保约束只出现一次。"""
        cleaned = polished.strip()
        if not identity_prompt or identity_prompt in cleaned:
            return f"{self.polish_prefix}：{cleaned}"
        return (
            f"{self.polish_prefix}。\n"
            f"身份与画风约束：{identity_prompt}\n"
            f"{self.polished_body_label}：{cleaned}"
        )

    async def _polish_prompt(self, original_prompt: str) -> str:
        """润色最多尝试三次；全部失败后使用原始提示词。"""
        if not self.get_config("selfie.polish_enable", False):
            return original_prompt
        if not getattr(self, "ctx", None):
            logger.warning("当前上下文不支持模型调用，使用原始提示词")
            return original_prompt

        identity_prompt = self._identity_prompt()
        free_improvise = bool(getattr(self, "_free_improvise", False))
        scene_request = (
            self.free_improvise_hint
            if free_improvise
            else self._extract_scene_request(original_prompt, identity_prompt)
        )
        # 回复只参与润色，关闭润色或润色失败时沿用不含聊天原文的原始画面。
        reply = getattr(self, "action_data", {}).get("autonomous_reply")
        if reply:
            polish_prompt = status_polish_request(scene_request, reply, self.action_data.get("recent_visual_details", ""))
            temperature = 0.8
        else:
            template = self.get_config(self.polish_template_key, "") or self.polish_template_default
            polish_prompt = self._render_polish_template(template, scene_request)
            temperature = self.free_improvise_temperature if free_improvise else self.polish_temperature

        for attempt in range(1, 4):
            try:
                # 单次最多 60 秒；外层整体期限仍可提前取消，不吞掉取消异常。
                async with asyncio.timeout(60.0):
                    model_name = self.get_config("selfie.polish_model", "replyer")
                    available_models = await self.ctx.llm.get_available_models()
                    if model_name not in available_models:
                        logger.warning(f"润色模型 '{model_name}' 不存在，使用原始提示词")
                        return original_prompt

                    logger.info(f"正在润色{self.feature_name}提示词")
                    generate_kwargs = {
                        "prompt": polish_prompt,
                        "task_name": model_name,
                        "request_type": self.polish_request_type,
                        "temperature": temperature,
                        "max_tokens": 4096,
                    }
                    try:
                        # SDK 2.8+ 将 model 定义为具体模型名，任务配置名（如 replyer）
                        # 必须通过 task_name 传递；否则宿主会把 replyer 当成具体模型查找。
                        result = await self.ctx.llm.generate(**generate_kwargs)
                    except TypeError as exc:
                        # 兼容仍使用旧 SDK、且 generate() 不接受 task_name 的宿主：
                        # 旧版的 model 参数语义就是任务名。
                        if "task_name" not in str(exc):
                            raise
                        legacy_kwargs = dict(generate_kwargs)
                        legacy_kwargs.pop("task_name", None)
                        legacy_kwargs["model"] = model_name
                        result = await self.ctx.llm.generate(**legacy_kwargs)

                    response = result.get("response")
                    if result.get("success") and isinstance(response, str) and response.strip():
                        if reply:
                            response = polished_status_scene(scene_request, reply, response)
                        final_prompt = self._assemble_polished_prompt(response, identity_prompt)
                        logger.debug(f"润色完成，共 {len(final_prompt)} 字符")
                        return final_prompt
                    logger.warning(f"润色未返回有效结果（第 {attempt}/3 次）")
            except Exception as exc:
                logger.warning(f"润色提示词时出错（第 {attempt}/3 次）: {type(exc).__name__}")
            if attempt < 3:
                logger.info(f"准备重试{self.feature_name}提示词润色（第 {attempt + 1}/3 次）")

        logger.warning("提示词润色三次均失败，使用原始提示词")
        return original_prompt

    def _reference_image_path(self) -> Optional[Path]:
        """定位人设底图；不存在时返回 None。"""
        image_filename = self.get_config("selfie.reference_image_path")
        path = Path(__file__).parent.parent / "assets" / image_filename
        return path if path.exists() else None

    def _pick_random_action(self, random_pool: List[str]) -> str:
        """从兜底随机池中无重复轮换抽取一条动作；跨轮时避开刚抽过的上一条。"""
        candidates: List[str] = []
        seen = set()
        for item in random_pool or []:
            text = str(item or "").strip()
            if text and text not in seen:
                seen.add(text)
                candidates.append(text)
        if not candidates:
            return ""
        if len(candidates) == 1:
            return candidates[0]

        stream_getter = getattr(self, "_target_stream_id", None)
        stream_key = (stream_getter() if callable(stream_getter) else "") or "__global__"
        bucket_key = (getattr(self, "action_name", self.feature_name), stream_key)
        recent = [item for item in _RECENT_RANDOM_ACTIONS.get(bucket_key, []) if item in seen]
        remaining = [item for item in candidates if item not in recent]

        if remaining:
            chosen = random.choice(remaining)
            recent.append(chosen)
        else:
            last_picked = recent[-1] if recent else ""
            next_round = [item for item in candidates if item != last_picked] or candidates
            chosen = random.choice(next_round)
            recent = [chosen]

        _RECENT_RANDOM_ACTIONS[bucket_key] = recent
        _RECENT_RANDOM_ACTIONS.move_to_end(bucket_key)
        while len(_RECENT_RANDOM_ACTIONS) > _RECENT_RANDOM_ACTIONS_MAX_KEYS:
            _RECENT_RANDOM_ACTIONS.popitem(last=False)
        return chosen

    def _compose_prompt(self, user_action: str, random_pool: List[str], fallback: str) -> str:
        self._free_improvise = False
        cleaned_user_action = str(user_action or "").strip()
        if cleaned_user_action:
            action = cleaned_user_action
            logger.info("使用用户指定的动作")
        else:
            picked = self._pick_random_action(random_pool)
            if picked:
                action = picked
                logger.info("随机选择动作")
            else:
                action = fallback
                self._free_improvise = True
                logger.info("随机池为空，将由润色模型自由构思")

        base_prompt = self._identity_prompt()
        return f"{base_prompt}, {action}" if base_prompt else action

    @track_drawing_entry
    @budgeted_entry(DRAW_COMMAND_TIMEOUT_MS)
    async def _run_generation(self, coro_factory) -> Tuple[bool, str]:
        """统一执行前置校验，并等待媒体生成和发送完成。"""
        blocked = self._precheck(self.feature_name)
        if blocked:
            return blocked

        if not self.get_config("selfie.enable"):
            await self._send_text("虽然很想发，但是管理员没有开启自拍功能哦。")
            return True, "自拍功能未启用"

        if self.action_name == "gemini_selfie":
            await start_drawing(self.action_data.get("requested_action") or "人设自拍")
        ref_image_path = self._reference_image_path()
        if ref_image_path is None:
            await self._send_text("糟糕，我找不到我的底图了，可能被管理员删掉了。")
            logger.warning(
                f"Selfie reference image not found: {self.get_config('selfie.reference_image_path')}"
            )
            return False, "未找到人设底图"

        try:
            user_action = (self.action_data.get("requested_action") or "").strip()
            # 预算先于等待提示建立：等待提示本身也消耗宿主 RPC 时间（F1）。
            budget = current_budget() or TimeBudget.from_rpc_timeout_ms(
                self.rpc_timeout_ms, reserve_seconds=self.budget_reserve_seconds
            )
            await self._send_wait_message()
            return await coro_factory(ref_image_path, user_action, budget)
        except Exception as e:
            logger.error(f"{self.feature_name} Tool Error: {type(e).__name__}")
            await self._send_text(f"处理{self.feature_name}时发生了错误: {e}")
            return False, str(e)


def _wants_full_body(scene: str) -> bool:
    text = re.sub(r"(?:不要|不需要|不用|别|无需|避免|不是)(?:拍|看|来)?全身|全身镜", "", scene)
    return bool(re.search(r"全身|从头到脚|头脚完整|full[ -]?body|head[ -]to[ -]toe", text, re.I))


class SelfieGenerateAction(_SelfieActionBase):
    action_name: str = "gemini_selfie"
    action_description: str = "发送一张自己的自拍照片"

    # 只需要简单的触发词监测，这里描述触发条件，Planner会进行判断
    action_require: List[str] = [
        "当用户明确要求看我的照片、自拍、长什么样时使用",
        "看看你的照片", "发张自拍",
        "注意：不要连续发，如果刚刚已经发送过自拍或正在生成中，就不要再次触发此动作"
    ]
    activation_type: ActionActivationType = ActionActivationType.ALWAYS

    # 参数定义：让 Planner 从用户消息中提取或结合当下语境构思自拍场景
    action_parameters: Dict[str, Any] = {
        "requested_action": (
            "完整自拍场景描述，只写服装、动作、姿势、表情、构图和场景"
            "（如'穿女仆装对镜自拍比心'、'傍晚在家戴耳机对着镜头随手自拍'）。"
            "用户有具体要求时完整保留，全身照需明确写出全身构图；用户未指定具体要求时，优先结合当前时段、季节、人设与聊天话题现构思一个贴合当下的日常自拍（不要写具体年月日数字），"
            "实在不想指定再传空字符串。人物外貌、发型发色和画风完全由人设底图决定，不要自行编造外貌、发型或额外指定画风。"
        )
    }

    feature_name = "自拍"
    default_identity_prompt = DEFAULT_SELFIE_BASE_PROMPT
    polish_template_key = "selfie.polish_template"
    polish_template_default = DEFAULT_SELFIE_POLISH_TEMPLATE
    polish_prefix = "根据图中人物按以下要求生成图片"
    polished_body_label = "画面要求"
    polish_request_type = "gemini_drawer.selfie_polish"

    async def execute(self) -> Tuple[bool, str]:
        return await self._run_generation(self._do_selfie)

    async def _do_selfie(self, ref_image_path: Path, user_action: str,
                         budget: Optional[TimeBudget] = None) -> Tuple[bool, str]:
        try:
            image_bytes = await asyncio.to_thread(ref_image_path.read_bytes)

            full_prompt = self._compose_prompt(
                user_action,
                self.get_config("selfie.random_actions") or [],
                "对着镜头微笑自拍",
            )
            scene = self._extract_scene_request(full_prompt, self._identity_prompt())
            full_body = _wants_full_body(scene)
            self._selfie_ratio = None
            if full_body:
                ratio = re.search(r"(?<!\d)(3:4|9:16|4:3|16:9|1:1)(?!\d)", scene.replace("：", ":"))
                self._selfie_ratio = ratio[1] if ratio else ("4:3" if re.search("横版|横幅|横向|横屏", scene) else "3:4")

            original = full_prompt
            full_prompt = await self._polish_with_budget(original, budget)
            if full_body:
                # 润色可能丢掉景别，甚至改写为冲突的半身镜头。
                if re.search(r"半身|近景|特写|头肩|拍到膝盖|腰部以上|三分之二身", full_prompt):
                    full_prompt = original
                if "从头顶到双脚完整入镜" not in full_prompt:
                    full_prompt += "\n全身构图，从头顶到双脚完整入镜，上下留白，不裁切头部或脚部。"

            logger.info("准备生成自拍")
            img_data, error = await self._draw(full_prompt, [image_bytes], budget=budget)

            if not img_data:
                await self._send_text(f"自拍生成失败了: {error}")
                return False, f"自拍生成失败: {error}"

            if budget is not None and not budget.can_start(minimum=5.0):
                logger.warning("时间预算耗尽，已生成但不再发送自拍")
                await self._send_text("❌ 生成耗时超出本次处理预算，自拍未发送，请重试。")
                return False, "生成超时未发送"

            if await self._send_images(img_data, budget=budget) == 0:
                await self._send_text("自拍生成了，但是处理出错了。")
                return False, "自拍生成成功，但发送失败"

            return True, "自拍已经生成并发送"

        except Exception as e:
            logger.error(f"Selfie Tool Error: {type(e).__name__}")
            await self._send_text(f"处理自拍时发生了错误: {e}")
            return False, f"处理自拍时发生错误: {e}"


class SelfieVideoAction(_SelfieActionBase):
    """
    发送自己的视频动作
    类似自拍功能，但生成视频而非图片
    """
    action_name: str = "gemini_selfie_video"
    action_description: str = "发送一段自己的视频"

    action_require: List[str] = [
        "当用户明确要求看我的视频、动态、动作时使用",
        "发个视频看看", "想看你跳舞", "来段视频",
        "注意：不要连续发，如果刚刚已经发送过视频或正在生成中，就不要再次触发此动作"
    ]
    activation_type: ActionActivationType = ActionActivationType.ALWAYS

    action_parameters: Dict[str, Any] = {
        "requested_action": (
            "适合 5 秒图生视频的简洁动作与表情描述（如'对着镜头微笑挥手'、'歪头眨眼比耶'）。"
            "用户未指定时可结合当下气氛构思一个自然连贯的小动作，或传空字符串由插件随机兜底；"
            "人物外貌与画风由人设底图决定，不要堆砌过多复杂切换或改写外貌画风。"
        )
    }

    feature_name = "自拍视频"
    default_identity_prompt = DEFAULT_SELFIE_VIDEO_BASE_PROMPT
    polish_template_key = "selfie.video_polish_template"
    polish_template_default = DEFAULT_SELFIE_VIDEO_POLISH_TEMPLATE
    polish_prefix = "根据图中人物按以下要求生成视频"
    polished_body_label = "动态要求"
    free_improvise_hint = (
        "请自由构思一个适合 5 秒图生视频的自然日常小动作与微表情（聚焦 1～2 个连贯柔和动作，有鲜活感，避免千篇一律）"
    )
    polish_request_type = "gemini_drawer.selfie_video_polish"

    #: 未定制的默认图片约束：视频场景改用视频专用约束，避免“改变服装和场景”诱导首帧闪烁跳切。
    _DEFAULT_IMAGE_BASE_PROMPTS = frozenset({
        LEGACY_SELFIE_BASE_PROMPT,
        DEFAULT_SELFIE_BASE_PROMPT,
    })

    def _identity_prompt(self) -> str:
        configured = str(self.get_config("selfie.base_prompt", "") or "").strip()
        if not configured or configured in self._DEFAULT_IMAGE_BASE_PROMPTS:
            return self.default_identity_prompt
        return configured

    DEFAULT_VIDEO_ACTIONS = [
        "缓缓转头，露出微笑",
        "轻轻挥手打招呼",
        "眨眼并微微歪头",
        "点头微笑",
        "比耶手势",
    ]

    #: 视频工具使用宿主视频组件的 RPC 上限与返回余量
    rpc_timeout_ms: int = VIDEO_COMMAND_TIMEOUT_MS
    budget_reserve_seconds: float = VIDEO_HOST_RETURN_MARGIN_SECONDS

    async def execute(self) -> Tuple[bool, str]:
        return await self._run_generation(self._do_video)

    async def _do_video(self, ref_image_path: Path, user_action: str,
                        budget: Optional[TimeBudget] = None) -> Tuple[bool, str]:
        try:
            from ..core.endpoints import build_video_endpoints
            from ..core.video import process_video_generation, send_video_media

            image_bytes = await asyncio.to_thread(ref_image_path.read_bytes)

            full_prompt = self._compose_prompt(
                user_action,
                self.get_config("selfie.video_actions", self.DEFAULT_VIDEO_ACTIONS),
                "面向镜头自然微笑并轻微点头",
            )
            full_prompt = await self._polish_with_budget(full_prompt, budget)
            logger.info("准备生成自拍视频")

            endpoints = build_video_endpoints(logger=logger)
            if not endpoints:
                await self._send_text("❌ 没有配置视频生成渠道，无法录制视频。")
                return False, "没有配置视频生成渠道"

            video_data, error = await process_video_generation(
                prompt=full_prompt,
                base64_img=base64.b64encode(image_bytes).decode('utf-8'),
                mime_type=get_image_mime_type(image_bytes),
                endpoints=endpoints,
                proxy=self._proxy(),
                logger=logger,
                debug_mode=self.get_config("behavior.debug_mode", False),
                budget=budget,
            )

            if not video_data:
                await self._send_text(f"视频生成失败了: {error}")
                return False, f"视频生成失败: {error}"

            if budget is not None and not budget.can_start(minimum=5.0):
                logger.warning("时间预算耗尽，已生成但不再发送视频")
                await self._send_text("❌ 生成耗时超出本次处理预算，视频未发送，请重试。")
                return False, "生成超时未发送"

            success, send_error = await send_video_media(
                video_base64=video_data,
                ctx=getattr(self, "ctx", None),
                stream_id=self._target_stream_id(),
                group_id=self.group_id,
                user_id=self.user_id,
                napcat_host=self.get_config("api.napcat_host", "napcat"),
                napcat_port=self.get_config("api.napcat_port", 3033),
                shared_video_dir=self.get_config("api.video_shared_dir", ""),
                logger=logger,
                budget=budget,
            )

            if isinstance(send_error, MediaDeliveryUncertain):
                # 不再发送“失败”提示，避免诱发 Planner 重新生成。
                return False, send_error

            if success:
                await self._send_text("当当当！专门为你拍的视频来啦，快夸夸我！(≧▽≦)✨")
                return True, "自拍视频已经生成并发送"
            else:
                await self._send_text(f"❌ 视频发送失败: {send_error}")
                return False, f"视频发送失败: {send_error}"

        except Exception as e:
            logger.error(f"Selfie Video Tool Error: {type(e).__name__}")
            await self._send_text(f"录制视频时发生了错误: {e}")
            return False, f"录制视频时发生错误: {e}"
