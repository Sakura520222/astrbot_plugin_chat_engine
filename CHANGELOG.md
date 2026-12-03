# 变更日志

## [1.5.1] - 2026-12-03

### 修复
- 机器人发言不再带固定机器标记：主动回复在会话历史中直接保存回复原文（原来带〔AI主动发言〕前缀），定时提醒到期后直接发送提醒原文（原来带「提醒：」前缀）。
- 修复 AstrBot 4.29.x 加载插件时报缺少 `astrbot.core.i18n` 的问题，并兼容旧版命令参数解析。

## [1.5.0] - 2026-12-01

### 行为变更
- 移除 `schedule_reply` 模型工具。模型不再自行安排延迟回复或跟进；用户需在聊天中发送 `/ce_remind <分钟> <内容>` 或「提醒我 15 分钟后 喝水」创建提醒。
- 升级后，新消息按真实会话来源保存。旧历史、记忆与归档仍可在管理页按原会话查看，不会自动归到任何平台实例或话题。原来按群号或用户 ID 设置的主动回复规则不会继续运行，请在对应的新会话下重新启用；已按真实来源保存的回复规则、摘要和提醒不变。

### 修复
- 修复 AstrBot 4.29.x 加载插件时报缺少 `astrbot.core.i18n` 的问题，并兼容旧版命令参数解析。
- 普通回复在交给框架后再继续本轮处理。抖动和主动回复按发送结果保存历史，失败的片段不入库；主动插话判断与生成读取同一份消息，沿用群聊 @ 指引。
- 工具说明和执行使用同一份可用工具列表。管理页按实际状态显示工具和主动回复；模型输入预览不再展开历史原图。
- 网页与聊天命令共用会话清空和归档恢复操作。记忆保存统一校验容量和长度，写入失败时返回错误；真实的上下文压缩可独立触发短期记忆总结。
- 管理面板的「上下文」和归档详情每次只返回 40 条消息，避免一次传输整段历史里的图片。先显示缩略图，点开才加载原图；已有聊天记录和图片不变。
- 修复主动回复把内部判断、思考过程或「决定保持安静」发进聊天的问题。模型未返回有效消息时保持静默，不写入会话历史，也不进入 AI 插话冷却。
- 记住会话的消息来源。重启后仍能修改这些会话的人格、免打扰和群聊摘要设置。没有来源记录的旧会话需要先收到一条消息。
- 会话查询每页最多返回 200 条。发版时按 `metadata.yaml` 的版本精确读取带日期的变更日志；缺少对应条目时停止发布。

### 改进
- **重写插件管理面板**：默认打开会话列表，可跨页搜索。上下文、模型输入、归档、记忆和主动回复都在会话详情中。界面改用 Material 3 风格，浅色和深色主题跟随 Dashboard。条目直接提供操作，不依赖勾选；窄屏可在会话列表和详情之间返回切换。保留人格、工具、配额和设置，顶栏滚动时保持可见。设置有改动时，底部显示待保存条数；确认预览后只保存改动项。

### 新增
- 会话详情新增回复诊断，显示未触发、合并、模型回退和发送交接等状态；可从命中的记忆定位到编辑入口。
- 新增可取消的持久提醒和会话免打扰。提醒带回原会话，未发任务可在重启后恢复；免打扰只暂停自动插话。
- 可以为单个会话设置人格和回复规则。群聊摘要附原文片段，默认关闭；开启后，插件按平台实例和群聊话题分别记录最近的文字消息。
- 归档可复制为独立对话，恢复副本可接着聊，原归档保留。
- **获取当前群聊头像**：`get_avatar(target="group")` 支持 QQ OneBot v11（NapCat 等）和 Telegram，Telegram 话题使用所属群的头像。复用图片工具权限与最近参考图流程，可描述、发送原图或用于二创，不消耗绘图配额。

## [1.4.7] - 2026-11-27

### 新增
- **`get_avatar` 头像获取工具（Issue #13）**: 获取 Bot 自己（`target="bot"`）/ 当前发送者（`"sender"`）/ @ 用户（`"mentioned"`，多个 @ 对象时拒绝猜测并要求显式 `user_id`）/ 指定用户 ID（`"user_id"`）的头像，存为本会话最近参考图并**注入当轮 LLM 上下文**——视觉模型当轮即可描述 / 检查头像，纯文本 Provider 回退图片转述模型；`send_to_chat=true` 时经 `pending_sends` 额外发送原始头像（兼容正常 / 抖动两条发送路径）。平台适配第一阶段支持 QQ OneBot v11 / NapCat（QQ 官方头像服务 `q1.qlogo.cn`，Bot 用 `get_self_id`）与 Telegram（`getUserProfilePhotos` + `getFile`，Bot 自身头像因 Bot API 无此能力明确报错），不支持的平台返回明确错误、不伪造 URL。获取头像只做权限检查、不消耗绘图配额，后续 `edit_image` 仍走完整权限 + 配额逻辑
- **头像下载流式分块读取、完整性校验与自动重试**: 使用 `iter_chunked` 流式分块读完响应体并在读取过程实时限制大小（避免 `StreamReader.read(n)` 单次只返回首块导致大图截断），未压缩响应校验 Content-Length 一致性，结合 JPEG EOI 结束符与 PIL 全量解码校验（覆盖分块传输），失败自动重试一次，宁可报错不投递坏图
- **会话最近参考图抽象（`_last_ref_images`）**: 原单张「最近生成图」升级为会话级参考图列表——生成 / 编辑成功后替换，`get_avatar` 成功后追加去重（上限 4 张），`edit_image(message_id="last")` 解析全部引用：单头像直接二创，连续获取 Bot + 用户头像自动多图融合；获取失败不改写原有引用
- **`view_image` 支持 `message_id="last"`**: 回看会话最近参考图（生成图 / 刚获取的头像），纯文本 Provider 的图片转述路径同步支持；后续轮次无需重新获取即可再次查看
- 工具使用指引（System Prompt）同步覆盖 `get_avatar` 目标选择、头像描述 / 二创链路与 `view_image("last")` 用法

### 修复
- **工具扫描与权限检查调用不存在的框架 API**: AstrBot 的 `FunctionToolManager` 无 `iter_builtin_tools()` / `is_builtin_tool()` 方法，启动时刷「扫描内置工具失败」WARN，且 `_check_tool_permission` 每次 `AttributeError` 落入放行分支——面板设置的「仅管理员」工具权限在本插件执行路径上从未生效。现工具枚举收敛到 `func_list`（插件 + MCP），权限检查对齐框架 `FunctionToolManager._check_tool_permission` 逻辑，admin 限制恢复实际生效
- **跨会话图片串扰隐患**: `view_image` 产生注入图片的 `_last_tool_images` 为实例变量，违反并发状态须存 ContextVar 的既定规范，事件循环交错时 A 会话注入的图片可能串到 B 会话的 tool result；现迁移至 `_ToolCallContext.tool_images`（随每次工具调用清空、嵌入对应 tool result）
- **生成图 MIME 硬编码 PNG**: `_remember_generated_image` 固定按 `image/png` 登记，现经魔数检测真实 MIME（JPEG 生成图不再错标），文件扩展名与 ImageStore 记录随之纠正

