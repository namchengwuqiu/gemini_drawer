"""
Gemini Drawer 绘图命令模块

本模块包含所有用户可用的绘图命令，均继承自 BaseDrawCommand：

CustomDrawCommand (/bnn):
    自定义 Prompt 绘图命令
    - 命令格式：/bnn <自定义提示词>
    - 允许用户直接输入任意 prompt 进行绘图
    - 需要配合图片使用（回复/发送/头像）

TextToImageCommand (/绘图):
    文生图命令
    - 命令格式：/绘图 <描述词>
    - 根据文字描述直接生成图片
    - 不需要源图片（allow_text_only=True）

UniversalPromptCommand (/+ 指令名):
    通用动态绘图指令
    - 命令格式：/+ <预设名称>
    - 使用管理员预先配置的提示词预设进行绘图
    - 支持动态添加新的绘图风格

TextPresetDrawCommand (/文生图+名称):
    只允许文生图预设，忽略所有参考图。

MultiImageDrawCommand (/多图):
    多图生图命令
    - 命令格式：/多图 <自定义提示词> 或 /多图+<预设名称>
    - 需要至少两张参考图，预设仅限已识别为多图的词条

每个命令通过重写 get_prompt() 方法来定义如何解析用户输入并生成提示词。
"""
import asyncio
import re
from typing import Tuple, Optional
from .base_commands import BaseDrawCommand, BaseMultiImageDrawCommand, BaseVideoCommand
from ..core.managers import data_manager
from ..core.prompt_references import preset_command
from ..utils import logger

#: 这些前缀由专门的 Command 处理，Action 不应重复触发，工具描述也由它生成。
#: 新增绘图命令时必须同步维护这里（tests/test_actions_prefixes.py 有回归约束）。
DRAW_COMMAND_PREFIXES: Tuple[str, ...] = (
    "/绘图", "＃绘图", "/文生图+", "/多图", "/bnn", "/+",
    "/随机", "/随机绘图", "/随机文生图", "/文生图随机", "/图生视频", "/文生视频",
)

class CustomDrawCommand(BaseDrawCommand):
    command_name: str = "gemini_custom_draw"
    command_description: str = "使用自定义Prompt进行AI绘图"
    command_pattern: str = r".*/bnn.*"
    
    async def get_prompt(self) -> Optional[str]:
        cleaned_message = re.sub(r'\[CQ:.*?\]', '', self.message.raw_message).strip()
        command_pattern = "/bnn"
        command_pos = cleaned_message.find(command_pattern)
        
        if command_pos == -1:
            await self.send_text("❌ 未找到 /bnn 指令。")
            return None
            
        prompt_text = cleaned_message[command_pos + len(command_pattern):].strip()
        if not prompt_text:
            await self.send_text("❌ 自定义指令(/bnn)内容不能为空。")
            return None
            
        return prompt_text

class TextToImageCommand(BaseDrawCommand):
    command_name: str = "gemini_text_draw"
    command_description: str = "文生图：根据文字描述生成图片 (格式: /绘图 描述词)"
    command_pattern: str = r".*(?:^|\s)/绘图.*"
    allow_text_only: bool = True

    async def get_prompt(self) -> Optional[str]:
        msg = self.message.raw_message
        match = re.search(r"(?:^|\s)/绘图\s*(.*)", msg, re.DOTALL)
        if not match:
            return None
        prompt = match.group(1).strip()
        
        if not prompt:
            await self.send_text("❌ 请输入绘图描述！\n例如：`/绘图 一只可爱的小猫`")
            return None
        return prompt


async def _resolve_presets(command: BaseDrawCommand, name: str) -> dict[str, tuple[str, int]]:
    return await asyncio.to_thread(
        data_manager.resolve_presets, name,
        include_gallery=command.get_config("behavior.enable_gallery_prompts", True),
        include_banana=command.get_config("behavior.enable_banana_prompts", True),
        show_restricted=command.get_config("behavior.show_restricted", False),
    )


