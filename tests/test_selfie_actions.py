"""自拍 Action 的角色一致性提示词回归测试。"""

import asyncio

import pytest

from gemini_drawer.commands.actions import (
    SelfieGenerateAction,
    SelfieVideoAction,
    _RECENT_RANDOM_ACTIONS,
    _SelfieActionBase,
)
from gemini_drawer.config import (
    DEFAULT_SELFIE_BASE_PROMPT,
    DEFAULT_SELFIE_POLISH_TEMPLATE,
    DEFAULT_SELFIE_VIDEO_BASE_PROMPT,
    DEFAULT_SELFIE_VIDEO_POLISH_TEMPLATE,
    LEGACY_SELFIE_BASE_PROMPT,
)


class FakeLlm:
    def __init__(self, response="在海边挥手，半身自拍构图"):
        self.prompt = None
        self.generate_kwargs = None
        self.response = response

    async def get_available_models(self):
        return ["replyer"]

    async def generate(self, **kwargs):
        self.generate_kwargs = kwargs
        self.prompt = kwargs["prompt"]
        return {"success": True, "response": self.response}


class DummySelfie:
    """只挂载提示词相关方法，避免启动完整宿主 Action。"""

    action_name = SelfieGenerateAction.action_name
    default_identity_prompt = SelfieGenerateAction.default_identity_prompt
    polish_template_key = SelfieGenerateAction.polish_template_key
    polish_template_default = SelfieGenerateAction.polish_template_default
    polish_prefix = SelfieGenerateAction.polish_prefix
    polished_body_label = SelfieGenerateAction.polished_body_label
    free_improvise_hint = SelfieGenerateAction.free_improvise_hint
    polish_temperature = SelfieGenerateAction.polish_temperature
    free_improvise_temperature = SelfieGenerateAction.free_improvise_temperature
    polish_request_type = SelfieGenerateAction.polish_request_type
    feature_name = SelfieGenerateAction.feature_name
    _identity_prompt = _SelfieActionBase._identity_prompt
    _render_polish_template = staticmethod(_SelfieActionBase._render_polish_template)
    _extract_scene_request = staticmethod(_SelfieActionBase._extract_scene_request)
    _assemble_polished_prompt = _SelfieActionBase._assemble_polished_prompt
    _pick_random_action = _SelfieActionBase._pick_random_action
    _compose_prompt = _SelfieActionBase._compose_prompt
    _polish_prompt = _SelfieActionBase._polish_prompt

    def __init__(self, response="在海边挥手，半身自拍构图", stream_id="stream-test"):
        self.stream_id = stream_id
        self.values = {
            "selfie.base_prompt": "",
            "selfie.polish_enable": True,
            "selfie.polish_model": "replyer",
            "selfie.polish_template": "",
        }
        self.ctx = type("Ctx", (), {"llm": FakeLlm(response=response)})()

    def _target_stream_id(self):
        return self.stream_id

    def get_config(self, key, default=None):
        return self.values.get(key, default)


class DummySelfieVideo(DummySelfie):
    """只挂载视频自拍提示词相关方法。"""

    action_name = SelfieVideoAction.action_name
    default_identity_prompt = SelfieVideoAction.default_identity_prompt
    polish_template_key = SelfieVideoAction.polish_template_key
    polish_template_default = SelfieVideoAction.polish_template_default
    polish_prefix = SelfieVideoAction.polish_prefix
    polished_body_label = SelfieVideoAction.polished_body_label
    free_improvise_hint = SelfieVideoAction.free_improvise_hint
    polish_request_type = SelfieVideoAction.polish_request_type
    feature_name = SelfieVideoAction.feature_name
    _DEFAULT_IMAGE_BASE_PROMPTS = SelfieVideoAction._DEFAULT_IMAGE_BASE_PROMPTS
    _identity_prompt = SelfieVideoAction._identity_prompt

    def __init__(self, response="对着镜头轻柔挥手微笑，发丝随微风轻动", stream_id="stream-test"):
        super().__init__(response=response, stream_id=stream_id)
        self.values["selfie.video_polish_template"] = ""


