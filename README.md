# Gemini 绘图插件

> **Version:** 1.23.0

基于 Google Gemini 及多种兼容后端的 MaiBot 图片与视频生成插件，支持指令绘图、自然语言交互、人设自拍、聊天状态照、图生/文生视频以及 WebUI 可视化管理。

- **适用版本**：MaiBot `1.4.4–1.4.11`（需包含“配置先迁移、后重建”修复）、SDK `2.23.0` 及以上、Python `3.11+`
- **更新日志**：查看 [CHANGELOG.md](https://github.com/namchengwuqiu/gemini_drawer/blob/main/CHANGELOG.md)

## 目录

- [主要特性](#主要特性)
- [安装与快速开始](#安装与快速开始)
- [WebUI 管理页面（推荐）](#webui-管理页面推荐)
- [指令参考](#指令参考)
- [自然语言交互、自拍与聊天状态照](#自然语言交互自拍与聊天状态照)
- [渠道后端与协议配置](#渠道后端与协议配置)
- [视频发送与 NapCat 配置](#视频发送与-napcat-配置)
- [配置文件说明（`config.toml`）](#配置文件说明configtoml)
- [数据存储与安全策略](#数据存储与安全策略)
- [开发者文档](#开发者文档)

---

## 主要特性

- **WebUI 可视化管理**：支持在 MaiBot 侧栏「插件扩展 → Gemini 绘图管理」集中管理渠道、API Key、本地提示词、大香蕉词库和提示词画廊，支持按图片/视频筛选、请求顺序与等待上限设置、1K/2K/4K 分辨率档位及主题自适应。
- **多后端与多协议支持**：支持 Google Gemini 原生、OpenAI `/chat/completions` 兼容（含 WebAI2API / LMArena 中转）、`gpt-image` 系列（chat / images 双形态）、火山豆包（Seedream / Seedance）以及 Agnes Image/Video 2.5 Flash，支持显式指定协议与输出格式。
- **高可用轮询与失败转移**：支持多渠道、多 Key 自动轮换与独立端点超时；支持为每个 Key 单独设置错误禁用上限（`-1` 为永不禁用），服务端故障与未确认超时不误扣 Key 次数。
- **丰富绘图指令**：支持文生图（`/绘图`）、自定义 Prompt（`/bnn`）、风格预设（`/+`）、多图融合（`/多图`、`/多图+`）、单图随机抽取（`/随机` / `/随机绘图`）、纯文本随机抽取（`/随机文生图`）以及图生/文生视频（`/图生视频`、`/文生视频`）。
- **参考图智能识别**：从本地预设、大香蕉词库和提示词画廊推断所需参考图张数，用于管理页标注、`/随机` 单图筛选与 `/多图+名称` 校验。
- **多样化取图方式**：自动按「回复引用图片 > 当前消息附图 > 被 @ 用户头像 > 发送者自身头像」获取参考图，防抖合并后亦可回溯 QQ 适配器取回原图。
- **自然语言绘图与聊天状态照**：支持绘图、人设自拍、自拍视频和人设形象识别。麦麦可以根据聊天内容分享近况照，参考最近发过的照片轮换背景、动作与画幅。私聊与群聊的触发概率可分别设置。
- **安全与权限控制**：支持管理员专用模式、群黑名单、HTTP 代理以及防 SSRF 的媒体下载主机校验。

---

## 安装与快速开始

### 1. 安装插件

- **方式 A：插件市场安装（推荐）**
  在 MaiBot WebUI 的插件市场搜索 **Gemini 绘图**，进入详情后在「安装版本」中选择与当前宿主兼容的发布版本进行安装或更新。
  > **说明**：版本列表来自仓库已发布且被市场收录的 GitHub Release。仅更新版本号或创建 Tag 不会立即出现在市场中，需等待市场同步和审核收录。

- **方式 B：手动安装依赖**
  若手动部署源码，请确保运行环境为 Python 3.11+，在插件目录（`plugins/gemini_drawer`）下执行：
  ```shell
  pip install -r requirements.txt
  ```

### 2. 三步完成基础配置

1. **配置渠道与 Key**：打开 MaiBot WebUI 侧栏 **「插件扩展 → Gemini 绘图管理」**，添加至少一个绘图渠道并填入 API Key（也可使用 `/添加渠道` 与 `/渠道添加key` 指令）。
2. **设置管理员**：在插件配置 `[general].admins` 中填入管理员 QQ 号（例如 `admins = [123456789]`），以便使用聊天管理指令。
3. **测试出图**：在群聊或私聊中发送 `/绘图 一只戴眼镜的橘猫`，或发送 `/基咪绘图帮助` 查看可用指令与预设列表。

---

## WebUI 管理页面（推荐）

支持 `custom_pages` 的 MaiBot WebUI 会在侧栏 **「插件扩展」** 下显示 **Gemini 绘图管理**（也可从插件列表底部「管理插件页面」进入）。配置管理直接读写外部数据目录的 JSON 文件，绘图记录单独保存在 SQLite 数据库，不会覆盖 `config.toml`。

- **渠道与 Key 联合管理**
  - **类型筛选**：支持「全部渠道 / 图片渠道 / 视频渠道」筛选，搜索与分页状态随 URL 同步；在视频分类下新增渠道默认勾选为视频渠道。
  - **渠道配置**：通过弹框配置 API 地址、模型、图片/视频用途、显式协议（`protocol`）、返回格式（`response_format`）、图片分辨率（`渠道默认` / `1K` / `2K` / `4K`）、请求顺序、等待上限（秒）与启用状态。
  - **请求顺序**：列表按顺序数字升序显示，未设置的渠道排在最后，搜索与分页也遵循此顺序。新增渠道填 `2` 时，同类型原有的 `2、3…` 自动变为 `3、4…`；移动已有渠道时自动调整中间顺序，清空顺序或在页面删除渠道后自动前移后续顺序。图片与视频独立调整，禁用渠道保留排位，普通配置编辑不改变排序。
  - **测试生成**：每个渠道均有测试按钮，图片和视频分别使用对应生成流程。可修改测试提示词、选择附带内置参考图；按已保存的配置，优先使用可用的内联 Key，否则使用首个启用的所属 Key，单次测试不换其他 Key 或渠道。测试会真实消耗渠道额度，并沿用 Key 使用统计；禁用渠道也可手动测试，测试不改变渠道启用状态。
  - **测试结果**：后台显示进度、耗时、成功或失败原因；图片须下载并解码成功才通过，显示首张图片缩略图，图片测试会保存在「绘图记录」中且不发送到聊天。视频须取得可识别的视频文件才通过，显示文件大小；测试窗口保留本次插件运行中最近 50 次结果，插件重载后清空。关闭窗口或刷新页面可继续查询，同一渠道进行中的重复点击共用一个任务，最多同时测试 4 个渠道。渠道配置修改后，旧测试结果会标明「配置已变更」，需要重新测试当前配置。
  - **Key 安全管理**：密钥默认遮盖且不回显明文，编辑时留空保留原密钥；支持就地添加、编辑、删除、设置错误禁用上限或一键重置启用。未匹配现有渠道的历史 Key 保留在「全部渠道」底部供管理。删除渠道时保留其 Key，便于后续恢复或重新分配。
  - **重复 Key** 同一个 Key 可在不同渠道独立使用。图片、视频和测试均按渠道与 Key 值去重。内联 Key 与托管 Key 相同时，页面会提示重复，运行时只尝试一次。如有同渠道同值的禁用记录，该 Key 会被跳过。可在「编辑渠道」中清除重复的内联 Key，避免删除托管记录后内联值继续生效。
- **渠道统计（只读）**
  - 默认显示最近 24 小时，可切换最近 7 天或 30 天。按请求开始时间滚动统计已结束的绘图，包含取消和中断，排除渠道测试和进行中的请求。只统计数据库尚保留的记录，最多 1000 条已结束记录，点击「刷新」更新。
  - 总览按请求计数，展示生成成功率、首次尝试成功率、确认发出次数及总耗时。取图阶段就失败的请求也计入总数。成功生成和发送确认分别统计。
  - 渠道表按实际尝试次数排序。同一次绘图切换渠道或换用其他 Key 时，每次尝试分别计数。显示成功率、平均耗时、P95 和未成功原因。P95 取升序耗时中第 ⌈0.95 × 样本数⌉ 个值。
- **绘图记录（只读）**
  - 记录指令绘图、自然语言绘图、人设自拍和聊天状态照的时间、提示词、发起用户、群聊、参考图数量、渠道、模型、耗时和结果；每个渠道的尝试结果及错误原因可在详情中查看。
  - 区分图片生成结果与发送确认，显示已发送、部分发送或发送未确认；列表支持状态筛选、全文搜索和每页 20 条分页，点击「刷新」查看进展。
  - 详情最多展示 4 张结果缩略图，原图保留在聊天中。参考图原始数据、API Key 和上游结果地址不会写入记录；错误信息脱敏。提示词超过 16000 字符时保留首尾并标记截断。
  - 从启用此功能后开始记录，不补录旧日志。保留最近 1000 条已结束记录，进行中的记录不淘汰；插件重启或重载后，未完成的记录标记为「已中断」。记录读写失败不会触发重新生成或阻止发送。
- **单条提示词开关**
  - 在搜索框旁将「提示词状态」切换为「已禁用」，即可查看并逐条恢复。状态筛选可与关键词搜索一起使用。
  - 在「提示词」「大香蕉词库」或「提示词画廊」列表点击「禁用」，该预设会从聊天搜索、随机绘图、`/+` 和 `/多图+` 中移除。管理页保留原文，点击「启用」即可恢复。
  - 默认全部启用。禁用状态按词库和完整名称保存在 `data.json`，同步同名扩展词条后仍然生效。启用后仍受词库总开关和限制级设置约束。
- **本地提示词管理**
  - 支持按名称或全文搜索、分页浏览、增删改查本地预设。
  - 「参考图 / 长度」列自动显示「文生图」「单图」或「多图 · 至少 N 张」。
- **提示词画廊（只读扩展词库）**
  - 首次使用点击「更新画廊」。支持按参考图类型、启用状态和关键词筛选，点击「查看全文」可复制调用指令。详见[提示词画廊](#提示词画廊)。
- **大香蕉词库（只读扩展词库）**
  - 可按「全部类型 / 文生图 / 单图 / 多图」筛选，支持叠加关键词和启用状态。分类与随机指令使用相同的参考图识别规则。
  - 展示 `banana_prompts.json` 中的云端扩展词条，支持按名称、分类或全文搜索，以及按编号后的调用短名称搜索。
  - 详情弹框展示识别出的参考图张数、限制级标记及可直接复制的调用指令（`/+名称` 或 `/多图+名称`），并支持点击「更新词库」触发后台同步（失败时保留现有缓存）。

> **说明**：WebUI 页面遵循宿主主题（`--maibot-*` 变量），当前实现基于项目宿主支持的 WebUI v2 custom 页面和受限 API 桥接（[在线 WebUI 页面文档](https://docs.mai-mai.org/plugin/webui-pages) 当前描述的是 v1 声明式组件，协议模式以当前宿主为准）。

---

## 指令参考

### 图片来源与通用规则

大部分图生图、图生视频指令按以下优先级自动获取参考图：

1. **回复一张图片 + 指令**（优先取引用图；若防抖合并导致宿主历史无法按原消息 ID 取图，会尝试通过 QQ 适配器回溯）
2. **发送图片 + 指令**（可在同一条消息中附带 2 张或更多图片用于 `/多图`）
3. **@ 一位用户 + 指令**（单图指令在引用图和附图均不可用时，使用被 @ 用户的头像）
4. **直接发送指令**（使用发送者自己的头像）

> **提示词提取规则**：指令仅读取用户发送的纯文本片段，主程序生成的图片、表情和引用描述不会混入提示词。例如发送 `/多图两个人贴贴` 并附上两张图片，请求会携带提示词 `两个人贴贴` 与两张原图；图片已缓存但消息尚未入库时亦可正常取图。

### 用户指令

| 指令 | 功能说明 |
| :--- | :--- |
| `/基咪绘图帮助` | 显示帮助菜单、可用预设列表（管理员额外可见管理员指令节点） |
| `/绘图 {描述词}` | 纯文本生图，根据描述词直接生成图片 |
| `/+{风格指令}` | 调用本地、大香蕉或画廊预设，文生图预设无图时不会自动取头像（如 `/+手办化`） |
| `/bnn {自定义prompt}` | 使用完全自定义的 Prompt 进行图生图或文生图 |
| `/多图 {提示词}` | 融合至少 2 张图片进行绘图（图片可来自回复、附图或 @ 用户头像） |
| `/多图+{预设名称}` | 调用识别为多图的预设（也支持 `/多图 + 名称`），需按词条要求提供至少 2 张参考图 |
| `/随机文生图` 或 `/文生图随机` | 从已启用的词库中随机抽取文生图预设，忽略回复、附图与头像。可用 `/+名称` 再次调用 |
| `/随机` 或 `/随机绘图` | 随机抽取单图预设，成功后图片旁只显示可调用的标题。例如看到 `举猫猫2`，发送 `/+举猫猫2` 即可再用同一预设 |
| `/图生视频 {描述词}` | 图生视频，根据参考图片与动作描述生成视频 |
| `/文生视频 {描述词}` | 文生视频，根据纯文字描述生成视频 |

#### 提示词画廊

在管理页「提示词画廊」按编号、分类、标题或正文搜索，可查看全文、复制指令、禁用单条预设。例如 `/+画廊059`，扩展来源保留 `on-` 前缀。多图使用 `/多图+名称`，不参与随机。

「全部类型」可切换为文生图、单图或多图，可叠加关键词和启用状态筛选。筛选只影响浏览。`/随机文生图` 只抽无需参考图的词条，`/随机` 只抽单图词条。禁用后，词条不会被随机抽中，也无法按编号调用。更新画廊会保留禁用状态。

点击「更新画廊」即可从 [Prompt Gallery](https://github.com/lukaizj/prompt-gallery) 首次导入或更新。任务在后台运行，使用插件的代理设置，页面显示进度。重复点击会复用正在运行的任务。索引没有变化时无需重新下载分片。更新过程中可继续使用原词库，下载或校验失败不会替换它。

如需离线导入，获取同一版本的 `site/works.js`、`site/works-opennana.json` 和 `site/prompts/*.json`。在插件目录执行：

```sh
python3 scripts/import_gallery.py /path/to/prompt-gallery/site /path/to/data/plugins/namchengwuqiu.gemini_drawer
```

脚本校验索引和分片、使用模板默认值、按正文去重并原子替换 `prompt_gallery.sqlite3`。重新导入保留按编号设置的禁用状态，大香蕉同步不影响画廊。已识别的待填写模板不参与随机。`behavior.enable_gallery_prompts` 控制画廊调用，默认开启。`behavior.show_restricted` 默认关闭，过滤画廊中按分类或关键词标记的限制级条目，不能保证识别所有敏感内容。

#### 大香蕉词库与多图调用说明

- **调用方式**：大香蕉词库默认启用，支持直接使用管理页显示的短名称调用，加号后无需空格（如 `/+举猫猫`）。
- **重名编号**：云端同名词条会自动追加阿拉伯数字（如 `/+举猫猫1`、`/+举猫猫2`），编号避开已有标题和本地预设且不受列表顺序或限制级过滤影响；未带编号的重名标题会提示可选指令。本地预设和完整名称（如 `/+大香蕉/动漫 SFW/举猫猫`）优先匹配。
- **参考图推断**：插件从词条正文中的「图二」「第三张图」「两张参考图」等表述推断参考图数量下限；有参考图、上传照片、保留五官等要求的归为单图候选，其余归为文生图。文本推断可能误判。
- **多图调用校验**：`/多图+名称` 沿用 `/+` 的名称解析规则，遇到同名词条仅列出多图选项；若选中的是单图候选，会提示改用 `/+名称`。

### 管理员指令

> 管理员指令仅限 `[general].admins` 中的用户使用，且在 `/基咪绘图帮助` 中仅对管理员可见。

| 指令 | 功能说明 |
| :--- | :--- |
| `/添加渠道 {名称}:{API地址}[:{模型}]` | 动态添加 API 渠道（支持 OpenAI 兼容、Gemini、豆包、Agnes 等） |
| `/删除渠道 {名称}` | 删除指定的自定义渠道（保留其 Key 数据） |
| `/启用渠道 {名称}` / `/禁用渠道 {名称}` | 启用或禁用指定渠道 |
| `/渠道列表` | 查看所有渠道的启用状态、流式设置、输出格式及实际识别/指定的协议 |
| `/渠道修改模型 {名称} {新模型}` | 修改指定渠道的模型名称 |
| `/渠道设置协议 {名称} {协议\|自动}` | 显式指定渠道请求协议，或设为 `自动` 恢复自动识别 |
| `/渠道设置流式 {名称} {true\|false}` | 设置渠道是否启用流式请求（SSE） |
| `/渠道设置视频 {名称} {true\|false}` | 设置渠道是否用于视频生成 |
| `/渠道设置输出格式 {名称} {url\|b64_json\|默认}` | 为 `/images/generations` 形态或 Agnes 图片渠道设置 `response_format` 覆盖 |
| `/渠道添加key {渠道} {key} ...` | 为指定渠道添加一个或多个 API Key |
| `/渠道删除key {渠道} {序号}` | 删除指定渠道对应序号的 Key |
| `/渠道key列表` | 查看各渠道 Key 的状态、错误次数与禁用上限（`∞` 表示永不禁用） |
| `/渠道重置key [渠道] [序号]` | 重置指定渠道特定 Key、全部 Key 或所有渠道 Key 的错误计数并重新启用 |
| `/渠道设置错误上限 {渠道} {序号} {次数}` | 设置指定 Key 连续出错自动禁用的阈值（`-1` 为永不禁用） |
| `/添加提示词 {名称}:{prompt}` | 新增本地预设指令（即时生效） |
| `/修改提示词 {名称}:{新prompt}` | 修改已有本地预设指令（即时生效） |
| `/删除提示词 {名称}` | 删除本地预设指令（即时生效） |
| `/查看提示词 {名称}` | 查看本地、大香蕉或画廊词条全文，支持短名称、带编号的名称和完整路径 |
| `/渠道同步大香蕉` | 手动从云端同步大香蕉扩展词库到 `banana_prompts.json` |
| `/大香蕉提示词 {关键词}` | 搜索大香蕉词条，展示调用指令与参考图要求 |
| `/渠道设置猎奇 开启\|关闭` | 切换两个扩展词库中限制级词条的可用性 |

#### 查看提示词示例

管理员可以把绘图指令中的 `/+` 或 `/多图+` 换成 `/查看提示词`，无需附图。指令和名称之间的空格可省略。

- 发送 `/查看提示词举猫猫`。如果有多个同名词条，按回复中的编号选择，例如 `/查看提示词举猫猫2`。
- 也可以直接发送完整路径，例如 `/查看提示词 大香蕉/动漫 SFW/举猫猫`。

同名时优先返回本地预设。查询遵循各词库的启用和限制级设置，添加、修改和删除指令仍只操作本地预设。

---

## 自然语言交互、自拍与聊天状态照

插件成功发出的绘图和自拍会进入当前聊天的上下文。使用支持视觉的回复模型时，可以直接接着问“刚才那张自拍里穿的是什么颜色？”，无需重新上传图片。

### 原生 Tool 与自然语言交互

插件支持在自然对话中调用以下工具（需核心 LLM 具备 Function Calling 或 ReAct 能力）：

- `gemini_generate_image`：根据自然语言请求画图（如「帮我画一只戴眼镜的猫」）。
- `gemini_selfie`：基于人设底图生成角色自拍（如「发张自拍」「看看你的照片」）。
- `gemini_selfie_video`：基于人设底图生成动态自拍视频（如「拍段挥手视频给我看」）。
- `gemini_identify_self`：附图、引用或紧接着追问「这是你吗」，以及点名调侃、晒同人图时，麦麦可以调用 Decisions 比对人设底图。只发图时，人物明显相似也可以主动辨认。比对后由 Planner 决定是否接话，证据不足时不作断言。
  - 开启自拍和绘图并配置人设底图后，插件在后台用麦麦的 `vlm` 任务提取底图外貌，按底图 SHA-256 将特征保存到插件数据目录的 `persona_traits.json`。更换同名底图后，下次出现候选图时刷新。提取失败仍可按语境调用识图工具，五分钟后有候选图时再试。
  - 只有 Planner 调用工具时，才将待判图与底图提交给 `selfie.decision_model`（默认 `gemini-decision-1`）。相同底图、待判图与模型的最近 512 个判定在内存中复用，插件重载后清空。缓存不保存聊天图片。

**防抢答与同步等待机制**：
- 媒体生成工具会先发送一条等待提示（文案在 `[wait_notice]` 配置，不经过 Replyer），随后同步等待媒体真正生成并发送完成后才返回成功。
- 同一轮里即使 Planner 同时规划了 `reply`，插件也会拦截该文字回复，避免出现「图片还没发出就说已经发给你了」；生成期间若其他插件触发 Replyer，也会被约束为进行时表述。
- **取舍说明**：为确保不提前宣称发送完成，媒体 Tool 采用同步执行，生成期间该会话的对话循环会暂时阻塞（图片按各端点独立等待上限累加，视频仍受整体 600 秒上限约束）。
- **媒体防连发冷却**：每次媒体真正发送成功后，该会话会进入 `[behavior].media_cooldown_seconds`（默认 90 秒）冷却期，防止下一轮 Planner 重复出图；生成失败不进入冷却，可立即重试。

### 📸 自拍与照片生成

1. **开启配置**：在配置中设置 `selfie.enable = true`。
2. **准备人设底图**：将清晰、正脸、遮挡少的人设图片放入插件目录下的 `assets/` 文件夹（插件首次加载时会自动创建该目录）。
3. **对应文件名**：确保 `selfie.reference_image_path`（默认 `"selfie_base.jpg"`）与 `assets/` 下的文件名完全一致。
4. **自然对话触发**：对 Bot 说「发张自拍」「看看你穿汉服的样子」即可。未指定具体场景时，会优先由 Planner 结合当前时段、季节、人设状态与聊天话题构思贴合当下的自拍画面；若传空，则从兜底随机池按会话短期防重复轮换抽取（清空随机池且开启润色时由润色模型高温度自由发散）。

**全身自拍**可以直接说「发张全身对镜自拍」或「用定时拍摄展示今天的穿搭，从头到脚都拍进去」。默认请求 3:4 竖幅，也可以指定 9:16、4:3、16:9 或 1:1。插件会要求头顶和双脚完整入镜，润色改成半身或特写时会回退到原始要求。最终取景取决于绘图模型。

默认的 13 条随机动作中有 3 条全身预设。升级后如果保留了旧的 `selfie.random_actions`，可在「自拍功能 → 自拍随机动作」中追加以下条目，保留原有动作。

- 站在穿衣镜前单手持手机，手机不挡脸，竖幅全身对镜自拍，从头顶到双脚完整入镜
- 把手机架在远处定时拍摄，向镜头自然挥手，竖幅全身自拍，从头顶到双脚完整入镜
- 在玄关的穿衣镜前侧身展示今日穿搭，竖幅全身自拍，上下装和鞋子完整入镜

> **角色一致性建议**：生成时底图会作为图生图参考发往绘图端点。润色阶段只扩写动作、服装与场景描述（并自动弱化上游混入的冲突外貌/画风词、过滤具体年月日数字以免出现日期水印），润色完成后插件再统一拼装一次 `selfie.base_prompt` 中的身份与画风约束（视频自拍在未自定义 `base_prompt` 时自动使用面向首帧连贯性的视频专用约束）。默认约束与模板保持画风中立、不预写具体外貌特征，适配二次元、写实、3D 等任意底图；`polish_model`（默认 `"replyer"`）输出 token 上限为 4096，失败时最多重试 3 次，全部失败后回退使用原始提示词。

### 识别图中的 Bot 形象

开启自拍并备好人设底图后，发图或引用图片问「这是你吗？」即可触发识图。插件会将目标图片和人设底图一起发送给所选模型，等比对完成后再回复。图片信息不足时会表达不确定。

1. 在麦麦模型库添加上游模型 ID 为 `gemini-decision-1` 的条目，并绑定支持 `POST /v1beta/decisions` 的 Gemini 类型供应商。Google 直连使用 Gemini API Key。 [Gemini Decisions API](https://aistudio.google.com/docs/decisions-api)
2. 使用 New API 时，安装 `byaiden_gemini`、启用对应渠道并设置 `gemini-decision-1` 的插件任务定价。麦麦供应商的 API 地址填写中转根地址或其 `/v1beta` 地址，鉴权选请求头，名称为 `Authorization`，前缀为 `Bearer`，密钥使用 New API 令牌。 [New API Gemini 插件说明](https://github.com/ByAiden/newapi-gemini-plugin/blob/main/README.zh-CN.md)
3. 在「自拍功能 → 自拍识图模型」填写麦麦模型库里显示的模型名称（`selfie.decision_model`）。默认值为 `gemini-decision-1`，模型条目也可以使用自行设置的名称。

### 📷 聊天状态照

开启 `[autonomous].enabled` 和 `[selfie].enable` 并备好人设底图。麦麦回复一条用户消息后，插件在收到普通聊天回复的成功回执时抽一次，默认私聊 **15%**、群聊 **2%**。文字回复和由 TTS 插件自动转成语音的普通回复都参与抽签。一轮回复拆成多条也只抽一次。独立语音命令和音频附件不会触发。无人交谈、只有插件通知、回复没有关联用户消息或发送失败时都不会触发。

例如，麦麦刚回了「我还在窗边给薄荷浇水呢」，可以拍到窗边浇水的半身照，也可以从她的视角拍到手里的喷壶和叶片上的水珠。

- 根据麦麦本轮回复和当地时段，在手持近景、环境半身、对镜自拍、定时拍摄、全身对镜、全身定时、斜角取景和第一视角中选择。看书、用餐、工作、浇水或喝饮品等需要展示手边细节的活动会跳过两种全身构图。第一视角只在有具体手边活动、无需展现表情时使用。普通闲聊用小动作表达状态。
- 优先保留回复中明确提到的当前地点。没有明确地点时，根据活动轮换背景，例如看书时可选沙发、书架、地毯或书桌。近期用过的背景会靠后选择。
- 手持近景、对镜自拍和两种全身构图用竖幅（3:4 或 9:16），环境半身用横幅（4:3 或 16:9），其他拍法优先切换横竖方向。GPT Images 请求会按渠道分辨率档位换算像素尺寸，Gemini、Chat 兼容渠道和 Agnes 会附带画幅参数。部分模型或中转可能忽略参数，插件不会裁剪、拉伸或为此重绘。
- 从绘图记录读取同一私聊或群聊最近 8 张确认送达的状态照，避开前两张用过的拍摄方式，优先换机位和动作。重启后仍可参考历史，无需新增记录文件。去重依据是画面提示词，不做图片相似度检测。
- 沿用人设底图、自拍润色开关和模型。状态照使用独立的润色提示词，普通自拍的 `selfie.polish_template` 只影响普通自拍。近期画面只提取预设的视觉关键词供润色参考，不发送历史对话或历史提示词。关闭润色或润色失败时，仍按本地规则轮换。

**发送与额度**

- 命中后在后台生成，最多发一张，聊天中不显示等待提示或失败消息。可在绘图管理的「绘图记录」查看结果。
- 沿用绘图总开关、群黑名单、管理员模式和媒体防连发冷却。默认同会话间隔一小时，每会话每天最多两次，全局每天最多八次。额度在提交前写入 `autonomous_quota.json`，失败或中断也计次，重启保留。
- 从 v1.18.1 起，`gemini_autonomous_draw` 由聊天发送回执触发，取消原有的模型自主调用和自由创作模式。用户明确要求绘图、自拍和视频时仍使用原来的工具。

---

## 渠道后端与协议配置

### 支持的渠道类型与添加示例

1. **Google Gemini 原生**（URL 必须包含 `:generateContent`，模型名已包含在 URL 中）：
   ```text
   /添加渠道 google:https://generativelanguage.googleapis.com/v1beta/models/gemini-3-pro-image-preview:generateContent
   /渠道添加key google YOUR_GEMINI_API_KEY
   ```

2. **OpenAI `/chat/completions` 兼容 & LMArena (WebAI2API)**（URL 必须包含 `/chat/completions`，**必须指定模型**）：
   ```text
   /添加渠道 openai渠道:https://api.example.com/v1/chat/completions:gemini-2.5-flash-image
   /渠道添加key openai渠道 sk-xxxx
   ```
   - 若使用自建 [WebAI2API](https://github.com/foxhui/WebAI2API) 等 LMArena 桥接，同样按 OpenAI 兼容渠道添加；如需 SSE 流式响应，执行 `/渠道设置流式 <渠道名> true`（内置迁移而来的 LMArena 渠道默认开启流式）。

3. **火山豆包 Seedream**（URL 必须包含 `/images/generations`，**必须指定模型**）：
   ```text
   /添加渠道 doubao:https://ark.cn-beijing.volces.com/api/v3/images/generations:doubao-seedream-4-5-251128
   /渠道添加key doubao YOUR_VOLC_API_KEY
   ```
   - API Key 获取：[火山引擎控制台](https://console.volcengine.com/)。

4. **`gpt-image` 系列（双形态自动适配）**（模型名必须包含 `gpt-image`，支持命名空间前缀如 `l0veyou/gpt-image-2-16-9`）：
   插件会根据填写的 URL 自动选择请求形态，无需额外开关：
   - **URL 含 `/chat/completions`（chat 形态）**：适用于只暴露 `/chat/completions` 的中转或 web2api 桥，参考图以 Data URI 放在 `messages` 中，从文本 / Markdown 图片 / `b64_json` 提取图片；默认非流式，需要时可通过 `/渠道设置流式 <渠道名> true` 开启。
   - **其他 URL（images 形态，填 `/v1/images/generations`、`/v1/images/edits` 或 API base 均可）**：会自动归一 base 地址，文生图发 JSON 至 `/v1/images/generations`，图生图通过 `multipart/form-data` 上传原图至 `/v1/images/edits`。
   ```text
   # 仅暴露 chat 端点的中转 / web2api 桥
   /添加渠道 gpt_image2:http://host.docker.internal:4399/v1/chat/completions:gpt-image-2

   # 标准 OpenAI 图片端点
   /添加渠道 gpt官方:https://api.openai.com/v1/images/generations:gpt-image-2
   /渠道添加key gpt官方 sk-xxxx
   ```

5. **Agnes Image / Video 2.5 Flash**：
   需分别添加图片渠道和视频渠道（两者均不走 SSE，无需开启流式；视频渠道会自动标记为视频用途）：
   ```text
   /添加渠道 agnes图片:https://apihub.agnes-ai.com/v1/images/generations:agnes-image-2.5-flash
   /渠道添加key agnes图片 YOUR_AGNES_API_KEY

   /添加渠道 agnes视频:https://apihub.agnes-ai.com/v1/videos:agnes-video-2.5-flash
   /渠道添加key agnes视频 YOUR_AGNES_API_KEY
   ```
   - **图片**：支持文生图、单图编辑和多图合成，默认输出 `2K`、`1:1`，参考图放入 `extra_body.image`；在 Fake-IP 等图床受限环境下，可通过 `/渠道设置输出格式 agnes图片 b64_json` 或在 WebUI 将「返回格式」改为 `Base64 JSON`。
   - **视频**：默认 `720P`、5 秒、`16:9`（文生视频 `mode=text`，图生视频/视频自拍 `mode=keyframe`）。创建任务后每 5 秒轮询 `/agnesapi`（保留反代前置路径），遇 429/5xx 退避重试并遵守 `Retry-After`，生成阶段上限 420 秒，为宿主 600 秒视频总超时预留下载和发送时间。
   - 协议参考：[Agnes 图片文档](https://www.agnes-ai.com/zh-Hans/docs/agnes-image-25-flash) · [Agnes 视频文档](https://www.agnes-ai.com/zh-Hans/docs/agnes-video-25-flash)。

### 显式渠道协议（`protocol`）

未指定 `protocol` 的渠道会按 URL / 模型名自动推断并在 `/渠道列表` 中标注 `(自动)`；若中转站路径特殊或模型名不规范（例如把 `grok-imagine-image-2.0` 配在 `/v1/images/generations`），建议使用 `/渠道设置协议` 或在 WebUI 显式指定：

| 协议 ID | 适用用途 | 说明 |
| :--- | :--- | :--- |
| `openai_chat` | 绘图 / 视频 | OpenAI `/chat/completions` 兼容（参考图以 Data URI 放进 `messages`） |
| `gpt_image` | 绘图 | OpenAI `gpt-image` 系列，按 URL 自动走 `/images/*` 或 `/chat/completions` |
| `images_json` | 绘图 | 豆包 Seedream 及同协议 `/images/generations` JSON 接口 |
| `gemini` | 绘图 / 视频 | Google Gemini 原生 `:generateContent` |
| `agnes_image` | 绘图 | Agnes Image（`/images/generations`，参数在 `extra_body`） |
| `seedance_video` | 视频 | 豆包 Seedance（`/contents/generations/tasks` 建任务 + 轮询） |
| `agnes_video` | 视频 | Agnes Video（`/v1/videos` 建任务 + 轮询） |

- **常用别名归一**：`doubao` / `seedream` → `images_json`；`openai` / `openai_compat` / `chat` → `openai_chat`；`gpt-image` → `gpt_image`；`google` → `gemini`；`agnes` → `agnes_image`；`seedance` / `doubao_video` → `seedance_video`。
- **指令示例**：`/渠道设置协议 my_channel images_json`，恢复自动识别执行 `/渠道设置协议 my_channel 自动`。
- **注意**：自 v1.15.5 起已移除 `tsai` 与 `tsai_video` 协议及别名，原有这类渠道请删除或改为服务商实际兼容的地址与受支持协议。

### 输出格式、流式、请求顺序与超时设置

- **输出格式（`response_format`）**：`images_json` 与 `agnes_image` 渠道默认请求 `"url"`；若中转要求直接返回 Base64（如报错 `400 private_media_required`），可执行 `/渠道设置输出格式 <渠道名> b64_json`（执行 `默认` 恢复默认；`gpt_image` 系列不读取该项）。
- **流式请求（SSE）**：自定义渠道默认关闭流式（`stream: false`），可通过 `/渠道设置流式 <渠道名> true|false` 切换；`/渠道列表` 会为开启的渠道显示 `[流式]` 标签。
- **请求顺序**：在 WebUI「编辑渠道」中可填 `1–2147483647` 的正整数，数值越小优先级越高（已设置的渠道优先于未设置渠道，同值保持原顺序，清空恢复默认）。图片与视频渠道各自独立排序。
- **图片分辨率**：所有图片渠道均可在 WebUI「编辑渠道」选择 `渠道默认`、`1K`、`2K` 或 `4K`。`gpt-image` Images 端点优先采用提示词中的比例（例如 `图片比例9:16`、`--ar 16:9`），未指定时沿用第一张参考图的比例（包含 EXIF 方向）；档位控制长边，尺寸会对齐到 16 像素并满足模型的像素数限制。例如 `2K` + `9:16` 发送 `1152×2048`，避免被中转拉成正方形。未选档位但已知比例时也发送明确宽高，以兼容将 `auto` 当作正方形的中转。没有比例和有效参考图时，才沿用原来的 `auto` / `1024×1024` / `2048×2048` / `3840×2160` 默认值；旧版 GPT Image 1 系列使用其支持的三个标准尺寸。WebAI2API `gemini-nano-banana-2.1` 系列通过模型后缀控制，实际出图尺寸以上游支持为准。
- **独立等待上限（`timeout`）**：在 WebUI「编辑渠道」可为单渠道设置等待上限秒数（默认非流式约 120 秒、流式约 180 秒，任务型协议沿用自身默认值）。图片请求**每个端点独立计时**，前一个端点耗时不会占用下一个端点的额度；视频仍受整体 600 秒超时预算约束。

### 失败转移与 Key 错误管理

- **多端点失败转移**：所有绘图与视频入口（指令、自然语言、自拍、聊天状态照）都会按顺序依次尝试所有已启用且用途匹配的「渠道 + Key」端点。
  - **图片**：在尚未取得图片前，遇到 HTTP 错误（含 408/429/500/502/503/504）、空响应、解析失败、断流或单端点等待超时，都会自动切换下一个可用端点；一旦取得图片即不再重新生成。
  - **视频**：在尚未收到创建成功响应或任务 ID 前，遇到上述网络/HTTP/读写超时错误会切换下一个端点；任务已创建后只围绕原任务轮询恢复，不换渠道重建。
  - > **注意**：切换端点无法证明原服务未受理请求，因此少数情况下上游仍可能重复生成或计费。
- **Key 错误计数与禁用上限**：
  - 服务端 5xx、429 限流以及未确认超时的不确定失败**不会**累计 Key 错误次数。
  - 可通过 `/渠道设置错误上限 {渠道} {序号} {次数}` 为每个 Key 单独设置连续出错自动禁用阈值，设为 `-1` 表示永不禁用（`/渠道key列表` 显示为 `∞`）。

### 常用 API 来源参考

- **Google 官方 Key**：[Google AI Studio](https://aistudio.google.com/api-keys)（通常需配合代理使用）
- **自部署免费方案**：[WebAI2API](https://github.com/foxhui/WebAI2API)（以 OpenAI `/chat/completions` 渠道形式接入）
- **火山引擎豆包**：[火山引擎控制台](https://console.volcengine.com/)
- **第三方兼容中转**：通常提供 `sk-` 开头的兼容 Key（如 Bailili API、VC-AI 等，请自行留意第三方服务可用性与协议支持情况）

---

## 视频发送与 NapCat 配置

插件通过 SnowLuma / NapCat 的 OneBot 正向 HTTP API 发送生成的视频文件。

### 1. NapCat HTTP 服务器配置

1. 在 NapCat 网络配置中新建一个 **HTTP 服务器**。
2. 端口与 `config.toml` 的 `api.napcat_port` 保持一致（默认 `3033`）。
3. Host 配置：
   - 本地运行：`localhost` 或 `127.0.0.1`
   - Docker 同网络部署：`0.0.0.0`（公网服务器请务必配合防火墙或仅开放给 Docker 内网，避免裸露端口）
4. 在 `config.toml` 中设置 `[api].napcat_host`（Docker 下通常填 `napcat` 或 `host.docker.internal`，本地填 `localhost`）并确认可访问 `http://{napcat_host}:{napcat_port}`。

### 2. 共享目录模式（推荐用于大视频）

- 当 `[api].video_shared_dir` 留空时，视频通过 HTTP 请求以 Base64 传输，可能受服务端请求体大小限制。
- 若配置 `video_shared_dir`（例如 Docker 已将同一数据目录挂载为 `/MaiMBot/data`，可设为 `"/MaiMBot/data/gemini_drawer/video_outbox"`），插件会将视频落盘后仅传递 `file://` 路径。**注意：MaiBot 与 NapCat/SnowLuma 必须能以完全相同的绝对路径读写该目录**。
- 正常发送成功后插件会删除临时文件；发送确认异常时暂存文件，并在超过 24 小时后的后续发送准备时自动清理。

### 3. 视频防重与失败保护期

- 为防止异常情况下重复触发高成本的视频生成或重复发送，视频仅调用一次配置的 HTTP 发送接口，不改用 SDK 重发。
- 视频生成失败、发送异常、投递未确认或执行中断后，该会话会进入 **10 分钟保护期**（重载时仍在执行的任务最多保护 **20 分钟**），保护期内会拦截自动或主动的新视频请求；正常发送成功后解除本次失败保护。记录持久化于外部数据目录 `video_retry_guard.json`。

---

## 配置文件说明（`config.toml`）

配置文件位于插件目录下 `config.toml`（也可直接在 MaiBot WebUI 插件配置页图形化修改）。

### `[general]` - 基本设置

| 配置项 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `channel_setup_guide` | `string` | （只读指引） | WebUI 中的渠道配置指引说明 |
| `enable_gemini_drawer` | `bool` | `true` | 是否启用绘图插件功能；关闭后插件仍加载，但指令与 Tool 均不响应 |
| `admins` | `int[]` | `[]` | 管理员 QQ 号列表，拥有插件管理指令权限 |
| `blacklist_groups` | `int[]` | `[]` | 群黑名单，名单内的群禁用绘图、自拍和视频生成 |

### `[proxy]` - 代理设置

| 配置项 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `enable` | `bool` | `false` | 是否为 API 请求启用 HTTP 代理 |
| `proxy_url` | `string` | `"http://127.0.0.1:7890"` | HTTP 代理地址 |

### `[selfie]` - 自拍功能

| 配置项 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `enable` | `bool` | `false` | 是否启用自拍图片与自拍视频功能 |
| `reference_image_path` | `string` | `"selfie_base.jpg"` | 人设底图文件名，读取自插件 `assets/` 目录 |
| `decision_model` | `string` | `"gemini-decision-1"` | 麦麦模型库中显示的自拍识图模型名称。该模型绑定的供应商须支持 Gemini Decisions API |
| `base_prompt` | `string` | （见默认模板） | 人设身份与画风锁定提示词 |
| `random_actions` | `string[]` | 10 条预设动作 | 兜底随机自拍动作池（按会话短期防重复）；留空且开启润色时由润色模型自由构思场景 |
| `polish_enable` | `bool` | `true` | 是否使用文本模型润色自拍提示词 |
| `polish_model` | `string` | `"replyer"` | 提示词润色使用的 MaiBot 模型任务配置名（如 `replyer`、`utils`） |
| `polish_template` | `string` | （见默认模板） | 自拍润色模板（**必须保留 `{original_prompt}`**） |
| `video_actions` | `string[]` | 5 条预设动作 | 兜底随机视频动作池（按会话短期防重复）；留空且开启润色时由润色模型自由构思小动作 |
| `video_polish_template` | `string` | （见默认模板） | 视频动作润色模板（**必须保留 `{original_prompt}`**） |

### `[api]` - 视频发送

| 配置项 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `napcat_host` | `string` | `"napcat"` | NapCat / SnowLuma HTTP 服务器地址 |
| `napcat_port` | `int` | `3033` | NapCat 正向 HTTP 服务端口 |
| `video_shared_dir` | `string` | `""` | 共享视频临时目录绝对路径，留空使用 Base64 传输 |

### `[behavior]` - 行为控制

| 配置项 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `debug_mode` | `bool` | `false` | 开启排查日志。请求日志仅记录渠道、协议、提示词长度和参考图数量、字节数等元数据，完整提示词可在绘图记录中查看 |
| `admin_only_mode` | `bool` | `false` | 管理员专用模式，开启后仅管理员可使用绘图功能（指令与 Tool 同受限） |
| `auto_recall_status` | `bool` | `true` | 凭本次发送的 QQ 消息 ID，在绘图结束约 2 秒后撤回开始和完成文字提示。无有效回执则跳过。生成失败或未发送提示仍按独立的 6 秒延迟撤回 |
| `success_notify_poke` | `bool` | `true` | 生成成功后使用戳一戳通知用户 |
| `reply_with_image` | `bool` | `true` | 以回复触发消息的方式发图（开启后自动跳过成功文字/戳一戳通知） |
| `enable_banana_prompts` | `bool` | `true` | 是否启用大香蕉只读扩展词库 |
| `enable_gallery_prompts` | `bool` | `true` | 允许调用已导入的提示词画廊，并纳入随机抽取 |
| `show_restricted` | `bool` | `false` | 是否允许调用大香蕉词库和提示词画廊中标为限制级的词条 |
| `banana_sync_on_load` | `bool` | `false` | 插件加载时是否自动同步大香蕉词库（关闭后仅在 `/渠道同步大香蕉` 或 WebUI 点击更新时同步） |
| `media_cooldown_seconds` | `int` | `90` | 同会话两次自然语言媒体生成成功后的防连发冷却秒数（`0` 关闭，仅作用于 Tool，不影响指令） |
| `allow_private_media_hosts` | `bool` | `false` | 是否全局允许下载内网/回环地址媒体及通过代理下载任意主机（建议优先用下方的允许列表） |
| `media_host_allowlist` | `string[]` | `["q1.qlogo.cn"]` | 显式放行下载的域名或 IP 列表（不含协议、端口和路径；默认含 QQ 头像域名以兼容 fake-IP） |

### `[wait_notice]` - 等待提示

| 配置项 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `image_messages` | `string[]` | 3 条默认文案 | 绘图 Tool 等待期间随机发送的文案；清空列表即不发送 |
| `selfie_messages` | `string[]` | 3 条默认文案 | 自拍 Tool 等待期间随机发送的文案；清空列表即不发送 |
| `video_messages` | `string[]` | 3 条默认文案 | 视频 Tool 等待期间随机发送的文案；清空列表即不发送 |

> 提示：等待提示由插件直接发出、不经过 Replyer，建议根据自家 Bot 的人设改写这三组候选文案。

### `[autonomous]` - 聊天状态照

```toml
[autonomous]
enabled = false
private_probability = 0.15
group_probability = 0.02
daily_limit = 2
global_daily_limit = 8
cooldown_seconds = 3600
timezone = "Asia/Shanghai"
```

| 配置项 | 类型 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `enabled` | `bool` | `false` | 普通聊天回复送达后按概率分享近况照，需开启自拍并配置人设底图 |
| `private_probability` | `float` | `0.15` | 私聊触发概率，范围 0–1，0 关闭，1 表示符合条件时每轮触发 |
| `group_probability` | `float` | `0.02` | 群聊触发概率，范围 0–1，0 关闭，1 表示符合条件时每轮触发 |
| `daily_limit` | `int` | `2` | 每会话每日主动提交上限（0–100，设为 0 即暂停，失败也计次） |
| `global_daily_limit` | `int` | `8` | 所有会话每日主动提交总上限（0–1000，设为 0 即暂停） |
| `cooldown_seconds` | `int` | `3600` | 同会话两次主动提交最短间隔秒数（90–86400） |
| `timezone` | `string` | `"Asia/Shanghai"` | 计算拍摄时段和每日额度重置的 IANA 时区 |

---

## 数据存储与安全策略

### 外部数据目录与自动迁移

- 插件业务数据保存在 SDK 分配的外部数据目录（`ctx.paths.data_dir`，Docker 主实例默认位于 `/MaiMBot/data/plugins/namchengwuqiu.gemini_drawer/`；多 Bot 实例互相隔离），无需手动创建：
  - `data.json`：渠道配置与本地预设提示词（`prompts`）
  - `keys.json`：各渠道 API Key 及错误统计状态
  - `banana_prompts.json`：大香蕉只读扩展词库缓存
  - `prompt_gallery.sqlite3` 保存画廊正文、分类和随机抽取索引，可通过「更新画廊」重新下载。
  - `video_retry_guard.json`：视频失败/未确认保护期持久化记录
  - `autonomous_quota.json`：聊天状态照额度与冷却持久化记录
  - `drawing_history.sqlite3`：绘图记录、每个渠道的尝试结果与最多 4 张结果缩略图
- **旧版自动迁移**：首次绑定外部数据目录时，会自动从旧 `data/gemini_drawer/` 复制原有渠道、Key、大香蕉词库、视频防重记录和主动额度（不覆盖已有目标文件，并通过 `.legacy-storage-migrated.json` 防止重复导入）。旧版 `config.toml` 中的历史渠道与字段会在宿主配置归一化阶段迁移，并保留含凭据的 `config.toml.pre-migration.bak` 备份（**请勿将备份文件公开发布**）。
- **提示词批量参考**：仓库内的 [prompts.text](./prompts.text) 收录了常用提示词示例；更多创意词条可访问 [大香蕉网站](https://nanobanana-website.vercel.app) 查看，并通过 `/添加提示词` 或 WebUI 添加。

### 媒体下载安全策略（防 SSRF）

- **本地直连校验**：下载图片与视频前会检查 URL scheme、主机与 DNS 解析结果并逐跳校验重定向，默认拒绝内网、回环及链路本地地址；跨域重定向自动剥离认证头，直接拒绝 `HTTPS → HTTP` 降级跳转，直连前固定连接 IP 同时保留原始 Host 与 TLS SNI。
- **内网与代理环境放行**：
  - 若使用本地绘图服务或代理 fake-IP 导致下载被拒绝，日志会输出被拦截的目标主机名。
  - 推荐在 `[behavior].media_host_allowlist` 填入可信主机名或 IP（不含协议、端口、路径，如 `["q1.qlogo.cn", "cdn.example.com", "host.docker.internal"]`），或开启 `allow_private_media_hosts = true` 全局放行。
  - **通过代理下载媒体时**，由于代理侧 DNS 解析无法本地校验，默认必须在 `media_host_allowlist` 列出可信媒体主机（包含重定向目标主机），否则不会自动放行；该策略仅作用于媒体结果下载，不影响生成接口本身的 `[proxy]` 设置。

---

## 开发者文档

### 代码结构

插件请求处理拆分为三层核心管线与若干支撑模块：

| 模块 | 职责 |
| :--- | :--- |
| `core/endpoints.py` | 将「渠道配置 + 渠道 Key」展开为待尝试端点列表，按请求顺序与状态排列 |
| `providers/` | 各家 API 协议适配：判定端点匹配、构造请求体（`build`）与解析响应 |
| `core/pipeline.py` | 唯一编排循环：遍历端点 → 发送请求 → 提取媒体 → Key 记账 → 失败转移 |
| `core/image_source.py` | 统一取图逻辑（回复引用 > 当前消息附图 > 被 @ 用户头像 > 本人头像） |
| `core/persona_match.py` | 调用 Gemini Decisions API 比对人设底图与目标图片，根据置信度返回识图结果 |
| `core/guards.py` | 插件总开关 / 群黑名单 / 管理员专用模式三重准入校验 |
| `core/video.py` / `core/agnes_video.py` | 视频生成调度与 NapCat OneBot HTTP 发送 |
| `core/host_bridge.py` | 唯一允许 `import src.*` 的宿主桥接层，所有宿主依赖均带降级处理 |
| `core/webui.py` / `webui/` | WebUI v2 自定义管理页后端 API 与前端页面 |

### 新增一种渠道 Provider

只需新增模块并完成 4 处登记，无需改动命令或 Action：

1. 在 `providers/` 下新建模块，继承 `Provider` 并实现 `matches()` 与 `build()`（异步「建任务 + 轮询」接口需额外覆写 `async def fetch(...)` 并设置 `task_timeout`）：
   ```python
   class MyProvider(Provider):
       protocol = "my_api"              # 规范协议 id，须同步登记到 core/protocols.py
       name = "my_api"
       supports_stream = False          # 该协议是否走本插件的 SSE 解析路径

       @classmethod
       def matches(cls, endpoint) -> bool:
           return "/my/endpoint" in endpoint.url

       def build(self, endpoint, request) -> HttpCall:
           return HttpCall(
               url=endpoint.url,
               headers={"Authorization": f"Bearer {endpoint.key}"},
               json={"prompt": request.prompt, "images": request.data_urls()},
           )
   ```
2. 在 `providers/__init__.py` 的 `REGISTRY` 中登记。**顺序有语义**：`resolve_provider()` 返回首个 `matches()` 命中的 Provider，判定越具体的越靠前（例如 `GptImageProvider` 必须在 `OpenAICompatProvider` 之前，`AgnesImageProvider` 必须在 `DoubaoProvider` 之前）。
3. 在 `core/protocols.py` 的 `IMAGE_PROTOCOLS`（视频则 `VIDEO_PROTOCOLS`）登记同名协议 ID 与说明，并在 `PROTOCOL_ALIASES` 按需添加别名；`providers/__init__.py` 导入时会校验两者键集合严格一致。
4. 在 `tests/test_providers.py` 补充 `matches()` 与 `build()` 单元测试。

### 测试

```bash
pip install -r requirements.txt pytest pytest-asyncio maibot-plugin-sdk
python -m pytest
```

`tests/` 覆盖响应解析、Provider 请求构造、端点顺序、渠道插入与重排、绘图记录与发送状态、准入校验、取图优先级、管线失败转移、绘图命令完整链路以及媒体 Tool 与 Replyer 的时序协调（`test_tool_coordination.py`）。未安装 `maibot-plugin-sdk` 时会自动回退至仓库同级目录 `maibot_sdk_tmp` 快照；测试不参与插件运行时加载。

### 发版规范

- 发版时需同步更新以下四处版本号（`tests/test_version.py` 会校验清单、配置默认值与 README 顶部版本号一致）：
  1. `_manifest.json` 的 `version`
  2. `config.py` 中 `PluginSectionConfig` 的 `version` 与 `config_version` 默认值
  3. `README.md` 顶部的 `> **Version:** X.Y.Z`
  4. `CHANGELOG.md` 中对应版本的更新日志
- 提交并推送与清单版本一致的 `vX.Y.Z` Tag 后，`.github/workflows/release.yml` 会自动校验清单规范（manifest v2、仓库元数据、宿主版本范围、SDK 声明、非空 `capabilities`、根目录不含 `config.toml`、插件/宿主主次版本号不使用 `99`/`999` 占位等），并从 `CHANGELOG.md` 提取说明创建 GitHub Release。