## [1.4.6] - 2026-10-31

### 修复
- **日志器导入不符合插件市场上架规范**: [context/compressor.py](context/compressor.py) 此前在 `import astrbot.api.logger` 失败时回退 Python 内置 `logging.getLogger`——插件规范要求日志器必须且只能从 `astrbot.api` 导入，严禁使用内置 logging 模块（即使作为脱离 AstrBot 环境的单测降级路径）。现移除该回退分支，生产代码统一 `from astrbot.api import logger`（全仓库其余模块本就直接导入，清理后发布包内零内置 logging 用法）；脱离 AstrBot 环境的独立单测改由 [tests/conftest.py](tests/conftest.py) 在检测不到 astrbot 包时注入仅含 logger 的 `astrbot.api` 桩模块满足导入需求，tests/ 目录不随发布包分发
- README 顶部醒目标注本插件与 AstrBot 内置聊天的互斥关系：启用后经最高优先级消息接管（priority=9999）完全替代内置聊天，恢复内置聊天需停用本插件（上架审核建议项）

## [1.4.5] - 2026-10-23

### 修复
- **Token 压缩模式无法压缩大量被动消息，导致历史膨胀或上下文丢失（Issue #11）**: 群聊开启 `enable_passive_record` 且 `compression_mode=token` 时，被动记录（`observed`）消息只被并入当前逻辑轮次、不独立成轮，`TokenBasedCompressor` 在"逻辑轮次数 ≤ keep_recent_turns"时无条件跳过压缩——真实轮次少而被动消息多的会话上下文无限膨胀，每次触发 AI 都靠 `_trim_context_to_fit` 重复临时截断；摘要失败时又直接只保留最近 N 轮并持久化，旧历史静默丢失。现：
  - **被动段独立成轮**: [context/compressor.py](context/compressor.py) `split_into_turns` 中，observed 消息跟在被动段内时并入当前被动段、跟在真实消息后则独立开轮，被动消息堆积不再被无限并入仅有的真实轮次；observed 夹在 user 与其 assistant 回复之间（回合执行期间被记录）时不拆分，保持问答对完整；tool/assistant 始终并入当前轮次。`TurnLimitCompressor` 同步受益——被动段计入轮数，轮数限制模式下被动堆积同样受控
  - **轮次不足不再跳过压缩**: 保留窗口动态收缩（`keep_n = min(keep_recent_turns, max(1, 轮次数 - 1))`），Token 超阈值时至少摘要掉最旧一轮、强制保留最后一轮不参与摘要；几乎全是被动消息的会话达到阈值也会实际缩减
  - **摘要体积双重预算控制**: 摘要输入超过上限（24000 tokens）时按行边界裁剪、保留最新部分投喂，避免摘要调用本身失败；摘要返回后重新计算结果 Token，摘要本身过大时按剩余预算截短复检，仍超限则安全回退。Token 核算按中文字符数/其他字符数聚合进行（新增 `TokenEstimator.estimate_counts`），与整段拼装后的估算完全一致，避免逐行 `int` 截断导致预算低估
  - **摘要失败可预测降级**: LLM 总结失败或摘要截短后仍超限时，降级为按轮边界从最旧丢弃的确定性截断（无 LLM 依赖、保留预算内能容纳的最多最近整轮、至少保留最后 1 条消息），并输出 WARNING 日志记录裁剪前后 Token 与消息数，不再静默丢弃旧历史
  - **防摘要风暴**: 近期轮次自身占预算 80% 以上时跳过摘要路径直接截断——摘要没有裁剪空间时压缩结果会贴着阈值，导致每来一条新消息都触发一次摘要 LLM 调用
  - **临时截断与持久压缩职责分离**: `main.py` `_trim_context_to_fit` 明确为请求内临时兜底（Provider 限额变化 / Token 估算偏差），不回写数据库；持久化历史收敛由写入路径（`_load_compress_save`）的压缩器完成，日志注明"仅本次请求生效"
  - 带图片的被动消息（`image_url` 块）压缩/裁剪不异常，Token 估算只计文本部分；压缩结果可重复压缩（链式摘要自动吸收旧摘要）
  - 新增 [tests/test_context_compressor.py](tests/test_context_compressor.py)（20 个用例，脱离 AstrBot 独立执行）: 覆盖被动段独立成轮/问答对保护、被动堆积超阈值实际缩减、全被动会话不跳过压缩、摘要成功保留最近消息、摘要失败/异常确定性降级、超长摘要截短复检、图片消息不异常、链式摘要收敛、防摘要风暴守卫与轮数限制模式

## [1.4.4] - 2026-10-22

### 修复
- **群聊消息丢失 @对象与发言意图语义，AI 混淆回复目标（Issue #10）**: 提交给模型的内容此前仅为"某用户说：……"，@Bot、@其他成员、引用回复、旁观发言在上下文中无法区分，导致多人聊天、防抖合并、主动插话场景中 AI 误判回复对象。现建立完整的群聊消息语义模型（新增 [context/semantics.py](context/semantics.py)），四个维度独立表达并贯穿 消息接收 → 触发判定 → 被动记录 → 防抖缓冲 → 上下文组装 → 持久化 → LLM 请求（含 Provider Fallback）全链路：
  - **语义提取只信任平台原生组件**（At / AtAll / Reply）与事件字段，不扫描纯文本——用户手打的 `@昵称` 文本不会认定为真实提及；Bot 身份按稳定 ID（`get_self_id`）判定而非昵称，@其他用户 ≠ @Bot，与 Bot 群昵称重名也不误判；@Bot 同时 @其他人时两个提及对象都保留，请求者仍是发送者；@全体、引用回复 Bot（Reply.sender_id）可触发但均不标记为"直接@Bot"
  - **可信元数据头**: 群聊消息前置 `〔群聊消息｜发送者 樱花(1001)｜消息ID 123｜@对象 Bot、小明(1002)｜直接@Bot 是｜触发 直接@Bot〕` 结构（旁观消息为〔群聊旁观消息〕，不含触发字段；触发方式区分 直接@Bot / 引用回复Bot / @全体 / 唤醒前缀 / 无需@配置）；〔〕为保留定界符，用户原文进入上下文前统一替换为（），无法伪造 `[群聊消息]`、`是否直接@Bot: 是` 等元数据；系统提示同步声明该信任边界；私聊保持原格式不回归，`user_id_format` 配置继续生效
  - **上下文序列化统一契约**: 当前消息、被动记录（observed）、in-flight 暂存归档、Redirect/Steer 注入行共用同一头部格式；消息行额外持久化结构化 `semantics` 字段；历史 observed 转 user 时不再丢失被动/触发语义（头部随内容保留）；旧数据库记录兼容——缺元数据按安全默认值，不凭空补造提及关系
  - **防抖合并保留逐条意图**: 每条缓冲消息独立携带发送者、消息 ID、提及列表、引用关系、激活状态与触发原因；旁观消息并入同一防抖窗口时仍标注旁观身份、不被伪装成直接提问；缓冲内多条消息时显式标注 `〔本轮回复目标 …｜依据 最后一条激活消息〕`（回复目标依可靠事件选取，不取最后一个 @ 对象），A @Bot 后 B @C 并入不会改变回复目标
  - **主动回复两阶段一致**: AI 插话判断（`_get_judge_context`）与最终生成（`_get_recent_context`）共用同一渲染视图，判断阶段依赖的 observed 旁观消息在生成阶段同样可见；主动回复只落库已送达的回复原文，仍不伪造用户消息
  - **At/Reply 补全（平台未提供完整详情时不再静默降级）**: Reply 组件缺作者/原文（如 aiocqhttp 的 `get_reply` 关闭或 `get_msg` 失败，Reply 仅有 id）时，按 message_id 从本会话已记录上下文还原作者与原文——优先结构化 `semantics` 字段，回退行首可信头 `发送者 名(ID)`（仅匹配〔〕头块，旧记录用户正文中自编的"发送者"字样不采信），再回退默认 `{{user}名(ID)}说：` 前缀；还原出的作者与 `get_self_id` 比较可识别"引用回复 Bot"并在触发分类前完成；未记录过的引用（如引用 Bot 自己的回复）保守显示 `未记录的消息 <ID>`，不冒认作者。At 组件昵称缺失时按稳定用户 ID 从昵称缓存（`NicknameCache`，随消息流学习发送者/At/Reply 作者昵称、昵称变更自动跟进、按平台隔离、容量 2000 淘汰最旧）补全；重复 @ 且首个无昵称时可用后续昵称回填
  - **附带修复**: 被动消息在 `enable_passive_record` 关闭（默认值）时主动回复注册因 `passive_key` 未绑定而静默失败的问题
  - 新增 [tests/test_message_semantics.py](tests/test_message_semantics.py)（31 个用例）: 使用真实 `AstrMessageEvent` / `AstrBotMessage` / 平台消息组件，覆盖 A@Bot 请求者识别、A@B 不触发但被动记录保留关系、同时 @Bot 与他人、纯文本伪造不生效、引用作者与发送者不混淆、防抖旁观/多激活目标策略、无需@配置不虚构提及、主动回复两阶段一致、@全体/重名昵称/消息 ID 缺失/私聊/图片不回归，并在 `provider.text_chat` 入参级断言最终 LLM 请求（主 Provider 与 Fallback 候选）实际携带 `[msg:ID]`、可信头部与系统提示信任边界声明