def test_legacy_blank_base_prompt_falls_back_to_identity_constraint():
    action = DummySelfie()

    prompt = action._compose_prompt("穿着蓝色外套", [], "对着镜头微笑自拍")

    assert prompt.startswith(DEFAULT_SELFIE_BASE_PROMPT)
    assert "穿着蓝色外套" in prompt


def test_polish_strips_identity_for_llm_and_attaches_constraint_once():
    async def run():
        action = DummySelfie()
        original = action._compose_prompt("在海边挥手", [], "对着镜头微笑自拍")
        result = await action._polish_prompt(original)

        # 润色器只接收纯画面要求，不重复喂入 base_prompt，避免约束在最终提示词中复读两遍。
        assert action.ctx.llm.prompt == DEFAULT_SELFIE_POLISH_TEMPLATE.replace(
            "{original_prompt}", "在海边挥手"
        )
        assert DEFAULT_SELFIE_BASE_PROMPT not in action.ctx.llm.prompt
        assert action.ctx.llm.generate_kwargs["task_name"] == "replyer"
        assert "model" not in action.ctx.llm.generate_kwargs
        assert result.startswith("根据图中人物按以下要求生成图片。")
        assert "身份与画风约束：" in result
        assert "画面要求：在海边挥手，半身自拍构图" in result
        assert result.count(DEFAULT_SELFIE_BASE_PROMPT) == 1

    asyncio.run(run())


def test_polish_does_not_duplicate_when_response_already_contains_identity():
    async def run():
        action = DummySelfie(response=f"{DEFAULT_SELFIE_BASE_PROMPT} 在海边挥手自拍")
        result = await action._polish_prompt("在海边挥手")

        assert result.startswith("根据图中人物按以下要求生成图片：")
        assert result.count(DEFAULT_SELFIE_BASE_PROMPT) == 1

    asyncio.run(run())


def test_polish_template_handles_extra_braces_and_missing_placeholder():
    async def run():
        action = DummySelfie()
        action.values["selfie.polish_template"] = "输出风格如 {scene}，请扩写：{original_prompt}"
        result = await action._polish_prompt("在咖啡店喝拿铁")
        assert action.ctx.llm.prompt == "输出风格如 {scene}，请扩写：在咖啡店喝拿铁"
        assert "在海边挥手，半身自拍构图" in result

        action.values["selfie.polish_template"] = "只润色画面，不解释。"
        await action._polish_prompt("在咖啡店喝拿铁")
        assert "原始要求：在咖啡店喝拿铁" in action.ctx.llm.prompt

    asyncio.run(run())


@pytest.mark.parametrize("base_prompt", ["", LEGACY_SELFIE_BASE_PROMPT, DEFAULT_SELFIE_BASE_PROMPT])
def test_video_selfie_uses_video_identity_constraint_for_default_image_base_prompt(base_prompt):
    async def run():
        action = DummySelfieVideo()
        action.values["selfie.base_prompt"] = base_prompt

        original = action._compose_prompt("轻轻挥手打招呼", [], "面向镜头自然微笑并轻微点头")
        assert original == f"{DEFAULT_SELFIE_VIDEO_BASE_PROMPT}, 轻轻挥手打招呼"

        result = await action._polish_prompt(original)
        assert action.ctx.llm.prompt == DEFAULT_SELFIE_VIDEO_POLISH_TEMPLATE.replace(
            "{original_prompt}", "轻轻挥手打招呼"
        )
        assert result.startswith("根据图中人物按以下要求生成视频。")
        assert f"身份与画风约束：{DEFAULT_SELFIE_VIDEO_BASE_PROMPT}" in result
        assert "动态要求：对着镜头轻柔挥手微笑，发丝随微风轻动" in result
        assert "改变用户要求的动作" not in result

    asyncio.run(run())


def test_video_selfie_preserves_custom_base_prompt():
    async def run():
        action = DummySelfieVideo()
        custom = "保持底图中的同一角色与原有画风"
        action.values["selfie.base_prompt"] = custom

        original = action._compose_prompt("眨眼微笑", [], "面向镜头自然微笑并轻微点头")
        assert original == f"{custom}, 眨眼微笑"

        result = await action._polish_prompt(original)
        assert action.ctx.llm.prompt == DEFAULT_SELFIE_VIDEO_POLISH_TEMPLATE.replace(
            "{original_prompt}", "眨眼微笑"
        )
        assert f"身份与画风约束：{custom}" in result
        assert result.count(custom) == 1

    asyncio.run(run())


