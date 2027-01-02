from typing import Any, List
from maibot_sdk import Field, PluginConfigBase
from pydantic import field_validator
from zoneinfo import ZoneInfo


#: 插件展示名（帮助文案、转发节点昵称等统一使用这一处，避免各处硬编码漂移）
PLUGIN_DISPLAY_NAME = "Gemini Drawer"

DEFAULT_SELFIE_DECISION_MODEL = "gemini-decision-1"


#: 历史默认图片约束（v1.10.3–v1.16.5）；视频工具检测到未定制的旧默认值时会自动切换视频专用约束
LEGACY_SELFIE_BASE_PROMPT = (
    "以输入的人设底图作为唯一角色身份与画风参考。必须保持同一人物：严格保留脸型、五官比例、眼睛颜色、"
    "发色、发型、刘海、肤色、年龄感、体型特征和原始画风；只改变用户要求的动作、姿势、服装、表情、"
    "镜头和场景。不得重新设计人物，不得替换成相似角色，不得擅自把动漫转为写实或把写实转为动漫。"
)

DEFAULT_SELFIE_BASE_PROMPT = (
    "以输入的人设底图作为唯一角色身份与画风参考，保持同一人物与原始画风："
    "严格保留底图的脸型、五官比例、瞳色、发色、发型、刘海、肤色、年龄感、体型特征及原有视觉风格，"
    "不要重新设计人物或改变画风；仅按画面要求调整动作、姿势、服装、表情、镜头和场景。"
)

DEFAULT_SELFIE_POLISH_TEMPLATE = (
    "你是图生图自拍提示词编辑器。请将下面的画面要求扩写为一条自然、具体的中文画面描述，供图生图模型参考底图生成。\n"
    "要求：\n"
    "1. 只细化动作、姿势、服装、表情、镜头构图、光线与场景环境；\n"
    "2. 要求全身照时保留全身构图，从头顶到双脚完整入镜，未指定机位时选穿衣镜对镜或远处定时拍摄。其他情况若未指定拍摄视角，默认采用第一人称手持自拍或对镜自拍的近景/半身镜头，人物面向镜头互动"
    "（不要写成两手都空着的第三人称他拍）；若原始要求已明确指定视角或全身生活照，则按原要求保持；\n"
    "3. 严禁虚构或改写人物的脸型、五官、瞳色、发色、发型、刘海、肤色、体型与年龄感，也不要指定任何画风或渲染风格词"
    "（人物外貌与画风完全由底图决定）；\n"
    "4. 如果原始要求里混入了具体外貌、发色发型、肤质妆感或画风指定词，请忽略这些词，只保留动作、表情、服装与场景意图；"
    "若出现具体年月日数字（如“2026年12月2日”），请转化为自然的季节与时段氛围（如冬夜、午后），不要在描述中保留日期数字；\n"
    "5. 不要复述本规则或附加身份约束声明，不要解释或输出标题，只输出一条简洁连贯的画面描述。\n"
    "原始要求：'{original_prompt}'"
)

DEFAULT_SELFIE_VIDEO_BASE_PROMPT = (
    "以输入底图作为唯一角色身份与画风参考，保持同一人物的五官、发型、体型与原始画风在整段视频中连贯稳定，"
    "动作自然流畅，避免人物变形、画风偏移或画面闪烁跳切。"
)

DEFAULT_SELFIE_VIDEO_POLISH_TEMPLATE = (
    "你是 AI 图生视频提示词编辑器。请将下面的视频动作要求润色为适合 5 秒图生视频的一条中文动态描述。\n"
    "要求：\n"
    "1. 聚焦 1～2 个自然连贯的肢体动作、表情变化、发丝或衣物微动以及轻缓镜头运动，避免在 5 秒内堆砌过多复杂切换；\n"
    "2. 严禁虚构或改写人物的脸型、发色、发型、瞳色、体型或转换画风（保持与底图一致）；\n"
    "3. 未指定新服装或新场景时，保持底图原有的服装与环境连贯稳定；\n"
    "4. 不要复述本规则，不要解释或输出标题，只输出一条简洁流畅的动态提示词。\n"
    "原始描述：'{original_prompt}'"
)


def ui(label: str, hint: str | None = None, **extra: Any) -> dict[str, Any]:
    data = {"label": label, **extra}
    if hint:
        data["hint"] = hint
    return data


