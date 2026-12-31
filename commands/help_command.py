"""
Gemini Drawer 帮助命令模块

本模块包含帮助信息显示命令：

HelpCommand (/基咪绘图帮助):
    显示插件的完整帮助信息，包括：
    - 插件介绍和使用说明
    - 所有可用的预设绘图风格列表
    - 用户可用的绘图指令说明
    - 管理员专用命令（仅对管理员显示）

帮助信息优先通过注入的 SDK 原生上下文（``ctx.send.forward()``）发送，上下文
不可用时回退兼容层；管理员命令只放在管理员节点里，普通用户节点不再出现
管理员指令（P2-12）。
"""
from typing import Optional, Tuple

from maibot_sdk.compat.base import BaseCommand

from ..config import PLUGIN_DISPLAY_NAME
from ..core.host_bridge import get_plugin_logger
from ..core.managers import data_manager
from ..core.prompt_references import minimum_reference_images, preset_command
from .base_commands import CtxSendMixin

logger = get_plugin_logger("plugin.gemini_drawer")


class HelpCommand(CtxSendMixin, BaseCommand):
    command_name: str = "gemini_help"
    command_description: str = "显示Gemini绘图插件的帮助信息和所有可用指令。"
    command_pattern: str = "/基咪绘图帮助"
    permission: str = "user"

    async def execute(self) -> Tuple[bool, Optional[str], bool]:
        prompts_config = data_manager.get_prompts()
        banana_enabled = self.get_config("behavior.enable_banana_prompts", True)
        banana_show_restricted = self.get_config("behavior.show_restricted", False)
        banana_prompts = data_manager.get_banana_prompts(show_restricted=banana_show_restricted) if banana_enabled else {}
        bot_name = PLUGIN_DISPLAY_NAME

        # 节点1: 标题和介绍
        header_text = "🎨 Gemini 绘图插件帮助 🎨\n"
        header_text += "本插件基于 Google Gemini 系列模型，提供强大的图片二次创作能力。\n"
        header_text += "━━━━━━━━━━━━━━━━━━━━\n"
        header_text += "💡 Tip: 管理员可以使用 /添加提示词 动态添加新指令哦！"

        # 节点2: 用户指令（只列普通用户可用的命令）
        user_text = "✨ 用户指令 ✨\n━━━━━━━━━━━━━━━━━━━━\n"
        user_text += "【绘图指令】\n"
        user_text += "▪️ /绘图 {描述词}: 文生图，根据文字描述生成图片\n"
        user_text += "▪️ /文生图+{预设名称}: 只调用文生图预设，忽略附图、回复和头像\n"
        user_text += "▪️ /bnn {prompt}: 使用你的自定义prompt进行绘图\n"
        user_text += "▪️ /多图 {prompt}: 多图生图，需配合至少2张图片使用\n"
        user_text += "▪️ /多图+{预设名称}: 仅调用识别为多图的预设，需配合至少2张图片使用\n"
        user_text += "▪️ /随机文生图 或 /文生图随机: 随机抽取纯文本预设，不读取头像、附图或回复图片\n"
        user_text += "▪️ /随机 或 /随机绘图: 随机抽取单图预设，跳过明确需要多张参考图的词条\n"
        user_text += "▪️ /图生视频 {描述词}: 图生视频，需配合图片使用\n"
        user_text += "▪️ /文生视频 {描述词}: 文生视频，只需文字描述\n\n"
        user_text += "【使用方法】\n"
        user_text += "1. 回复图片 + 指令\n"
        user_text += "2. @用户 + 指令\n"
        user_text += "3. 发送图片 + 指令\n"
        user_text += "4. 单图预设未附图时使用自己头像"

        if self.get_config("behavior.enable_gallery_prompts", True):
            user_text += "\n\n【提示词画廊】在管理页查编号并复制对应的调用指令"

        if banana_enabled:
            user_text += "\n\n【大香蕉扩展词库】\n"
            user_text += f"▪️ 当前可用 {len(banana_prompts)} 条"
            user_text += "\n▪️ 文生图用 `/文生图+名称`，单图用 `/+名称`，多图用 `/多图+名称`；同名词条自动编号"
            user_text += "\n▪️ 名称与管理页一致，也支持 `/+ 完整名称`"
        else:
            user_text += "\n\n【大香蕉扩展词库】\n▪️ 当前未启用"

        if prompts_config:
            user_text += "\n\n【预设风格】\n"
            sorted_prompts = sorted(prompts_config.keys())
            user_text += "\n".join(
                f"▪️ {preset_command(name, minimum_reference_images(prompts_config[name]))}"
                for name in sorted_prompts
            )

        # 构建原生 send.forward 格式的消息列表
        # 格式参考 hello_world_plugin: {"user_id": "0", "nickname": "xxx", "segments": [{"type": "text", "content": "xxx"}]}
        messages = [
            {"user_id": "0", "nickname": bot_name, "segments": [{"type": "text", "content": header_text}]},
            {"user_id": "0", "nickname": bot_name, "segments": [{"type": "text", "content": user_text}]},
        ]

        # 检查是否为管理员，追加管理员指令节点
        user_id_from_msg = getattr(self.message.message_info.user_info, 'user_id', None)
        admin_list = self.get_config("general.admins", [])
        str_admin_list = [str(admin) for admin in admin_list]
        is_admin = bool(user_id_from_msg) and str(user_id_from_msg) in str_admin_list

        admin_text = ""
        if is_admin:
            admin_text = "🔑 管理员指令 🔑\n━━━━━━━━━━━━━━━━━━━━\n"
            admin_text += "▪️ /渠道添加key: 添加渠道API Key\n"
            admin_text += "▪️ /渠道删除key: 删除渠道API Key\n"
            admin_text += "▪️ /渠道key列表: 查看各渠道Key状态\n"
            admin_text += "▪️ /渠道重置key: 重置指定渠道的Key\n"
            admin_text += "▪️ /渠道设置错误上限: 设置Key的错误禁用上限\n"
            admin_text += "▪️ /添加提示词 {名称}:{prompt}: 动态添加绘图风格\n"
            admin_text += "▪️ /修改提示词 {名称}:{新prompt}: 修改已有绘图风格\n"
            admin_text += "▪️ /删除提示词 {名称}: 删除绘图风格\n"
            admin_text += "▪️ /查看提示词 {名称} 查看本地预设或大香蕉词条全文，支持短名称、编号和完整路径\n"
            admin_text += "▪️ /添加渠道: 添加自定义API渠道（含 Agnes 图片/视频）\n"
            admin_text += "▪️ /删除渠道: 删除自定义API渠道\n"
            admin_text += "▪️ /渠道修改模型: 修改渠道模型\n"
            admin_text += "▪️ /启用渠道: 启用指定渠道\n"
            admin_text += "▪️ /禁用渠道: 禁用指定渠道\n"
            admin_text += "▪️ /渠道设置流式 {名称} {true|false}: 设置渠道是否使用流式请求\n"
            admin_text += "▪️ /渠道设置视频 {名称} {true|false}: 设置渠道是否用于视频生成\n"
            admin_text += "▪️ /渠道设置协议 {名称} {协议|自动}: 显式指定渠道请求协议\n"
            admin_text += "▪️ /渠道设置输出格式 {名称} {url|b64_json|默认}: 设置渠道输出格式\n"
            admin_text += "▪️ /渠道列表: 查看所有渠道状态\n"
            admin_text += "▪️ /渠道同步大香蕉: 手动同步大香蕉扩展词库\n"
            admin_text += "▪️ /大香蕉提示词 {关键词}: 搜索扩展提示词\n"
            admin_text += "▪️ /渠道设置猎奇 开启|关闭: 显示或隐藏大香蕉限制级提示词"
            messages.append({"user_id": "0", "nickname": bot_name, "segments": [{"type": "text", "content": admin_text}]})

        stream_id = self._get_stream_id()
        if not stream_id:
            await self._send_text("❌ 无法获取消息流ID")
            return False, "无法获取stream_id", True

        # 优先使用注入的原生上下文，不再依赖兼容层的上下文持有者（P2-2）
        ctx = getattr(self, "ctx", None)
        if ctx is not None:
            try:
                await ctx.send.forward(messages, stream_id)
                return True, "帮助信息已发送", True
            except Exception as e:
                logger.warning(f"发送帮助转发消息失败，回退纯文本: {e}")

        all_text = header_text + "\n\n" + user_text
        if admin_text:
            all_text += "\n\n" + admin_text
        await self._send_text(all_text)
        return True, "帮助信息已发送", True