## [1.4.3] - 2026-10-22

### 重大变更
- **活跃回合实时引导（Active-turn Redirect / Steer，参考 NousResearch/Hermes Agent）**: AI 回合执行期间新到达的触发消息不再"暂存 → 等回合结束 → 独立回复"，而是**实时进入当前运行的逻辑回合**，模型可及时改变执行方向
  - **Redirect（模型请求中抢占）**: 模型请求执行期间收到新消息，立即取消当前在飞请求，在**同一逻辑回合内**重建输入（含新消息与已完成工作）重试——不触发 Provider Fallback（走哨兵而非异常路径）、不消耗工具轮次（迭代退款）、不重放未完成推理；响应已返回但重定向同时到达的"交叉"场景丢弃过时响应，迟到响应永不覆盖最新结果
  - **Steer（工具批次边界引导）**: 工具执行期间收到新消息不中断工具（避免 orphan tool result），批次完成的安全边界作为真实 `role:user` 消息注入（合法 `assistant(tool_calls) → tool → user` 序列），下一 `text_chat` 可见；已执行工具结果保留不重放
  - **运行期标注（STEER_NOTE）**: 注入行携带自描述标注——按新消息更新工作而非汇总汇报：保留未被取消的原有需求、区分"已执行/已交付"避免重复发送或漏发、按主题自然分段交付无须强行合并成一条回复、不解释内部处理过程不报幕；标注随历史持久化并声明回放语义
  - **边界兜底（自动追答）**: 回合收尾阶段（FINALIZING/循环外发送）到达、无法在回合内消费的消息退回 inflight 缓冲，回合结束后自动发起后续回复（`max_inflight_followup_rounds` 限制连续轮数，用户真实消息开启新一轮时清零），或随下次用户消息注入引导，不静默丢弃
  - **仅消费一次 / 失败可恢复**: 注入消息经 `intermediate_msgs` 持久化，上下文保存成功（commit）才完成消费；保存失败或 Provider 全部失败时退回缓冲或 `requeue` 至下一候选重注入；发送期间收到新消息时停止发送未发出的旧回复片段
  - 新增 [context/active_turn.py](context/active_turn.py)（`ActiveTurnController` 状态机: IDLE/MODEL_RUNNING/TOOL_RUNNING/SENDING/FINALIZING，代际注册表，原子 submit/take_pending/requeue），`InflightMessage` 扩展 `user_text`/`umo`/`event`/`is_group` 字段
  - 新增单元测试 8 项（阶段路由/取消判定/交叉/预算无限/requeue 保序/注册表代际）与端到端场景测试 6 项（模型抢占/工具边界引导/交叉丢弃/多消息合并/非异常语义/失败重注入），断言覆盖实际模型输入与消息序列而非仅回复次数
  - `enable_inflight_guidance` 配置语义更新为实时引导（模型请求中 Redirect 抢占重建、工具边界 Steer 注入、收尾消息走兜底）；系统要求 AstrBot >= 4.28（回退模型读取依赖新版配置结构，同时保留 4.27 旧键兼容）

### 修复
- **AstrBot 4.28 回退对话模型失效**: AstrBot 4.28 将回退模型从 `provider_settings.fallback_chat_models` 迁移至 `agent_runner.config.model.fallback_provider_ids`（旧键由 migra_helper 迁移删除），插件仍读旧键导致候选列表永远只有主 Provider——主 Provider 故障（如 503）后无回退、用户收不到任何回复；现按会话路由配置档案读取新键（`runner_type=local` 时），空则回退 4.27 旧键
- **开启 AstrBot AI 功能后官方 AI 重复回复**: 防抖缓冲、inflight 暂存、并发竞态、被动记录等延迟处理路径调用 `should_call_llm(False)` 恢复了官方 LLM 管道，私聊中 `is_at_or_wake_command` 恒为真且插件尚未发送内容，官方管道三条件全满足立即回复一条、插件回合结束再回一条，造成多个不同 AI 交叉回复；现入口处无条件抑制（`should_call_llm(True)`），任何路径不再恢复

## [1.4.2] - 2026-08-21