class TextPresetDrawCommand(BaseDrawCommand):
    command_name: str = "gemini_text_preset_draw"
    command_description: str = "文生图预设：使用 /文生图+名称，忽略附图、回复和头像"
    command_pattern: str = r".*(?:^|[\s\]])/文生图[+].*"
    allow_text_only: bool = True

    async def collect_images(self) -> list[bytes]:
        return []

    async def get_prompt(self) -> Optional[str]:
        text = re.sub(r"\[CQ:.*?\]", "", self.message.raw_message)
        match = re.search(r"(?:^|[\s\]])/文生图\+(.*)", text, re.DOTALL)
        if not match:
            return None
        name = match.group(1).strip()
        if not name:
            await self.send_text("❌ 请输入预设名称，例如 /文生图+名称。")
            return None

        prompts = await _resolve_presets(self, name)
        if not prompts:
            await self.send_text(f"❌ 未找到提示词: {name}\n请在绘图管理页查看可用名称。")
            return None
        if len(prompts) > 1:
            choices = [key for key, (_, refs) in prompts.items() if refs == 0]
            if not choices:
                await self.send_text(f"「{name}」的同名词条中没有文生图预设，请在绘图管理页查看对应指令。")
                return None
            options = "\n".join(f"▪️ /文生图+{key}" for key in choices[:20])
            more = f"\n还有 {len(choices) - 20} 条，请在绘图管理页查看。" if len(choices) > 20 else ""
            await self.send_text(f"存在同名词条，请使用编号选择文生图预设：\n{options}{more}")
            return None

        key, (content, refs) = next(iter(prompts.items()))
        if refs:
            await self.send_text(f"该预设至少需要 {refs} 张参考图，请使用 {preset_command(key, refs)} 并附图。")
            return None
        return content


class UniversalPromptCommand(BaseDrawCommand):
    command_name: str = "gemini_universal_prompt"
    command_description: str = "通用动态绘图指令 (格式: /+ 指令名)"
    command_pattern: str = r".*(?:^|[\s\]])/[+].*"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.current_prompt_content = None

    async def execute(self) -> Tuple[bool, Optional[str], bool]:
        msg = self.message.raw_message
        logger.info("[Universal] 收到绘图指令")
        
        match = re.search(r"(?:^|[\s\]])/\+\s*(.+?)(?:$|\s*\[)", msg)
        if not match:
            return False, None, False
        
        cmd_name = match.group(1).strip()
        prompts = await _resolve_presets(self, cmd_name)
        
        if not prompts:
            logger.info("[Universal] 未找到提示词")
            await self.send_text(f"❌ 未找到指令: {cmd_name}\n请在绘图管理页查看可用名称；同名词条请带上末尾数字。")
            return True, f"未找到指令: {cmd_name}", False

        if len(prompts) > 1:
            choices = "\n".join(f"▪️ /+{name}" for name in list(prompts)[:20])
            more = f"\n还有 {len(prompts) - 20} 条，请在绘图管理页查看。" if len(prompts) > 20 else ""
            await self.send_text(f"找到多个同名词条，请使用编号名称：\n{choices}{more}")
            return True, "提示词同名，请选择编号", True
            
        cmd_name, (self.current_prompt_content, refs) = next(iter(prompts.items()))
        if refs > 1:
            await self.send_text(f"该预设至少需要 {refs} 张参考图，请使用 /多图+{cmd_name} 并附图。")
            return True, "需要多图", True
        self.allow_text_only = refs == 0
        logger.info("[Universal] 找到提示词，准备执行。")
        return await super().execute()

    async def get_prompt(self) -> Optional[str]:
        return self.current_prompt_content

class MultiImageDrawCommand(BaseMultiImageDrawCommand):
    command_name: str = "gemini_multi_image_draw"
    command_description: str = "多图生图：至少附2张图，使用 /多图 描述词 或 /多图+多图预设名称"
    command_pattern: str = r".*/多图.*"

    async def get_prompt(self) -> Optional[str]:
        # 移除 CQ 码以获取纯文本
        cleaned_message = re.sub(r'\[CQ:.*?\]', '', self.message.raw_message).strip()
        command_pattern = "/多图"
        command_pos = cleaned_message.find(command_pattern)
        
        if command_pos == -1:
            await self.send_text("❌ 未找到 /多图 指令。")
            return None
            
        prompt_text = cleaned_message[command_pos + len(command_pattern):].strip()
        
        if not prompt_text:
            await self.send_text("❌ 请输入提示词！\n例如：`/多图 融合这两张图` 或 `/多图+预设名称`")
            return None

        if prompt_text.startswith("+"):
            cmd_name = prompt_text[1:].strip()
            if not cmd_name:
                await self.send_text("❌ 请输入预设名称！\n例如：`/多图+预设名称`，需配合至少2张图片使用。")
                return None

            prompts = await _resolve_presets(self, cmd_name)
            if not prompts:
                await self.send_text(f"❌ 未找到提示词: {cmd_name}\n请在绘图管理页查看可用名称；同名词条请带上末尾数字。")
                return None

            multi_prompts = {
                name: preset for name, preset in prompts.items() if preset[1] > 1
            }
            if not multi_prompts:
                await self.send_text(
                    f"❌ 「{cmd_name}」未被识别为多图预设。请用 `/+{cmd_name}` 调用，"
                    "或用 `/多图 描述词` 自定义多图绘图。"
                )
                return None

            if len(prompts) > 1:
                choices = "\n".join(f"▪️ /多图+{name}" for name in list(multi_prompts)[:20])
                more = f"\n还有 {len(multi_prompts) - 20} 条，请在绘图管理页查看。" if len(multi_prompts) > 20 else ""
                await self.send_text(f"存在同名词条，请使用编号选择多图预设：\n{choices}{more}")
                return None

            cmd_name, (prompt_text, self.min_images) = next(iter(multi_prompts.items()))
            logger.info("[多图] 使用预设提示词")

        return prompt_text