class LegacyFakeLlm(FakeLlm):
    """旧 SDK：generate 不接受 task_name，只接受 model 任务别名。"""

    async def generate(self, prompt, model, request_type, temperature, max_tokens):
        self.generate_kwargs = {
            "prompt": prompt,
            "model": model,
            "request_type": request_type,
            "temperature": temperature,
            "max_tokens": max_tokens,
        }
        self.prompt = prompt
        return {"success": True, "response": "旧 SDK 润色结果"}


def test_polish_falls_back_to_legacy_model_argument():
    async def run():
        action = DummySelfie()
        action.ctx = type("Ctx", (), {"llm": LegacyFakeLlm()})()
        result = await action._polish_prompt("在海边挥手")
        assert action.ctx.llm.generate_kwargs["model"] == "replyer"
        assert "task_name" not in action.ctx.llm.generate_kwargs
        assert "旧 SDK 润色结果" in result

    asyncio.run(run())


def test_polish_retries_twice_then_uses_successful_result():
    from unittest.mock import AsyncMock

    async def run():
        action = DummySelfie()
        generate = AsyncMock(side_effect=[
            RuntimeError("[E_TIMEOUT] 请求 cap.call 超时 (30000ms)"),
            TimeoutError("second attempt timed out"),
            {"success": True, "response": "阳台晒太阳，伸懒腰后比心"},
        ])
        action.ctx.llm.generate = generate
        result = await action._polish_prompt("在阳台比心")
        assert generate.await_count == 3
        assert "阳台晒太阳，伸懒腰后比心" in result
        assert DEFAULT_SELFIE_BASE_PROMPT in result
        assert all(call.kwargs["task_name"] == "replyer" for call in generate.await_args_list)

    asyncio.run(run())


def test_polish_stops_after_three_failures():
    from unittest.mock import AsyncMock

    async def run():
        action = DummySelfie()
        generate = AsyncMock(side_effect=RuntimeError("[E_TIMEOUT] 请求超时"))
        action.ctx.llm.generate = generate
        assert await action._polish_prompt("原始提示词") == "原始提示词"
        assert generate.await_count == 3

    asyncio.run(run())


def test_polish_retries_failed_or_blank_results():
    from unittest.mock import AsyncMock

    async def run():
        action = DummySelfie()
        generate = AsyncMock(side_effect=[
            {"success": False, "response": ""},
            {"success": True, "response": "   "},
            {"success": True, "response": "向镜头挥手"},
        ])
        action.ctx.llm.generate = generate
        assert "向镜头挥手" in await action._polish_prompt("挥手")
        assert generate.await_count == 3

    asyncio.run(run())


def test_polish_outer_deadline_cancels_without_retrying():
    async def run():
        action = DummySelfie()
        action.POLISH_TIMEOUT_SECONDS = 0.01
        calls = []
        cancelled = []

        async def slow(**kwargs):
            calls.append(1)
            try:
                await asyncio.sleep(10)
            finally:
                cancelled.append(1)

        action.ctx.llm.generate = slow
        result = await _SelfieActionBase._polish_with_budget(action, "原始提示词", None)
        assert result == "原始提示词"
        assert calls == [1] and cancelled == [1]

    asyncio.run(run())


def test_random_action_avoids_repeats_within_round_and_across_boundary():
    _RECENT_RANDOM_ACTIONS.clear()
    action = DummySelfie(stream_id="stream-dedup-3")
    pool = ["动作A", "动作B", "动作C", "动作A", " "]

    picks = [action._pick_random_action(pool) for _ in range(9)]
    # 每一轮 3 次内互不重复
    for start in (0, 3, 6):
        assert set(picks[start:start + 3]) == {"动作A", "动作B", "动作C"}
    # 跨轮边界也不会连续抽到同一条
    for i in range(1, len(picks)):
        assert picks[i] != picks[i - 1]

    # 2 条池子严格交替
    pair_action = DummySelfie(stream_id="stream-dedup-2")
    pair_picks = [pair_action._pick_random_action(["甲", "乙"]) for _ in range(6)]
    for i in range(1, len(pair_picks)):
        assert pair_picks[i] != pair_picks[i - 1]