### 新增
- **图片转述 — 为纯文本模型提供视觉能力**: 复用 AstrBot 自带的「默认图片转述模型」（Dashboard「模型配置」→ `provider_settings.default_image_caption_provider_id`，留空即关闭；提示词 `image_caption_prompt`），不支持 image 模态的 Provider 下自动把图片转为文字描述
  - **当前消息图片转述**: `_execute_llm_turn` 的 Provider 候选循环内，纯文本 Provider 且用户消息（含抖动合并消息）携带图片时，逐张独立调用转述模型，把 `image_url` 块替换为 `[Image #n: msg=<id>] <image_caption>...</image_caption>` 文本块；保留 msg id 供 `edit_image` 按消息 ID 引用；转述失败的块保留原样，由 `_mark_images_for_text_only_provider` 兜底变 `[Image: ...]` 标记
  - **`view_image` 工具转述回看**: 纯文本 Provider 下不再直接拒绝，改为取出历史图片逐张转述、把描述文本作为工具结果返回（仍不注入 `image_url`，保持 1.4.1 确立的纯文本 Provider 不接收图片块原则）；未配置转述模型时维持原有拒绝提示
  - **转述结果持久化缓存**: 新增 `CEImageCaption` 模型（`ce_image_captions` 表）与 `ImageCaptionRepository`，按 `(sha256, provider_id, prompt_hash)` 全局唯一——同一张图跨会话、跨重启、主路径或 `view_image` 均只转述一次；换转述 Provider 或修改提示词自动重新转述；HTTP URL 图片无法离线计算哈希，直接转述不缓存
  - **turn 级缓存**: Provider 回退重试同批图片不重复转述/查库；转述只作用于发给纯文本模型的 deepcopy 副本，存入上下文的仍是原始 `image_ref`，多模态 Provider fallback 接手时仍看真图
  - repo 层新增独立单元测试（`tests/test_image_caption_repo.py`，7 个用例：未命中 / 回读 / 幂等 / 隔离性 / 并发唯一）

### 修复
- **引用消息图片解析依赖已清理的 AstrBot 临时文件**: 引用回复中的 Image 组件指向临时文件（`data/temp/media_image_*`），文件不存在时原逻辑把死路径当 URL 下发，导致 `edit_image` 下载报 `NonHttpUrlClientError`、`view_image` 转述把无效路径发给转述模型、收到「请上传图片」类答非所问文本却按转述成功回传，主模型据此放弃改图改为重新生成
  - `_image_to_data_url` 回退链收紧：原始 URL 仅接受 http/https/data 形态；本地路径文件存在时读取转 data URL，不存在返回 None 交由上层兜底
  - 新增 Reply 链回退（`_resolve_reply_image_urls`）：当前消息图片组件不可用时，按被引用消息 ID 从内存上下文/数据库恢复持久化图片（image_ref），不再依赖易失的临时文件
  - 格式检测与本地文件读取提取为 `utils/image.py`（零框架依赖），配套单元测试 `tests/test_image_utils.py`（9 个用例）

## [1.4.1] - 2026-08-20

### 修复
- **纯文本模型调用 `view_image` 导致整轮回复失败**: `view_image` 注入的图片在 `_llm_call_with_tools` 内部直接嵌入 tool result，绕过了 `sanitize_contexts_by_modalities` 模态过滤（其仅处理 `_execute_llm_turn` 组装的历史上下文），不支持视觉的模型（如 deepseek-v4-flash）下一轮请求携带 `image_url` 被 API 400 拒绝，且因错误发生在 `_sent_any` 之前持续回退直至所有 Provider 失败
  - 复用既有 `get_modalities` 模态检测机制：`view_image` 工具入口校验当前 Provider 模态（判断逻辑与 `_mark_images_for_text_only_provider` 一致），不含 image 模态时直接返回「你当前模型不支持视觉」并引导 LLM 基于文本回复，不再注入图片
  - 新增 `_ToolCallContext.current_provider`（ContextVar），`_llm_call_with_tools` 记录本次实际使用的 Provider（含 fallback 切换），供工具在并发 dispatch 下准确判断模态能力

## [1.4.0] - 2026-08-19

### 重大变更
- **WebUI 迁移至 AstrBot 插件 Pages**: 管理面板从独立 aiohttp 服务迁移至 AstrBot Dashboard 内嵌页面
  - 访问入口: AstrBot Dashboard → 插件 → astrbot_plugin_chat_engine → 打开页面「Chat Engine 管理面板」
  - 认证与访问控制由 Dashboard 承担，移除独立端口与登录认证
  - 新增浅色/深色主题支持，跟随 Dashboard 主题切换
  - 移除配置项: `web_port`、`web_auth_enabled`、`web_username`、`web_password`
  - 系统要求: 需要 AstrBot >= 4.27.0

### 新增
- **LLM 管道钩子广播**: 对齐 AstrBot 官方管道，在 LLM 调用前后广播钩子，解决本插件抑制官方 LLM 管道后、依赖钩子的插件（如 meme_manager 语义表情包）收不到通知而失效的问题
  - 广播 `on_llm_request`（含 `OnWaitingLLMRequestEvent`）、`on_llm_response`、`on_decorating_result`、`after_message_sent` 四类钩子
  - 钩子对 `system_prompt` / `func_tool` 的改写会被采用，插件可借此注入提示词、移除不可用工具
  - 消息装饰钩子附加的非文本组件（如表情图片）随消息一同发送；结果以 `LLM_RESULT` 挂到事件供插件读取，钩子结束后取回改写内容并 `clear_result`，避免框架 respond 阶段重复发送
  - 每条消息只广播一次，Provider 回退时复用首次结果；钩子终止事件传播时静默放弃本轮回复（返回空而非报错，避免被当成 LLM 失败）；钩子广播异常仅记录日志，不影响正常聊天
- **工具权限守卫**: AstrBot Dashboard 中配置为「仅管理员」的工具，非管理员通过 LLM 调用时返回权限错误并引导联系管理员
  - 对齐官方 `_PermissionGuardedTool` 行为：仅非 builtin 工具受 `tool_permissions` 配置约束（builtin 工具自带权限检查），未配置的工具默认放行

### 改进
- **工具可用性实时判定**: 新增 `ToolScanner._is_tool_available`，同时检查工具 `active` 标志与所属插件激活状态（经 `star_map` 兜底——AstrBot 重启后仅恢复 `inactivated_llm_tools` 的 active 标志，被禁用插件的工具仍以 active=True 注册）
  - `get_enabled_names` 重构为「用户禁用偏好（数据库、带缓存）+ 可用性（每次实时扫描）」，插件启停后立即生效，无需重启
  - 不可用工具不再暴露给 LLM：工具集构建与系统提示中的工具指引文本同步过滤
  - WebUI 工具卡片对不可用工具显示「不可用」徽章并禁用开关
- **上下文窗口查询对齐本体**: `get_max_context_tokens` 采用与 AstrBot `astr_main_agent` 一致的查找顺序：provider 手填 `max_context_tokens` → 模型元数据 `LLM_METADATAS`（AstrBot 启动时拉取、进程内共享，读取零开销）→ 缓存备选值 → 全局 `provider_settings.fallback_max_context_tokens`
  - 本插件抑制了 AstrBot 默认 agent 流程，本体流程内的元数据回填不会执行，此前在未手填配置时只能落到固定 128000 兜底
- **tool_calls 序列化 API 迁移**: 存入上下文的 tool_calls 由已废弃的 `to_openai_tool_calls()`（4.27.1 起触发运行时废弃警告）迁移到 `to_openai_tool_calls_model()` + `exclude_none`，输出形状与旧版一致

### 移除
- 独立 WebUI 服务器 (`web/server.py`)
- 前端静态文件 (`web/static/`)
- 端口与认证配置项 (见「重大变更」)