class PluginSectionConfig(PluginConfigBase):
    __ui_label__ = "插件"
    __ui_icon__ = "package"
    __ui_order__ = 0

    name: str = Field(default="gemini_drawer", description="插件名称",
                      json_schema_extra=ui("插件名称", disabled=True))
    version: str = Field(default="1.26.0", description="插件版本", json_schema_extra=ui("插件版本", disabled=True))
    config_version: str = Field(default="1.26.0", description="配置版本",
                                json_schema_extra=ui("配置版本", disabled=True))
    enabled: bool = Field(default=True, description="是否启用插件", json_schema_extra=ui("启用插件"))

    @field_validator("version", mode="before")
    @classmethod
    def normalize_display_version(cls, value: Any) -> str:
        # 宿主升级配置会保留普通字段旧值；只读展示版本必须随插件更新。
        # config_version 仍交给宿主处理，不能在校验时覆盖配置迁移标记。
        return str(cls.model_fields["version"].default)


class GeneralConfig(PluginConfigBase):
    __ui_label__ = "基本设置"
    __ui_icon__ = "settings"
    __ui_order__ = 1

    channel_setup_guide: str = Field(
        default=(
            "推荐在 WebUI 侧栏“插件扩展 → Gemini 绘图管理”中配置绘图渠道和 Key。\n"
            "1. 在“渠道与 Key”页面添加渠道，填写 API 地址、模型，并选择图片或视频用途。\n"
            "2. 在渠道下添加 Key；编辑渠道可设置协议、流式、请求顺序及等待上限。\n"
            "3. 在管理页面查看、编辑、启用或禁用渠道，并管理所属 Key。\n"
            "如需通过聊天操作，也可使用 /添加渠道、/渠道添加key、/渠道列表 等管理员指令。"
        ),
        description="绘图API渠道配置说明",
        json_schema_extra=ui(
            "绘图渠道配置说明",
            "推荐入口：WebUI 侧栏“插件扩展 → Gemini 绘图管理”。在管理页面配置渠道和 Key，此处为只读说明。",
            disabled=True,
            **{"x-widget": "textarea", "rows": 8},
        ),
    )
    enable_gemini_drawer: bool = Field(
        default=True,
        description="是否启用Gemini绘图插件",
        json_schema_extra=ui("启用绘图功能", "关闭后插件仍加载，但绘图命令和绘图 Action 不再响应。"),
    )
    admins: List[int] = Field(
        default_factory=list,
        description="可以管理本插件的管理员QQ号列表",
        json_schema_extra=ui("管理员 QQ 列表", "可使用插件管理命令的 QQ 号。留空时通常只受全局权限控制。"),
    )
    blacklist_groups: List[int] = Field(
        default_factory=list,
        description="禁止使用本插件的群号黑名单列表",
        json_schema_extra=ui("群黑名单", "这些群内的绘图、自拍、视频生成功能会被拒绝。"),
    )


class ProxyConfig(PluginConfigBase):
    __ui_label__ = "代理设置"
    __ui_icon__ = "globe"
    __ui_order__ = 2

    enable: bool = Field(
        default=False,
        description="是否为 Gemini API 请求启用代理",
        json_schema_extra=ui("启用代理", "访问 Google 官方 API 或第三方接口需要代理时开启。"),
    )
    proxy_url: str = Field(
        default="http://127.0.0.1:7890",
        description="HTTP 代理地址",
        json_schema_extra=ui("代理地址", "例如 http://127.0.0.1:7890。仅在启用代理后生效。"),
    )