class RandomPromptDrawCommand(BaseDrawCommand):
    """随机绘图命令 - 从预设中随机选择一个提示词进行绘图"""
    command_name: str = "gemini_random_draw"
    command_description: str = "随机绘图：随机抽取单图预设，跳过明确需要多张参考图的提示词"
    command_pattern: str = r".*(?:^|\s)/随机(?:绘图)?(?:$|\s).*"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.selected_prompt_name = None
        self.selected_prompt_content = None

    async def execute(self) -> Tuple[bool, Optional[str], bool]:
        selection = await asyncio.to_thread(
            data_manager.random_preset, 0 if self.allow_text_only else 1,
            include_gallery=self.get_config("behavior.enable_gallery_prompts", True),
            include_banana=self.get_config("behavior.enable_banana_prompts", True),
            show_restricted=self.get_config("behavior.show_restricted", False),
        )
        if not selection:
            if self.allow_text_only:
                await self.send_text("❌ 当前没有可随机使用的文生图预设。可用 /绘图 加描述直接生成。")
                return True, "无文生图预设", True
            await self.send_text("❌ 当前没有单图预设。文生图请用 /随机文生图，多图请用 /多图+名称 并附上参考图。")
            return True, "无单图预设", True

        self.selected_prompt_name, self.selected_prompt_content = selection
        return await super().execute()

    async def get_prompt(self) -> Optional[str]:
        return self.selected_prompt_content

    def get_image_caption(self) -> Optional[str]:
        return self.selected_prompt_name


class RandomTextDrawCommand(RandomPromptDrawCommand):
    command_name: str = "gemini_random_text_draw"
    command_description: str = "随机文生图：只抽取无需参考图的预设，忽略附图、回复和头像"
    command_pattern: str = r".*(?:^|[\s\]])/(?:随机文生图|文生图随机)(?:$|\s|\[).*"
    allow_text_only: bool = True

    async def collect_images(self) -> list[bytes]:
        # allow_text_only 仅关闭头像兜底；本命令连引用图片和 @ 头像也不读取。
        return []


class VideoGenerateCommand(BaseVideoCommand):
    """图生视频命令 - 根据图片和提示词生成视频"""
    command_name: str = "gemini_video_generate"
    command_description: str = "图生视频：根据图片和描述生成视频"
    command_pattern: str = r".*/图生视频.*"
    requires_image: bool = True  # 需要图片输入

    async def get_prompt(self) -> Optional[str]:
        # 移除 CQ 码以获取纯文本
        cleaned_message = re.sub(r'\[CQ:.*?\]', '', self.message.raw_message).strip()
        command_pattern = "/图生视频"
        command_pos = cleaned_message.find(command_pattern)
        
        if command_pos == -1:
            await self.send_text("❌ 未找到 /图生视频 指令。")
            return None
            
        prompt_text = cleaned_message[command_pos + len(command_pattern):].strip()
        
        if not prompt_text:
            await self.send_text("❌ 请输入视频描述！\n例如：`/图生视频 让画面动起来`")
            return None
            
        return prompt_text


class TextToVideoCommand(BaseVideoCommand):
    """文生视频命令 - 根据文字描述生成视频"""
    command_name: str = "gemini_text_to_video"
    command_description: str = "文生视频：根据文字描述生成视频"
    command_pattern: str = r".*/文生视频.*"
    requires_image: bool = False  # 不需要图片输入

    async def get_prompt(self) -> Optional[str]:
        # 移除 CQ 码以获取纯文本
        cleaned_message = re.sub(r'\[CQ:.*?\]', '', self.message.raw_message).strip()
        command_pattern = "/文生视频"
        command_pos = cleaned_message.find(command_pattern)
        
        if command_pos == -1:
            await self.send_text("❌ 未找到 /文生视频 指令。")
            return None
            
        prompt_text = cleaned_message[command_pos + len(command_pattern):].strip()
        
        if not prompt_text:
            await self.send_text("❌ 请输入视频描述！\n例如：`/文生视频 一只可爱的小猫在草地上打滚`")
            return None
            
        return prompt_text