### 配置项新增
| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `broadcast_llm_hooks` | `true` | 广播 AstrBot LLM 管道钩子，兼容依赖钩子的插件（如 meme_manager 表情包） |

## [1.3.8] - 2026-07-08

### 新增
- **画图/改图工具权限控制与每日配额**: 画图工具支持管理员权限控制与普通用户每日配额
  - 新增配置 `image_gen_admin_only`（默认开启）：开启后 `generate_image` / `edit_image` 仅管理员可调用，管理员始终不受配额限制
  - 新增配置 `image_gen_quota_dimension`（`user` / `session`）：普通用户每日配额的计数维度，`user` 为每个用户每天各 N 次（群聊中互不影响），`session` 为每个会话每天共享 N 次（群里所有人共用）
  - 新增配置 `image_gen_daily_quota`（默认 10）：普通用户每天可使用画图 + 改图的总次数（共用额度）
  - 新增 `CEImageQuota` 数据模型与 `ImageQuotaRepository`，UPDATE 原子计数 + 并发插入重试，跨日自然重置
  - `generate_image` / `edit_image` 入口接入 `_check_image_tool_access`：管理员直接放行，普通用户预扣配额
  - 配额回退策略：`ImageGenError` 业务错误不退还（防止恶意试探），网络 / 超时异常退还配额
  - `edit_image` 权限检查置于图片 URL 解析之后，避免 URL 解析失败时白扣配额
- **WebUI 图片配额管理页**: 新增「图片配额」管理页，查看今日用量并支持手动重置
- **单元测试**: 附带 `ImageQuotaRepository` 单元测试 11 例（文件 SQLite + WAL，含并发原子性验证）

### 修复
- **图片配额重置按钮 XSS 隐患**: WebUI 配额重置按钮的内联 `onclick` 改为 `data-quota-idx` 数字索引 + `addEventListener` 闭包读取 `items[idx].quota_key`，避免 `escapeHtml` 转义后的 `&#39;` 在 HTML 属性解析时解码回单引号打破 JS 字符串

### 配置项新增
| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `image_gen_admin_only` | `true` | 画图/改图仅管理员可用，关闭后允许普通用户使用（受每日配额约束） |
| `image_gen_quota_dimension` | `user` | 普通用户配额维度: `user` / `session` |
| `image_gen_daily_quota` | `10` | 普通用户每日配额（画图 + 改图共用额度） |

## [1.3.7] - 2026-07-07

### 新增
- **edit_image 支持 `"last"` 关键字**: 引用本会话最近一张生成图进行二次创作
  - LLM 调用 `edit_image(message_id="last", prompt)` 即可编辑上次 `generate_image` / `edit_image` 生成的图片，用户回复或引用你刚发的图时无需重新提供 message_id
  - 新增 `_last_generated_images` 按会话缓存最近生成图（存入 ImageStore 得到 `image_ref`），`generate_image` 与 `edit_image` 成功后均记录，编辑结果自动成为新的 "last"
  - 新增 `_remember_generated_image`、`_extract_urls_from_content` 辅助方法复用图片存储与解析逻辑
  - Image Generation Guide 更新，引导 LLM 在用户回复/引用刚生成图时智能选用 `"last"`
- **AI 判断触发的强制生成模式**: 群聊消停窗口 AI 判断触发后使用专用 prompt 强制生成
  - 新增 `AI_JUDGE_PROACTIVE_SUFFIX`，去掉 "output empty to abort" 指令，避免判断阶段已决策该回、生成阶段却二次否定导致 `content=None` 空回复
  - `_send_proactive` 新增 `force_reply` 参数，AI 判断触发路径启用强制生成 suffix

### 改进
- **主动回复触发原因注入策略优化**
  - `_send_proactive` 新增 `include_reason` 参数，按需控制是否将触发原因写入生成 prompt
  - AI 判断触发时不再注入 `Trigger reason`，仅基于群聊上下文生成自然插话，减少机器决策信息对生成结果的干扰

### 修复
- **纯文本 Provider 的图片消息标记适配**: 不支持 image 模态的 Provider 下图片信息不再丢失
  - 新增 `_mark_images_for_text_only_provider`，在 `sanitize_contexts_by_modalities` **之前**把 `image_url` 块编码为 `[Image: msg=<id>, url=<url>]` 文本块，sanitize 看到的不再是 `image_url` 类型而保留，让 LLM 在纯文本 Provider 下仍能看到图片的 message_id 与链接，准确调用 `edit_image` / `view_image`
  - 新增 `_shorten_image_url`，data URL 仅保留 MIME 前缀（如 `data:image/jpeg`）避免 base64 撑爆 Token，HTTP URL 原样保留
- **图片解析优先从原始事件获取**: 新增 `_get_image_urls_for_message`，`view_image` / `edit_image` 提取当前消息图片时优先回到原始 `event`（未经 sanitize 处理、图片完整），解决纯文本 Provider 下当前消息图片被剥离为 `[Image]` 文本后上下文永远找不到的问题；提取为空再回退到上下文查找
- **统一 message_id 类型比较以修复图片查找**: `message_id` 统一转 `str` 比较（LLM 工具参数为 `str`，`event.message_obj.message_id` 可能为 `int`），修复 int/str 不等导致 `_get_image_urls_for_message` 走不到 event 分支、图片始终查找失败的回归；补充查找失败日志便于排查

## [1.3.6] - 2026-07-06

### 改进
- **WebUI 配置补全**: 配置页覆盖 `_conf_schema.json` 全部配置项，补齐认证 / 命令执行 / 抖动被动并入 / 画图等 12 项缺失配置
  - 配置项按功能分组（上下文、工具、记忆、主动、抖动、分段、清洗、画图、WebUI），每组带彩色顶条与说明
  - 布尔配置统一改为滑动开关，体验更直观
  - 敏感凭证（`web_password`、`image_gen_api_key`）GET 接口不再回显真实值，仅返回 `*_set` 布尔标记；前端显示「已设置 / 未设置」，留空保存即不修改
  - 修改需重启生效的配置（端口、数据库、画图、记忆 / 主动总开关等）时，保存前弹出确认提示
- **WebUI 刷新增强**: 人格、配置页补齐刷新按钮；记忆 / 主动回复页刷新改为同时刷新「会话下拉框 + 已选会话数据」，修复原先只刷下拉框不刷内容的问题
  - 刷新按钮统一加入「刷新中…」禁用态反馈
- **F5 状态保持**: 刷新页面（F5）后自动恢复到上次的标签页，并恢复记忆 / 主动回复页已选会话与会话列表页码（基于 `localStorage`）
- **WebUI 美化**: 侧边栏激活项加彩色竖条、配置分组卡片化、记忆面板计数徽章、空状态圆点装饰、按钮按压反馈等（纯文字风格，未引入 Emoji / 图标）

### 修复
- **token-stats-bar 背景变量未定义**: 新增 `--surface` 别名指向 `--bg-card-hover`，修复 Token 统计条背景透明问题

## [1.3.5] - 2026-07-06