def test_empty_random_pool_uses_high_temperature_free_improvise_and_falls_back_cleanly():
    from unittest.mock import AsyncMock

    async def run():
        action = DummySelfie()
        original = action._compose_prompt("", [], "对着镜头微笑自拍")
        assert action._free_improvise is True
        assert original == f"{DEFAULT_SELFIE_BASE_PROMPT}, 对着镜头微笑自拍"

        polished = await action._polish_prompt(original)
        assert action.ctx.llm.generate_kwargs["temperature"] == SelfieGenerateAction.free_improvise_temperature
        assert SelfieGenerateAction.free_improvise_hint in action.ctx.llm.prompt
        assert "在海边挥手，半身自拍构图" in polished

        # 润色全部失败时回退到具体兜底动作，不把元指令发给生图模型
        action.ctx.llm.generate = AsyncMock(side_effect=RuntimeError("timeout"))
        fallback = await action._polish_prompt(original)
        assert fallback == original
        assert SelfieGenerateAction.free_improvise_hint not in fallback

        # 下次指定具体动作时重置回常规温度
        action.ctx.llm = FakeLlm()
        explicit = action._compose_prompt("在咖啡馆喝拿铁自拍", [], "对着镜头微笑自拍")
        assert action._free_improvise is False
        await action._polish_prompt(explicit)
        assert action.ctx.llm.generate_kwargs["temperature"] == SelfieGenerateAction.polish_temperature
        assert "在咖啡馆喝拿铁自拍" in action.ctx.llm.prompt

    asyncio.run(run())


def test_video_empty_random_pool_uses_video_free_improvise_hint():
    async def run():
        action = DummySelfieVideo()
        original = action._compose_prompt("", [], "面向镜头自然微笑并轻微点头")
        assert action._free_improvise is True
        assert original == f"{DEFAULT_SELFIE_VIDEO_BASE_PROMPT}, 面向镜头自然微笑并轻微点头"

        result = await action._polish_prompt(original)
        assert action.ctx.llm.generate_kwargs["temperature"] == SelfieVideoAction.free_improvise_temperature
        assert SelfieVideoAction.free_improvise_hint in action.ctx.llm.prompt
        assert "动态要求：对着镜头轻柔挥手微笑，发丝随微风轻动" in result

    asyncio.run(run())



@pytest.mark.parametrize("scene,ratio", [
    ("来一张全身照", "3:4"),
    ("横幅从头到脚的自拍", "4:3"),
    ("9:16 全身对镜自拍", "9:16"),
    ("不要全身照，只拍半身", None),
    ("在全身镜旁拍半身", None),
])
async def test_full_body_survives_half_body_rewrite(tmp_path, scene, ratio):
    from unittest.mock import AsyncMock

    action = DummySelfie()
    action._polish_with_budget = _SelfieActionBase._polish_with_budget.__get__(action)
    action.POLISH_TIMEOUT_SECONDS = 10
    action._draw = AsyncMock(return_value=([b"photo"], ""))
    action._send_images = AsyncMock(return_value=1)
    reference = tmp_path / "base.jpg"
    reference.write_bytes(b"base")
    ok, _ = await SelfieGenerateAction._do_selfie(action, reference, scene)
    assert ok and action._selfie_ratio == ratio
    prompt = action._draw.await_args.args[0]
    if ratio:
        assert scene in prompt and "从头顶到双脚完整入镜" in prompt and "半身" not in prompt
    else:
        assert "半身自拍构图" in prompt and "双脚" not in prompt


def test_random_pool_includes_full_body():
    from gemini_drawer.config import SelfieConfig

    action = DummySelfie(stream_id="full-body-pool")
    pool = SelfieConfig().random_actions
    picks = [action._compose_prompt("", pool, "") for _ in pool]
    assert sum("全身" in prompt for prompt in picks) >= 3