class SelfieConfig(PluginConfigBase):
    __ui_label__ = "自拍功能"
    __ui_icon__ = "camera"
    __ui_order__ = 3

    enable: bool = Field(
        default=False,
        description="是否启用自拍功能",
        json_schema_extra=ui("启用自拍", "开启后用户可请求机器人基于人设底图生成自拍图片或视频。"),
    )
    reference_image_path: str = Field(
        default="selfie_base.jpg",
        description="人设底图",
        json_schema_extra=ui("人设底图文件", "相对于插件 assets 目录的图片文件名，例如 selfie_base.jpg。"),
    )
    decision_model: str = Field(
        default=DEFAULT_SELFIE_DECISION_MODEL,
        description="模型库中的自拍识图模型名称",
        json_schema_extra=ui("自拍识图模型", "填写麦麦模型库中显示的模型名称，例如 gemini-decision-1。插件使用该模型绑定的供应商。"),
    )
    base_prompt: str = Field(
        default=DEFAULT_SELFIE_BASE_PROMPT,
        description="用于锁定人设底图中的角色身份和画风",
        json_schema_extra=ui(
            "人设基础提示词",
            "建议保留身份与画风约束；可在其后补充底图无法表达的已确认人设信息。",
            **{"x-widget": "textarea", "rows": 3},
        ),
    )
    random_actions: List[str] = Field(
        default_factory=lambda: [
            "对着镜头单眼眨眼，面带俏皮微笑的手持近景自拍",
            "手里拿着一杯饮品，对着镜头轻歪头微笑的日常自拍",
            "对着镜头单手比心，眼神明亮带笑的近景自拍",
            "抬起一只手轻轻撩起耳边碎发，略带害羞地看向镜头的近景自拍",
            "靠在窗边托腮看向镜头，嘴角微扬的午后近景自拍",
            "穿着舒适居家服窝在沙发上抱着抱枕，对镜自拍露出慵懒微笑",
            "戴着耳机靠在桌前小憩，随手举镜头拍下的轻松日常自拍",
            "在安静的咖啡馆角落单手撑着下巴，对着镜头浅笑自拍",
            "傍晚在柔和灯光下的街边散步，对着镜头随手拍下的日常自拍",
            "整理好穿搭站在镜子前，单手举手机对镜自拍",
            "站在穿衣镜前单手持手机，手机不挡脸，竖幅全身对镜自拍，从头顶到双脚完整入镜",
            "把手机架在远处定时拍摄，向镜头自然挥手，竖幅全身自拍，从头顶到双脚完整入镜",
            "在玄关的穿衣镜前侧身展示今日穿搭，竖幅全身自拍，上下装和鞋子完整入镜",
        ],
        description="兜底随机动作列表",
        json_schema_extra=ui(
            "自拍随机动作",
            "兜底随机动作池（短期内不重复抽取）。留空且开启润色时，将由润色模型自由构思日常自拍场景。",
        ),
    )
    polish_enable: bool = Field(
        default=True,
        description="是否启用提示词润色",
        json_schema_extra=ui("启用自拍提示词润色", "开启后会先用文本模型把用户的自拍要求改写得更适合图生图。"),
    )
    polish_model: str = Field(
        default="replyer",
        description="润色使用的任务配置名（默认 replyer）",
        json_schema_extra=ui("润色任务", "使用 MaiBot 中已配置的模型任务名，默认 replyer 通常无需修改。"),
    )
    polish_template: str = Field(
        default=DEFAULT_SELFIE_POLISH_TEMPLATE,
        description="润色提示词模板",
        json_schema_extra=ui(
            "自拍润色模板",
            "必须保留 {original_prompt}，运行时会替换为用户原始要求。",
            **{"x-widget": "textarea", "rows": 4},
        ),
    )
    video_actions: List[str] = Field(
        default_factory=lambda: [
            "缓缓转头，露出微笑",
            "轻轻挥手打招呼",
            "眨眼并微微歪头",
            "点头微笑",
            "比耶手势"
        ],
        description="视频自拍兜底随机动作列表",
        json_schema_extra=ui(
            "视频自拍随机动作",
            "兜底视频动作池（短期内不重复抽取）。留空且开启润色时，将由润色模型自由构思 5 秒小动作。",
        ),
    )
    video_polish_template: str = Field(
        default=DEFAULT_SELFIE_VIDEO_POLISH_TEMPLATE,
        description="视频提示词润色模板",
        json_schema_extra=ui(
            "视频润色模板",
            "必须保留 {original_prompt}，运行时会替换为用户原始视频动作描述。",
            **{"x-widget": "textarea", "rows": 4},
        ),
    )

    @field_validator("decision_model")
    @classmethod
    def normalize_decision_model(cls, value: str) -> str:
        return value.strip() or DEFAULT_SELFIE_DECISION_MODEL


class ApiConfig(PluginConfigBase):
    __ui_label__ = "视频发送"
    __ui_icon__ = "key"
    __ui_order__ = 4

    napcat_host: str = Field(
        default="napcat",
        description="NapCat HTTP服务器地址（Docker环境下设为'napcat'或容器名）",
        json_schema_extra=ui(
            "NapCat 主机",
            "发送视频文件所用的 NapCat 地址，Docker 环境通常填 napcat 或容器名。",
        ),
    )
    napcat_port: int = Field(
        default=3033,
        description="NapCat 正向HTTP端口，用于发送视频文件",
        json_schema_extra=ui(
            "NapCat HTTP 端口",
            "NapCat 正向 HTTP 服务端口，用于发送视频文件。",
        ),
    )

    video_shared_dir: str = Field(
        default="",
        description="视频共享目录：MaiBot 与 SnowLuma/NapCat 须以相同绝对路径访问；配置后发送文件路径而非 Base64",
        json_schema_extra=ui(
            "视频共享目录",
            "可避免 HTTP 大请求限制。两个容器必须挂载同一目录到同一路径；留空使用 Base64。",
        ),
    )