### 新增
- **画图工具 (OpenAI 兼容)**: LLM 可通过工具调用生成与编辑图片
  - 新增 `image_gen/client.py`，封装 OpenAI 兼容的文生图 / 图生图 HTTP 客户端
  - LLM 工具 `generate_image`: 根据文本描述生成图片并发送到聊天
  - LLM 工具 `edit_image`: 基于参考图二次创作（图生图），通过 `message_id` 指定上下文中的参考图，支持多图融合
  - 用户自定义 API 地址 / Key / 模型（默认 `gpt-image-2`），API 地址自动补全 `/v1` 后缀
  - 可配置图片尺寸（`1024x1024` / `1024x1536` / `1536x1024` / `auto`）和质量（`auto` / `low` / `medium` / `high`）
  - 响应兼容 `b64_json`（gpt-image 系列）与 `url`（DALL·E 系列）两种格式
  - 生成的图片经工具调用通道直接发送给用户，不注入 LLM 上下文（省 Token）
- **LLM Provider 失败重试**: 主 Provider 调用失败时自动回退到备选模型
  - 新增 `_get_provider_with_fallback` 与 `_get_chat_providers_with_fallback`，读取 AstrBot 全局配置 `provider_settings.fallback_chat_models` 作为回退候选
  - `_execute_llm_turn` 重构: 参数从 `provider` 改为 `umo`（unified_msg_origin），由内部解析候选列表并按序尝试
  - 失败判定涵盖异常、`role == "err"` 和返回 `None`，命中后自动尝试下一个候选
  - 一旦已向用户发送任何内容（中间文本 / 链式结果）即停止切换，避免重复发送
  - 模态过滤、Token 截断、`[msg:ID]` 注入等逻辑移入重试循环，每轮针对当前 Provider 重新计算
  - 抖动消息处理路径（`_process_debounced_messages`）同步复用同一套候选机制

### 改进
- **Emoji 清洗改用专业库**: 文本清洗中的 Emoji 去除由手写 Unicode 正则改为 `emoji` 库（`emoji.replace_emoji`），覆盖更全、匹配更准，避免误删 ZWJ / VS16 等组合字符；库异常时回退静默跳过，不破坏输出（新增 `emoji>=2.1` 依赖）

### 修复
- **Debounce 计时器竞态修复**: 取消旧计时器后新增 `await old_task` 等待其真正停止，避免旧 timer 在 sleep 结束后与新 `force_flush` / `_on_timer` 竞争缓冲区，导致消息丢失或重复处理

### 配置项新增
| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `enable_image_generation` | `false` | 启用画图工具 |
| `image_gen_api_base` | `""` | 画图 API 地址 (OpenAI 兼容，是否带 `/v1` 均可) |
| `image_gen_api_key` | `""` | 画图 API Key |
| `image_gen_model` | `gpt-image-2` | 画图模型名称 |
| `image_gen_size` | `1024x1024` | 图片尺寸: `1024x1024` / `1024x1536` / `1536x1024` / `auto` |
| `image_gen_quality` | `auto` | 图片质量: `auto` / `low` / `medium` / `high` |
| `image_gen_timeout` | `120` | 画图请求超时 (秒) |

## [1.3.4] - 2026-06-12

### 新增
- **消息抖动 (Debounce)**: 群聊中用户快速连发多条消息时，自动缓冲并合并为一次 LLM 调用，减少冗余回复
  - 新增 `debounce/manager.py`，实现 `MessageDebouncer` 消息抖动管理器
  - 支持可配置的等待窗口时间，窗口内无新消息时触发处理
  - 支持最大缓冲消息数，缓冲区满时立即处理不等计时器
  - 支持适用范围选择: 仅群聊 / 仅私聊 / 所有会话
  - 支持两种合并模式: `concat`（直接拼接，保留发送者标识）和 `numbered`（为每条消息添加序号前缀）
  - 支持自定义消息分隔符
  - 会话级 flush 锁保护，防止计时器到期与强制 flush 并发冲突
  - WebUI 配置保存时支持热重载，无需重启插件即可启用/禁用抖动功能

### 改进
- **DB 迁移日志增强**: `db/engine.py` 中 `ALTER TABLE ADD COLUMN` 失败时不再静默跳过，改为记录 `logger.debug` 日志，便于排查迁移问题

### 配置项新增
| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `enable_message_debounce` | `false` | 启用消息抖动 |
| `debounce_window_ms` | `2000` | 抖动等待窗口（毫秒）|
| `debounce_max_messages` | `10` | 最大缓冲消息数 |
| `debounce_scope` | `group` | 适用范围: `group` / `private` / `all` |
| `debounce_merge_mode` | `concat` | 合并模式: `concat` / `numbered` |
| `debounce_separator` | `\n` | 消息分隔符 |

## [1.3.3] - 2026-06-08

### 新增
- **工具调用中间结果即时发送**: `_llm_call_with_tools` 重构为异步生成器，在工具调用周期中即时 yield 中间文本和链式结果，用户无需等待整个工具调用链完成即可看到 LLM 的中间回复
- **完整工具调用上下文保存**: 上下文保存机制增强，现在不仅保存用户消息和最终助手响应，还保存完整的工具调用周期消息（含 `tool_calls` 的 assistant 消息和工具结果），上下文更加完整准确
- **CommandDispatcher 结果捕获**: 新增 `capture_result` 参数和 `MessageEventResult` 链式返回支持，命令处理器通过 `yield` 返回的 `MessageEventResult` 对象现在能正确提取文本和捕获完整消息链

### 改进
- **ContextVar 管理工具调用上下文**: 引入 `_ToolCallContext` 类配合 `contextvars.ContextVar` 管理工具调用的中间状态（待发送队列、中间消息、最终响应），替代实例变量存储，解决 AstrBot EventBus 并发 dispatch 导致不同会话互相覆盖状态的竞态问题
- **分段发送逻辑抽取**: 新增 `_iter_text_segments` 异步生成器方法，统一中间文本和最终响应的分段 + 延迟逻辑，消除重复代码
- **`/switch` 锁策略优化**: 采用与 `/new` 一致的两阶段锁模式（锁内快照 + 验证 → 锁外标题生成 → 锁内归档 + 恢复），避免 LLM 网络调用阻塞并发消息处理
- **WebAPI 健壮性增强**:
  - 归档 API 新增 ID 参数校验和 JSON 解析错误处理，返回明确的错误信息
  - 恢复归档时先验证 JSON 完整性再执行不可逆操作，防止数据损坏
  - 删除归档 API 加入会话锁保护，防止并发竞态
- **前端 XSS 加固**: WebUI 会话和归档操作按钮改用 `data-*` 属性传递参数，替代内联模板字符串拼接，进一步降低 XSS 风险

### 修复
- **会话标题提取修复**: 修复 `_generate_archive_title` 中多模态内容（list 类型 content）的文本提取逻辑，正确处理包含图片的混合消息

## [1.3.2] - 2026-06-07

### 新增
- **多会话管理**: 支持在同一会话中创建、切换和浏览多个独立对话
  - 新增 `CEArchivedSession` 数据模型和 `ArchivedSessionRepository`，持久化存储归档会话
  - 新增会话管理命令（群聊需 @Bot，私聊直接发送）:
    - `/new`: 归档当前会话并开启新会话
    - `/list`: 查看所有归档会话列表
    - `/switch <N>`: 切换到指定归档会话
  - 新增 LLM 自动生成会话话题标题功能，归档时根据对话内容自动命名（失败时回退到时间戳格式）
  - 新增会话命令权限控制: 群聊中仅管理员可操作，私聊无限制
  - 归档/切换操作使用会话级锁保护，防止并发竞态
  - `/new` 采用「锁内快照 → 锁外标题生成 → 锁内归档」策略，避免 LLM 网络调用阻塞并发消息
- **WebUI 归档管理**: 新增归档会话的完整 WebUI 管理界面
  - 会话列表显示归档数量徽标，支持一键查看归档列表
  - 归档列表弹窗: 查看、恢复、删除归档会话
  - 归档详情弹窗: 查看归档的完整消息上下文（含图片）
  - 恢复归档时自动将当前活跃会话归档（使用时间戳标题，不调用 LLM）
  - 新增归档 REST API: `GET /archives`、`GET /archives/{id}`、`POST /archives/{id}/restore`、`DELETE /archives/{id}`

### 改进
- **上海时区时间戳**: 全局统一使用上海时区 (UTC+8) 替代 UTC 时间记录
  - 新增 `shanghai_now()`、`shanghai_now_iso()`、`SHANGHAI_TZ` 工具函数
  - 所有 `datetime.utcnow()` 和 `datetime.now(timezone.utc)` 统一替换为上海时区等效函数
  - 覆盖范围: 数据库模型、会话仓库、人格仓库、工具配置仓库、短期记忆、长期记忆、主动回复管理器、时间格式化
- **前端安全加固**: `escapeHtml` 函数增加双引号和单引号转义，防止 XSS 注入
- **前端样式优化**: CSS 注释风格统一，新增归档卡片样式和归档徽标样式

## [1.3.1] - 2026-06-06

### 新增
- **System Prompt 环境信息注入**: 新增 `_build_system_prompt_prefix` 方法，自动在 System Prompt 前注入环境信息
  - 自动注入当前时间，使用统一格式化函数 `format_current_time`
  - 群聊场景自动注入群名和 Bot 群昵称，帮助 LLM 感知所处环境
  - 群聊信息通过平台 API 获取，按会话缓存 5 分钟（TTL=300s）
  - API 调用失败时使用 fallback 值短 TTL 缓存（60s），避免持续重试
  - 缓存超过 500 条时自动清理过期条目，防止内存无限增长
- **主动回复时间注入**: 主动回复 System Prompt 同样注入当前时间，确保主动发言时 LLM 也能感知时间
- **图片查看工具**: 新增 LLM Tool `view_image`，允许 LLM 主动查看历史上下文中被替换为 `[Image]` 占位符的图片
  - LLM 可通过 `[msg:ID]` 标签定位目标消息并调用工具加载图片
  - 图片直接嵌入 tool result 的 content 中，支持多图同时加载
- **工具结果图片注入**: 工具调用产生的图片自动以多模态 content 格式嵌入 tool result，无需额外处理

### 改进
- **代码重构**: 图片处理相关逻辑优化，`_pending_images` 改为 `_last_tool_images`，语义更清晰
- **类型定义优化**: 成员卡片信息获取简化，使用 `or ""` 替代冗余的 `if/else` 结构
- **工具使用指南更新**: System Prompt 中的 Tool Usage Guide 新增 `view_image` 工具说明

### 修复
- **分段发送修复**: 超过最大分段数时，尾部段落合并使用换行符 `\n` 连接（原为空字符串），保留段落间的换行结构

## [1.3.0] - 2026-06-06

### 新增
- **命令执行功能**: LLM 可通过自然语言调用其他插件注册的命令
  - 新增 `CommandDispatcher` 类，扫描所有已注册命令并生成分发指引
  - 尊重每个命令自身的权限定义（admin / member / everyone），管理员限定命令仅管理员可执行
  - 新增 LLM 工具 `list_plugins`：列出所有提供命令的插件及其命令数量
  - 新增 LLM 工具 `list_commands`：根据插件名和关键词筛选可用命令的详细信息（描述、权限）
  - 新增 LLM 工具 `execute_command`：实际执行指定命令并将结果返回给 LLM
  - 命令执行指引自动注入 System Prompt，引导 LLM 正确使用命令工具

### 改进
- **主动发言精细化控制**: 超时触发不再是简单的二元判断
  - 新增触发概率控制，每次超时检查命中时按概率决定是否实际触发
  - 新增最大连续次数限制，连续主动回复达到上限后暂停直到用户再次发言
  - 用户发消息时自动重置连续计数
- **消息发送逻辑优化**: Handler 内部直接发送消息时能正确通知 ChatEngine，避免重复回复
- **命令分发器健壮性**: 自动跳过未激活（`activated` 为 `False`）的插件，仅分发已启用且已激活的插件命令

### 配置项新增
| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `enable_command_execution` | `false` | 启用命令执行，允许 LLM 通过自然语言执行其他插件命令 |
| `proactive_timeout_probability` | `30` | 超时主动发言触发概率 (%)，值越低越不活跃，100 必定触发 |
| `proactive_timeout_max_consecutive` | `2` | 主动回复最大连续次数，达到后暂停直到用户再次发言，0 不限制 |

## [1.2.0] - 2026-06-04

### 新增
- **记忆系统**:
  - 短期记忆: 会话级别，可配置最大条数和单条最大字符数
  - 长期记忆: 持久化存储，支持向量语义检索，可配置返回条数、候选数、相似度阈值
  - 自动总结: 按配置轮数自动将短期记忆总结为长期记忆，支持上下文压缩时联动触发
  - 置顶记忆: 标记为 pinned 的记忆每轮必注入 System Prompt，不受语义检索过滤
  - 会话级并发锁: 同一会话的自动总结任务串行执行，避免并发写入冲突
  - 后台异步执行: 自动总结和上下文压缩触发的总结任务在后台异步运行，不阻塞消息处理
  - 记忆工具 (LLM Tool Call): `save_memory`、`search_memory`、`update_memory`、`delete_memory`
- **主动回复**:
  - 超时主动发言: 用户未发言超过配置分钟数后，AI 主动发起对话
  - N 轮触发回复: 群聊中每收到 N 条消息（含被动消息）触发一次主动回复
  - 定时回复工具: `schedule_reply` LLM Tool，支持 LLM 主动安排延迟回复
  - 主动回复支持文本清洗与分段发送
  - 区分私聊和群聊场景的主动消息后缀
  - WebUI 会话级主动回复设置控制
- **WebUI 登录认证**: 新增登录页面，支持配置用户名和密码，保护管理面板访问
- **消息引用回复**: LLM Tool `reply_with_quote`，支持引用上下文中特定历史消息进行回复
- **上下文消息 ID 注入**: 用户/被动消息自动注入 `[msg:ID]` 标记，为引用回复提供锚点
- **历史上下文图片剥离**: 历史消息中的图片替换为 `[Image]` 文本占位符，仅当前用户消息保留图片，减少 Token 消耗

### 改进
- 记忆管理器重构为 Getter 函数动态获取 Provider，解决插件加载先于 Provider 初始化的时序问题
- 增强记忆管理和上下文压缩的日志记录与逻辑