class BehaviorConfig(PluginConfigBase):
    __ui_label__ = "行为控制"
    __ui_icon__ = "user"
    __ui_order__ = 5

    server_error_backoff_seconds: int = Field(
        default=1800, ge=0, le=86400,
        description="图片端点连续三次返回 HTTP 5xx 后，在此期间优先尝试其他端点。设为 0 关闭。",
        json_schema_extra=ui("绘图端点故障后移时长（秒）", "后移的端点仍可用于兜底，成功后恢复原顺序。"),
    )
    debug_mode: bool = Field(
        default=False,
        description="调试模式：开启后当图片/视频提取失败时，会在终端输出原始API响应内容，帮助排查问题",
        json_schema_extra=ui("调试模式", "排查接口返回异常时开启；可能输出较多原始响应内容。"),
    )
    admin_only_mode: bool = Field(
        default=False,
        description="管理员专用模式：开启后仅管理员可使用绘图功能，其他用户会收到'管理员已关闭功能'提示",
        json_schema_extra=ui("仅管理员可用", "开启后只有管理员 QQ 列表中的用户能使用绘图功能。"),
    )
    auto_recall_status: bool = Field(
        default=True,
        description="是否自动撤回绘图过程中的状态提示消息（如'🎨 正在提交绘图指令…'）",
        json_schema_extra=ui("自动撤回状态提示", "生成过程中发送的等待提示会在完成后自动撤回。"),
    )
    success_notify_poke: bool = Field(
        default=True,
        description="生成成功后使用戳一戳通知用户（替代文字消息'✅ 生成完成'）",
        json_schema_extra=ui("完成后戳一戳", "生成成功后用戳一戳提醒用户，减少文字提示刷屏。"),
    )
    reply_with_image: bool = Field(
        default=True,
        description="以回复触发消息的方式发送图片（开启后自动跳过成功通知）",
        json_schema_extra=ui("回复原消息发图", "开启后图片会回复触发消息发送，并自动跳过成功文字通知。"),
    )
    enable_banana_prompts: bool = Field(
        default=True,
        description="是否启用大香蕉网站提示词作为只读扩展词库",
        json_schema_extra=ui("启用大香蕉提示词", "把大香蕉网站提示词作为只读扩展词库，用于 /+ 等提示词命令。"),
    )
    enable_gallery_prompts: bool = Field(
        default=True,
        description="启用本地导入的 Prompt Gallery 画廊",
        json_schema_extra=ui("启用提示词画廊", "允许按画廊编号调用，并纳入随机文生图和随机单图。"),
    )
    show_restricted: bool = Field(
        default=False,
        description="是否允许使用大香蕉和提示词画廊中标记为限制级的提示词",
        json_schema_extra=ui("显示限制级提示词", "开启后会显示被标记为猎奇、重口或限制级的提示词。请按使用场景谨慎开启。"),
    )
    banana_sync_on_load: bool = Field(
        default=False,
        description="插件加载时是否自动同步大香蕉提示词，关闭后仅手动同步",
        json_schema_extra=ui("加载时同步提示词", "开启后插件每次加载都会同步大香蕉提示词；关闭后只在手动命令触发时同步。"),
    )
    media_cooldown_seconds: int = Field(
        default=90,
        description="同一会话两次自然语言媒体生成之间的最小间隔秒数，0 表示不限制",
        json_schema_extra=ui(
            "媒体防连发冷却（秒）",
            "媒体发出后对话循环不会暂停，下一轮 Planner 常常还在处理同一条用户消息而再发一张。"
            "冷却期内的自然语言调用会被拒绝并提示改用文字回应。设为 0 关闭该保护。"
            "只影响 Tool 调用，不影响 /绘图 等指令。",
        ),
    )
    allow_private_media_hosts: bool = Field(
        default=False,
        description="是否允许下载内网/回环地址的媒体（本地绘图渠道需要时开启）",
        json_schema_extra=ui(
            "允许内网媒体下载",
            "关闭时，图片/视频下载会拒绝解析到内网或回环地址的 URL（防 SSRF）。"
            "本地绘图渠道可开启全局放行；仅需特定主机时，建议使用下面的允许列表。"
            "开启也会允许通过代理下载任意主机的媒体。",
        ),
    )
    media_host_allowlist: List[str] = Field(
        default_factory=lambda: ["q1.qlogo.cn"],
        description="额外允许下载的主机名或 IP 列表（不受内网限制约束）",
        json_schema_extra=ui(
            "媒体主机允许列表",
            "默认包含 QQ 头像域名 q1.qlogo.cn，兼容代理 fake-IP 环境下的头像下载。"
            "填写主机名或 IP，例如 host.docker.internal 或 192.168.1.10，不包含协议和路径。"
            "通过代理下载媒体时默认必须列出可信媒体主机；重定向后的主机也需列入。",
        ),
    )