### 修复
- 修复主动回复时轮数计数逻辑：注册会话后改用 `reset_round_count`，确保每次回复后从零开始重新计数
- 修复记忆存储默认设置，将 `pinned` 默认值设为 `"true"`
- 修复自动总结和上下文压缩触发的总结任务改为后台异步执行

### 配置项新增
| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `enable_memory` | `true` | 启用记忆功能 |
| `short_term_max_count` | `30` | 短期记忆最大条数 |
| `short_term_max_chars` | `200` | 每条短期记忆最大字符数 |
| `long_term_max_count` | `200` | 长期记忆最大条数 |
| `long_term_retrieval_top_k` | `5` | 长期记忆检索返回条数 |
| `long_term_fetch_k` | `20` | 长期记忆检索候选数 |
| `long_term_enable_rerank` | `true` | 启用长期记忆重排 |
| `long_term_similarity_threshold` | `0.3` | 长期记忆相似度阈值 |
| `memory_summary_interval` | `5` | 自动总结触发轮数 |
| `memory_summary_recent_turns` | `5` | 总结参考最近轮数 |
| `enable_auto_summary` | `true` | 启用自动总结 |
| `enable_proactive` | `false` | 启用主动回复 |
| `proactive_timeout_minutes` | `30` | 超时主动发言分钟数 |
| `proactive_round_interval` | `0` | N 轮触发回复（仅群聊） |
| `web_auth_enabled` | `false` | 启用 WebUI 登录认证 |
| `web_username` | `admin` | WebUI 登录用户名 |
| `web_password` | `""` | WebUI 登录密码 |

## [1.1.1] - 2026-06-03

### 新增
- **图片处理增强**:
  - 纯图片消息自动被动记录到上下文（无需文字触发）
  - 图片统一转换为 base64 data URL，兼容所有 Provider（OpenAI / Anthropic 等）
  - 支持提取引用消息（Reply）中的图片一并发送给 LLM
  - 新增图片文件存储服务（ImageStore），按 sha256 去重，避免重复存储
  - 数据库新增 `CEImage` 模型和 `ImageRepository`，实现图片持久化管理
- **分段模式增强**: 新增 `split_mode` 配置项，支持三种分段模式
  - `sentence`: 按标点符号分段（经典模式）
  - `newline`: 仅按换行符分段，保持每行完整
  - `smart`: 智能分段，保护对话引号文本不被劈断，纯叙述行按标点细分
- **文本清洗功能**:
  - 新增 `enable_text_clean` 配置项，对 LLM 回复进行后处理清洗
  - 支持去除 Emoji、括号及内容（动作描写/心理活动）、句尾多余字符
  - 支持自定义句尾清理正则表达式
- **引用回复上下文**: 用户消息自动附加引用消息的发送者和内容摘要，帮助 LLM 理解对话上下文
- **会话级异步锁**: 同一会话的消息串行处理，避免并发写入导致数据不一致
- **模态能力检测**: 自动从 Provider 获取模型支持的模态列表（text/image/tool_use），发送前过滤不支持的内容类型
- **WebUI LLM 预览**: 新增会话 LLM 预览 API，展示发送给 LLM 的完整上下文、System Prompt、工具列表和 Token 估算

### 改进
- 分段发送逻辑重构为三模式架构，使用 `re.finditer` 替代 `re.split`，提升匹配准确性
- Token 上下文限制自动回填优化，仅在值变化时持久化配置，避免每条消息都写磁盘
- 被动消息处理统一纳入 `_load_compress_save` 流程，去除重复的压缩/保存逻辑
- 被动记录消息新增 `message_id` 字段，支持消息溯源
- Web 服务器 JSON 序列化使用 `default=str`，避免特殊对象序列化异常
- WebUI 前端样式优化

### 修复
- 修复事件循环获取方式：`asyncio.get_event_loop()` -> `asyncio.get_running_loop()`，避免在异步上下文中获取错误的事件循环
- 修复配置保存的异步问题

### 配置项新增
| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `split_mode` | `sentence` | 分段模式: `sentence` / `newline` / `smart` |
| `enable_text_clean` | `false` | 启用文本清洗 |
| `clean_emoji` | `true` | 去除 Emoji |
| `clean_brackets` | `true` | 去除括号内容 |
| `clean_trailing_chars` | `true` | 清理句尾字符 |
| `trailing_chars_pattern` | `[~～\\.。!！?？…·•\\-—_\\s]+$` | 句尾清理字符 (正则) |

## [1.1.0] - 2026-06-03

### 新增
- **被动消息记录**: 群聊中未触发回复的消息也可记录到上下文，丰富 LLM 对群聊的感知
  - 使用 `observed` 角色标记被动消息，避免压缩器将其计为独立轮次
  - 调用 LLM 前自动转为 `user` 角色，兼容 API 格式
- **Token 安全截断**: 调用 LLM 前自动检测上下文 Token 总量，超出阈值时从最旧消息开始裁剪
  - 优先裁剪被动记录的大量历史消息
  - 引入 `TokenEstimator` 进行精确 Token 估算
- **分段发送**: 将 LLM 回复按标点符号拆分为多条消息分段发送，模拟真人打字节奏
  - 支持自定义分段正则、最大分段数、发送间隔
- **工具调用增强**: 兼容 async generator 类型的插件 Tool handler，正确收集 yield 结果

### 改进
- 压缩器轮次拆分逻辑优化，`observed` 消息归入当前轮次而非独立开轮

### 配置项新增
| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `enable_passive_record` | `false` | 启用被动记录群聊消息 |
| `enable_split_send` | `false` | 启用分段发送 |
| `split_pattern` | `[。！？\n]` | 分段匹配符号 (正则) |
| `max_segments` | `5` | 最大分段数 |
| `split_delay_ms` | `800` | 分段发送间隔 (毫秒) |

## [1.0.0] - 2026-06-02

### 新增
- **深度消息劫持**: 完全替代 AstrBot 自带聊天管道，拦截所有消息
- **用户识别**: 群聊/私聊消息自动添加 `{{user}{昵称}({ID})}说：` 前缀
- **上下文管理**:
  - 群聊共享上下文，私聊独立隔离
  - 双模式压缩: 轮数限制 / Token 阈值 LLM 总结
  - Token 估算 (中文/英文混合)
- **人格管理**: 独立于 AstrBot 的 CRUD 人格系统
- **Tool Calls**:
  - 扫描所有已注册工具 (内置 + 插件 + MCP)
  - 工具描述写入 System Prompt + 原生 Function Calling
  - Tool Call 循环执行 (最多 10 轮)
- **WebUI 管理面板**:
  - 独立 aiohttp 服务
  - 人格管理 (CRUD)
  - 会话管理 (查看、删除)
  - 压缩配置
  - 用户标识格式配置
  - 工具管理 (启用/禁用)
- **数据库**: 独立 SQLAlchemy + 独立 MetaData，支持 SQLite/MySQL
- **命令透传**: 自动检测其他插件的命令处理器并跳过
- **多平台支持**: QQ OneBot (aiocqhttp) / Telegram