class WaitNoticeConfig(PluginConfigBase):
    __ui_label__ = "等待提示"
    __ui_icon__ = "clock"
    __ui_order__ = 6

    #: 媒体工具同步执行期间会先发一条等待提示。这条提示绕过 replyer，
    #: 因此固定文案会明显出戏——每类各配多条，运行时随机取一条。
    #: 清空某一项即表示该类型不发送等待提示。
    image_messages: List[str] = Field(
        default_factory=lambda: [
            "让我想想画面……稍等一下下。",
            "已经在动笔了，马上就好。",
            "正在画，给我一点点时间～",
        ],
        description="绘图等待提示候选文案",
        json_schema_extra=ui(
            "绘图等待提示",
            "生成图片期间随机发送其中一条。留空则不发送等待提示。",
        ),
    )
    selfie_messages: List[str] = Field(
        default_factory=lambda: [
            "等我摆个好看的姿势，马上就来～",
            "正在找角度呢，稍微等我一下下。",
            "让我整理一下，这就去拍。",
        ],
        description="自拍等待提示候选文案",
        json_schema_extra=ui(
            "自拍等待提示",
            "生成自拍期间随机发送其中一条。留空则不发送等待提示。",
        ),
    )
    video_messages: List[str] = Field(
        default_factory=lambda: [
            "拍视频要久一点，别急着走开哦～",
            "正在录了，这个比拍照慢一些，等我一下。",
            "开拍啦，录完马上发给你。",
        ],
        description="视频等待提示候选文案",
        json_schema_extra=ui(
            "视频等待提示",
            "生成视频期间随机发送其中一条。留空则不发送等待提示。",
        ),
    )


class AutonomousConfig(PluginConfigBase):
    __ui_label__ = "聊天状态照"
    __ui_icon__ = "image"
    __ui_order__ = 7

    enabled: bool = Field(
        default=False, description="正常聊天回复送达后按概率分享一张人设自拍",
        json_schema_extra=ui("启用聊天状态照", "需要同时开启自拍并配置人设底图。"),
    )
    private_probability: float = Field(
        default=0.15, ge=0, le=1, description="每轮私聊回复后触发状态照的概率",
        json_schema_extra=ui("私聊触发概率", "0 到 1，0.15 表示 15%，0 表示关闭私聊触发。", step=0.01),
    )
    group_probability: float = Field(
        default=0.02, ge=0, le=1, description="每轮群聊回复后触发状态照的概率",
        json_schema_extra=ui("群聊触发概率", "0 到 1，0.02 表示 2%，0 表示关闭群聊触发。", step=0.01),
    )
    daily_limit: int = Field(default=2, ge=0, le=100, description="每会话每日状态照提交上限（失败也计次）", json_schema_extra=ui("每会话每日次数"))
    global_daily_limit: int = Field(default=8, ge=0, le=1000, description="所有会话每日状态照提交总上限", json_schema_extra=ui("每日总次数"))
    cooldown_seconds: int = Field(default=3600, ge=90, le=86400, description="同会话两次状态照提交的最短间隔秒数", json_schema_extra=ui("状态照间隔（秒）"))
    timezone: str = Field(default="Asia/Shanghai", description="每日额度重置时区", json_schema_extra=ui("额度时区"))

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (KeyError, ValueError) as exc:
            raise ValueError("请输入有效的 IANA 时区，例如 Asia/Shanghai") from exc
        return value


class GeminiDrawerConfig(PluginConfigBase):
    plugin: PluginSectionConfig = Field(default_factory=PluginSectionConfig)
    general: GeneralConfig = Field(default_factory=GeneralConfig)
    proxy: ProxyConfig = Field(default_factory=ProxyConfig)
    selfie: SelfieConfig = Field(default_factory=SelfieConfig)
    api: ApiConfig = Field(default_factory=ApiConfig)
    behavior: BehaviorConfig = Field(default_factory=BehaviorConfig)
    wait_notice: WaitNoticeConfig = Field(default_factory=WaitNoticeConfig)
    autonomous: AutonomousConfig = Field(default_factory=AutonomousConfig)
