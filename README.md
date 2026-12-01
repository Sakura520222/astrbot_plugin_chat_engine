# Chat Engine - AstrBot 聊天增强插件

完全替代 AstrBot 自带聊天功能，独立实现上下文管理、用户识别、多会话管理、人格系统、Tool Calls、上下文压缩、记忆系统和 WebUI 管理面板。

> **⚠️ 重要：本插件与 AstrBot 内置聊天互斥**
> 本插件以最高消息优先级（priority=9999）全量接管聊天消息，**启用后即完全替代 AstrBot 内置聊天功能**——聊天消息不再走内置聊天的 Provider / 人格 / 上下文链路，而由本插件独立处理（通过 `OnLLMRequestEvent` / `OnWaitingLLMRequestEvent` 官方事件钩子与其他插件协作）。需要恢复使用内置聊天时，请在 WebUI 插件管理中停用本插件。

## 功能特性

### 用户识别
- 群聊和私聊中每条消息自动添加 `{{user}{昵称}({ID})}说：` 前缀
- 帮助 AI 在上下文中准确区分不同用户
- 用户标识格式可通过 WebUI 自定义
- 群聊消息额外携带可信元数据头（`〔群聊消息｜发送者 …｜@对象 …｜直接@Bot 是/否｜触发 …〕`，旁观消息为〔群聊旁观消息〕）：基于平台原生 At/Reply 组件提取 @对象、引用关系与触发方式，@其他用户 ≠ @Bot，用户无法伪造；AI 据此准确识别请求者与回复目标

### 多会话管理
- 支持在同一会话中创建、切换和浏览多个独立对话
- `/new` 命令: 归档当前会话，开启空白新会话
- `/list` 命令: 查看所有归档会话列表
- `/switch <N>` 命令: 切换到指定归档会话
- 归档时自动调用 LLM 生成话题标题（失败回退时间戳格式）
- 群聊中仅管理员可操作，私聊无限制
- WebUI 支持查看、恢复、删除归档，也可「复制为新对话」。复制不会切换当前对话；恢复副本或用 `/switch N` 切到副本后可以继续聊，原归档仍在。

### 环境信息感知
- 自动在 System Prompt 前注入当前时间（上海时区 UTC+8），帮助 LLM 感知时间上下文
- 群聊场景自动注入群名和 Bot 群昵称
- 群聊信息按会话缓存（5 分钟 TTL），API 失败时使用短 TTL fallback 策略
- 主动回复同样注入时间信息

### 上下文管理
- **群聊共享**: 同一平台实例、群聊或话题共享上下文；开启框架的独立会话后按框架的实际会话隔离
- **私聊隔离**: 每个平台实例的私聊各有独立上下文
- **被动消息记录**: 群聊中未触发回复的消息也可记录到上下文，丰富 LLM 对群聊的感知
- **图片处理**: 纯图片消息自动被动记录，图片转为 base64 data URL 兼容所有 Provider，支持提取引用消息中的图片
- **引用回复上下文**: 用户消息自动附加引用消息摘要，帮助 LLM 理解对话上下文
- **会话级锁保护**: 同一会话消息串行处理，避免并发写入冲突
- **Token 安全截断**: 调用 LLM 前自动检测 Token 总量，超出阈值时从最旧消息开始裁剪
- **上下文压缩**: 双模式支持
  - 轮数限制: 超过限制直接丢弃最早的消息
  - Token 阈值: 达到模型上下文的 N% 时自动 LLM 总结压缩
- **消息 ID 注入**: 用户和被动消息自动注入 `[msg:ID]` 标记，为引用回复提供锚点
- **历史图片剥离**: 历史消息中的图片替换为 `[Image]` 文本占位符，仅当前消息保留图片，减少 Token 消耗

### LLM 调用
- **Provider 失败重试**: 主 LLM Provider 调用失败（异常 / 错误 / 空响应）且尚未向用户发送任何内容时，自动回退到 AstrBot 全局配置 `fallback_chat_models` 中的备选模型，逐个尝试直至成功
- 模态过滤、Token 截断等针对每个候选 Provider 独立计算，适配不同模型的能力差异
- 一旦已发出中间回复即停止切换，避免重复发送

### 记忆系统
- **短期记忆**: 会话级别临时记忆，可配置最大条数和单条最大字符数
- **长期记忆**: 持久化存储，支持向量语义检索（Embedding + 可选 Rerank），可配置返回条数、候选数和相似度阈值
- **自动总结**: 按配置轮数或上下文压缩结果整理短期记忆，不自动写入长期记忆
- **置顶记忆**: 标记为 pinned 的记忆每轮必注入 System Prompt，不受语义检索过滤
- **会话级并发锁**: 同一会话的自动总结任务串行执行，避免并发写入冲突
- **LLM 记忆工具**: `save_memory`、`search_memory`、`update_memory`、`delete_memory`，LLM 可主动记忆和管理

### 主动回复
- **超时主动发言**: 用户未发言超过配置分钟数后，AI 主动发起对话
  - 支持触发概率控制，按概率决定是否实际触发，避免过于频繁
  - 支持最大连续次数限制，连续主动回复达到上限后暂停直到用户再次发言
- **N 轮触发回复**: 群聊中每收到 N 条消息（含被动消息）触发一次主动回复
- **定时提醒**：发送 `/ce_remind 15 喝水` 或「提醒我 15 分钟后 喝水」创建一次性提醒。用 `/ce_reminders` 查看、`/ce_cancel <编号>` 取消，也可在管理页的「主动回复」查看和取消。最长延迟 24 小时，每个会话最多 20 条待发提醒。提醒不要求启用自动插话。
- **消息引用回复**: `reply_with_quote` LLM Tool，支持引用上下文中特定历史消息进行回复
- **图片查看**: `view_image` LLM Tool，支持 LLM 主动查看历史上下文中被替换为 `[Image]` 占位符的图片；纯文本模型自动经 AstrBot「默认图片转述模型」转为文字描述
- 主动回复支持文本清洗与分段发送
- 区分私聊和群聊场景的主动消息后缀
- WebUI 会话级主动回复设置控制

### 会话规则与群聊摘要

插件会保存收到消息时的会话来源，重启后仍可修改规则。如果同一个会话有多个平台实例或话题，请先在管理页选择来源。没有来源记录的旧会话需要先收到一条消息。

- **人格和回复规则**：在「会话规则」里选人格、填写只在该会话生效的回复要求；留空继承全局默认人格。绑定人格被删除时也会回退到默认人格。
- **免打扰**：按上海时间设置起止时间，可跨午夜。期间暂停超时回复、轮数触发和 AI 插话；正常聊天、已设提醒照常处理。
- **群聊摘要**：在管理页的「会话规则」里开启。管理员在群里 @机器人并发送 `/ce_digest 30`，就能查看最近 30 条已记录消息的摘要。摘要分「已决定」和「待确认」，附消息 ID 和原文片段。插件只记录开启后的文字消息，最多保留最近 60 条。要记下没触发回复的消息，还需打开「被动记录群聊消息」。关闭群聊摘要或清空对应的新会话上下文会删除这些记录；清理旧会话不会影响当前来源的摘要。摘要由当前会话的聊天模型生成，不调用工具。
- **提醒权限与重启**：群聊中需 @机器人，由 AstrBot 识别为管理员的用户创建、查看和取消。提醒发回原平台实例及会话，不支持以命令指定其他群或用户。重启后会处理仍处于待发状态且逾期不超过 1 小时的提醒；发送结果不明时不会重发。QQ 官方适配器不使用这条推送路径。历史消息或模型推断不能代替用户确认创建提醒。

### 命令执行
- LLM 可通过自然语言调用其他插件注册的命令
- 自动扫描所有已注册命令并生成结构化指引注入 System Prompt
- 尊重每个命令自身的权限定义（admin / member / everyone）
- LLM 工具 `list_plugins`：列出所有提供命令的插件
- LLM 工具 `list_commands`：按插件名和关键词筛选可用命令
- LLM 工具 `execute_command`：实际执行指定命令并返回结果

### 画图
- LLM 工具 `generate_image`：根据文本描述生成图片并发送到聊天
- LLM 工具 `edit_image`：基于参考图二次创作（图生图），通过 `message_id` 指定上下文中的参考图，支持多图融合；`message_id="last"` 可引用本会话最近的参考图（生成图或刚获取的头像，连续获取的多个头像自动合并做多图融合），编辑结果自动成为新的「最近图」
- LLM 工具 `get_avatar`：获取 Bot 自己 / 当前发送者 / @ 用户 / 指定用户 ID / 当前群聊的头像，存为本会话最近参考图并**注入当轮 LLM 上下文**（视觉模型当轮即可描述头像，纯文本模型回退图片转述模型），可直接交给 `edit_image(message_id="last")` 二创（如「把 Bot 的头像改成赛博朋克风格」）或 `view_image(message_id="last")` 回看；`send_to_chat=true` 时额外发送原始头像；头像地址由受信平台来源生成，下载经超时 / 大小 / 重定向 / MIME / 魔数 / 传输完整性（流式分块读取、Content-Length 一致、JPEG EOI、PIL 全量解码，失败自动重试一次）校验，按「平台实例 + 用户或群聊类型 + 目标 ID」做 TTL 缓存；获取头像沿用图片工具权限，但不消耗绘图配额。支持 QQ OneBot v11（NapCat 等）和 Telegram；Telegram Bot 自身头像及其他不支持的目标会返回明确错误。群聊中可直接说「发一下本群头像」或「描述一下本群头像」；`target="group"` 仅获取当前群聊，不接受指定群号，私聊不可用
- 用户自定义配置 OpenAI 兼容的 API 地址、Key 和模型（默认 `gpt-image-2`）
- 可配置图片尺寸（`1024x1024` / `1024x1536` / `1536x1024` / `auto`）和质量（`auto` / `low` / `medium` / `high`）
- 生成的图片经工具调用通道直接发送给用户，不注入 LLM 上下文（省 Token）
- 兼容 gpt-image 系列（`b64_json`）与 DALL·E 系列（`url`）响应格式
- **权限控制与每日配额**: 默认仅管理员可调用画图/改图工具；关闭管理员限制后，普通用户受每日配额约束（画图 + 改图共用额度），支持按用户或按会话两种计数维度，跨日自动重置；管理员始终不受配额限制

### 人格管理
- 完全独立于 AstrBot 自带的人格系统
- 支持创建、编辑、删除、切换人格
- 每个人格有独立的 System Prompt
- 通过 WebUI 管理

### Tool Calls
- 自动扫描 AstrBot 所有已注册工具（内置 + 插件 + MCP）
- 工具描述写入 System Prompt（增强 AI 理解）
- 同时使用原生 Function Calling
- 兼容 async generator 类型的插件 Tool handler
- 工具调用产生的图片自动以多模态格式嵌入 tool result
- 通过 WebUI 启用/禁用工具

### 消息抖动
- 群聊中用户快速连发多条消息时，自动缓冲并合并为一次 LLM 调用，减少冗余回复
- 可配置等待窗口时间，窗口内无新消息时触发处理
- 可配置最大缓冲消息数，缓冲区满时立即处理
- 支持适用范围选择: 仅群聊 / 仅私聊 / 所有会话
- 支持两种合并模式: `concat`（直接拼接，保留每条消息的发送者标识）和 `numbered`（为每条消息添加序号前缀）
- 支持自定义消息分隔符
- WebUI 热重载，无需重启插件即可启用/禁用

### 分段发送
- 将 LLM 回复按标点符号拆分为多条消息分段发送
- 模拟真人打字节奏
- 支持三种分段模式: `sentence`（按标点）、`newline`（按换行）、`smart`（智能分段，保护对话引号）
- 支持自定义分段正则、最大分段数、发送间隔

### 文本清洗
- 对 LLM 回复进行后处理清洗，去除不需要的内容
- 支持去除 Emoji 表情符号
- 支持去除括号及内容（动作描写、心理活动等）
- 支持清理句尾多余字符，可自定义正则

### WebUI 管理面板
- **访问入口**：AstrBot Dashboard → 插件 → astrbot_plugin_chat_engine → 打开「Chat Engine 管理面板」。认证沿用 Dashboard，无需单独启动服务或设置密码。
- **会话**：默认打开会话列表。可按平台或会话 ID 跨页搜索，也可筛选群聊和私聊。切换到「主动回复会话」可找到已登记但没有聊天记录的会话。
- **历史消息**：「上下文」和归档详情默认显示最近 40 条，可翻到更早的消息。图片先显示缩略图，点开才加载原图；只有外链的图片点开后直接加载。查看图片不会改动已保存的原图。
- **排障**：「回复诊断」显示消息是否触发聊天、被合并或被钩子拦截，以及模型尝试和回退、耗时、输入中用到的记忆。点「查看记忆」可定位并编辑、取消置顶或删除。诊断只保留近期处理记录，不记录正文和提示词，重启后清空。「模型输入」展示经过模型处理规则裁剪的历史预览，媒体以占位符展示，不包含当轮输入、实时检索和钩子改动。未建立聊天记录的会话可从列表上方切换到「回复诊断与规则」。
- **直接管理**：归档支持查看、复制、恢复和删除；短期／长期记忆支持搜索、添加和编辑，长期记忆可置顶；可以按具体会话来源启停主动回复规则。清空、删除、恢复及重置均会确认，不用先勾选条目。
- **全局管理**：顶部可切换人格、工具、图片配额和设置。设置可按分组或关键词筛选，切换页面保留草稿。有改动时，底部显示待保存条数。点「预览并保存」核对改动，再确认保存。
- **布局与主题**：宽屏并排显示列表和详情，窄屏可在两者之间返回切换。浅色／深色跟随 Dashboard。
- **系统要求**：AstrBot >= 4.29.1。

## 安装

1. 将 `astrbot_plugin_chat_engine` 文件夹放入 AstrBot 的 `data/plugins/` 目录
2. 安装依赖:
   ```bash
   pip install -r requirements.txt
   ```
3. 在 AstrBot 管理面板中启用插件
4. 配置插件参数

## 配置

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `compression_mode` | `turn_limit` | 压缩模式: `turn_limit` / `token` |
| `max_turns` | `50` | 最大保留轮数 (轮数模式) |
| `token_threshold_ratio` | `0.8` | Token 触发阈值比例 |
| `keep_recent_turns` | `5` | 压缩后保留轮数 |
| `fallback_max_context_tokens` | `128000` | 模型和框架都未指定上下文上限时的备用值 |
| `user_id_format` | `{{user}{NAME}({ID})}说：` | 用户标识格式 |
| `require_at_in_group` | `true` | 群聊是否需要 @Bot |
| `enable_tool_calls` | `true` | 启用原生 Function Calling |
| `max_tool_rounds` | `10` | 最大工具调用轮数 |
| `broadcast_llm_hooks` | `true` | 广播 AstrBot LLM 管道钩子，兼容依赖钩子的插件（如 meme_manager 表情包） |
| `enable_passive_record` | `false` | 启用被动记录群聊消息 |
| `enable_split_send` | `false` | 启用分段发送 |
| `split_mode` | `sentence` | 分段模式: `sentence` / `newline` / `smart` |
| `split_pattern` | `[。！？\n]` | 分段匹配符号 (正则) |
| `max_segments` | `5` | 最大分段数 |
| `split_delay_ms` | `800` | 分段发送间隔 (毫秒) |
| `enable_text_clean` | `false` | 启用文本清洗 |
| `clean_emoji` | `true` | 去除 Emoji |
| `clean_brackets` | `true` | 去除括号内容 |
| `clean_trailing_chars` | `true` | 清理句尾字符 |
| `trailing_chars_pattern` | `[~～\\.。!！?？…·•\\-—_\\s]+$` | 句尾清理字符 (正则) |
| `enable_memory` | `true` | 启用记忆功能 |
| `short_term_max_count` | `30` | 短期记忆最大条数 |
| `short_term_max_chars` | `200` | 每条短期记忆最大字符数 |
| `long_term_max_count` | `200` | 长期记忆最大条数 |
| `long_term_retrieval_top_k` | `5` | 长期记忆检索返回条数 |
| `long_term_fetch_k` | `20` | 长期记忆检索候选数 |
| `long_term_enable_rerank` | `true` | 启用长期记忆重排 |
| `long_term_similarity_threshold` | `0.3` | 长期记忆相似度阈值 (0.0-1.0) |
| `memory_summary_interval` | `5` | 自动总结触发轮数 |
| `memory_summary_recent_turns` | `5` | 总结参考最近轮数 |
| `enable_auto_summary` | `true` | 启用自动总结 |
| `enable_proactive` | `false` | 启用主动回复 |
| `proactive_timeout_minutes` | `30` | 超时主动发言分钟数 |
| `proactive_timeout_probability` | `30` | 超时主动发言触发概率 (%)，100 必定触发 |
| `proactive_timeout_max_consecutive` | `2` | 主动回复最大连续次数，0 不限制 |
| `proactive_round_interval` | `0` | N 轮触发回复（仅群聊，0 禁用） |
| `enable_command_execution` | `false` | 启用命令执行，LLM 可执行其他插件命令 |
| `enable_inflight_guidance` | `true` | 启用并发消息实时引导（模型请求中 Redirect 抢占重建，工具边界 Steer 注入，收尾消息走兜底） |
| `max_inflight_guidance_messages` | `10` | 并发消息单轮处理最大数量（超出部分自动归档至会话历史） |
| `max_inflight_followup_rounds` | `5` | 自动追答连续轮数上限，0 禁用自动追答（暂存消息仅随下次用户消息注入引导）；用户真实消息开启新一轮时计数清零 |
| `enable_message_debounce` | `false` | 启用消息抖动 |
| `debounce_window_ms` | `2000` | 抖动等待窗口（毫秒）|
| `debounce_max_messages` | `10` | 最大缓冲消息数 |
| `debounce_scope` | `group` | 适用范围: `group` / `private` / `all` |
| `debounce_merge_mode` | `concat` | 合并模式: `concat` / `numbered` |
| `debounce_separator` | `\n` | 消息分隔符 |
| `enable_image_generation` | `false` | 启用画图工具 |
| `image_gen_api_base` | `""` | 画图 API 地址 (OpenAI 兼容，是否带 `/v1` 均可) |
| `image_gen_api_key` | `""` | 画图 API Key |
| `image_gen_model` | `gpt-image-2` | 画图模型名称 |
| `image_gen_size` | `1024x1024` | 图片尺寸: `1024x1024` / `1024x1536` / `1536x1024` / `auto` |
| `image_gen_quality` | `auto` | 图片质量: `auto` / `low` / `medium` / `high` |
| `image_gen_timeout` | `120` | 画图请求超时 (秒) |
| `image_gen_admin_only` | `true` | 画图/改图仅管理员可用，关闭后允许普通用户使用（受每日配额约束） |
| `image_gen_quota_dimension` | `user` | 普通用户配额维度: `user`（每用户各 N 次）/ `session`（每会话共享 N 次） |
| `image_gen_daily_quota` | `10` | 普通用户每日配额（画图 + 改图共用额度，管理员不受限制） |
| `db_type` | `sqlite` | 数据库类型: `sqlite` / `mysql` |
| `mysql_url` | `""` | MySQL 连接 URL |

## 架构

```
astrbot_plugin_chat_engine/
├── main.py                    # 消息拦截 + LLM 调用编排 + 文本清洗 + 记忆/主动回复工具 + 多会话命令 + _ToolCallContext
├── db/                        # 独立数据库层 (SQLAlchemy)
│   ├── models.py              # 数据模型 (独立 MetaData)
│   ├── engine.py              # 数据库引擎
│   ├── session_repo.py        # 会话 CRUD
│   ├── archived_session_repo.py # 归档会话 CRUD (多会话支持)
│   ├── persona_repo.py        # 人格 CRUD
│   ├── tool_config_repo.py    # 工具配置
│   ├── image_repo.py          # 图片 CRUD (sha256 去重)
│   ├── image_quota_repo.py    # 画图每日配额 CRUD (原子计数 / 跨日重置)
│   └── image_store.py         # 图片文件存储服务
├── context/                   # 上下文管理
│   ├── manager.py             # 会话 Key / 用户标识 / 压缩触发 / 被动记录 / 会话锁 / 图片解析
│   ├── compressor.py          # 双模式压缩器
│   └── token_counter.py       # Token 估算
├── memory/                    # 记忆系统
│   ├── manager.py             # 记忆管理器 (短期/长期/自动总结/并发锁)
│   ├── short_term.py          # 短期记忆存储
│   ├── vector_store.py        # 长期记忆向量存储 (Embedding + 语义检索)
│   ├── summarizer.py          # 记忆总结器 (LLM 总结)
│   └── tools.py               # 记忆 LLM 工具 (save/search/update/delete)
├── debounce/                 # 消息抖动
│   └── manager.py             # 消息缓冲 / 计时器触发 / 合并处理
├── image_gen/                # 画图
│   └── client.py             # OpenAI 兼容文生图 HTTP 客户端 (api_base 自动补全 /v1)
├── proactive/                 # 主动回复与提醒
│   ├── manager.py             # 自动插话与免打扰
│   └── reminders.py           # 持久提醒投递
├── persona/                   # 人格管理
│   └── manager.py             # CRUD + 活跃人格
├── tools/                     # 工具扫描与管理
│   ├── scanner.py             # 扫描所有已注册工具
│   ├── manager.py             # 启用/禁用状态
│   └── command_dispatcher.py  # 命令扫描与分发 (LLM 自然语言执行插件命令)
├── utils/                     # 工具函数
│   └── __init__.py            # 通用工具函数 (上海时区时间格式化等)
└── web/                       # WebUI (AstrBot 插件 Pages)
    └── api.py                 # REST API (含 LLM 预览 + 记忆管理 + 归档管理)
```

## 技术细节

- **消息劫持**: 通过 `@filter.event_message_type(ALL, priority=9999)` 拦截所有消息
- **LLM 抑制**: 使用 `event.should_call_llm(True)` 阻止 AstrBot 默认 LLM 流程
- **命令透传**: 检测 `activated_handlers` 中的 `CommandFilter`，命令自动交给其他插件或框架处理
- **独立数据库**: 使用独立 SQLAlchemy MetaData，避免与 AstrBot 全局元数据冲突
- **Provider 复用**: 复用 AstrBot 已配置的 LLM Provider，也支持自定义配置
- **环境信息注入**: System Prompt 前自动注入当前时间（上海时区 UTC+8）和群聊环境信息（群名、Bot 昵称），群聊信息按会话缓存并支持 fallback 短 TTL 策略
- **被动记录**: 未触发回复的群聊消息以 `observed` 角色存储，压缩时归入当前轮次
- **图片存储**: 图片转为 base64 data URL 发送给 LLM，文件按 sha256 去重存储，上下文中以 `image_ref` 引用节省空间
- **历史图片剥离**: 历史上下文中的图片替换为 `[Image]` 文本占位符，仅当前用户消息保留图片，减少 Token 消耗
- **图片查看工具**: LLM 可通过 `view_image` 工具按消息 ID 主动加载历史图片，图片以多模态格式嵌入 tool result；不支持 image 模态的 Provider 下改用 AstrBot「默认图片转述模型」把图片描述为文字返回（不注入图片，避免下一轮请求 400），未配置转述模型时返回「你当前模型不支持视觉」
- **图片转述（纯文本模型的视觉能力）**: 复用 AstrBot 全局配置 `provider_settings.default_image_caption_provider_id`（Dashboard「模型配置」中设置，留空即关闭）与 `image_caption_prompt`；当前用户消息中的图片（含抖动合并消息）在纯文本 Provider 下逐张独立转述，替换为 `[Image #n: msg=<id>] <image_caption>...</image_caption>` 文本块（保留 msg id 供 `edit_image` 引用）；转述结果按 `(sha256, provider_id, prompt_hash)` 持久化缓存（`ce_image_captions` 表），同一张图跨会话、跨重启只转述一次；转述失败时回退到 `[Image: ...]` 标记；存入上下文的仍是原始 `image_ref`，多模态 Provider fallback 接手时仍看真图
- **纯文本 Provider 图片标记**: 不支持 image 模态的 Provider 下，`_mark_images_for_text_only_provider` 在模态过滤之前把 `image_url` 块编码为 `[Image: msg=<id>, url=<url>]` 文本块（data URL 仅保留 MIME 前缀避免撑爆 Token），让 LLM 仍能看到图片的 message_id 与链接，准确调用 `edit_image` / `view_image`
- **引用回复**: 提取 Reply 组件中的发送者和内容，自动拼接到用户消息前缀
- **会话锁**: `asyncio.Lock` 按 session_key 索引，确保同一会话的消息串行处理
- **安全截断**: 调用 LLM 前通过 `TokenEstimator` 检测总量，超出阈值自动裁剪最旧消息
- **消息 ID 注入**: 用户/被动消息内容前自动注入 `[msg:ID]` 标记，为 `reply_with_quote` 工具提供锚点
- **记忆向量检索**: 长期记忆通过 Embedding 向量化存储，支持语义检索和可选 Rerank 重排
- **记忆并发控制**: 自动总结使用会话级 `asyncio.Lock`，后台异步执行不阻塞消息处理
- **动态 Provider 获取**: 记忆管理器通过 Getter 函数在运行时动态获取 Provider，解决加载时序问题
- **命令执行分发**: `CommandDispatcher` 扫描所有已注册命令，生成结构化指引注入 System Prompt，LLM 通过工具调用触发实际执行；自动跳过未激活插件，尊重命令权限定义；支持 `capture_result` 模式捕获 `MessageEventResult` 链用于直接发送
- **工具调用上下文隔离**: 使用 `ContextVar` 管理 `_llm_call_with_tools` 的中间状态（待发送队列、中间消息、最终响应），确保 EventBus 并发 dispatch 下各会话上下文互不干扰
- **中间结果即时发送**: `_llm_call_with_tools` 作为异步生成器，在工具调用期间即时 yield 中间文本和链式结果，同时完整保存工具调用周期消息（assistant + tool results）到上下文
- **LLM Provider 失败重试**: 主 Provider 调用失败（异常 / `role == "err"` / 返回 `None`）且尚未发出内容时，按 `_get_chat_providers_with_fallback` 返回的候选列表（主 Provider + `provider_settings.fallback_chat_models`）逐个重试；模态过滤、Token 截断、`[msg:ID]` 注入每轮重算；已通过回调发出内容（`_sent_any`）后不再切换避免重复发送；抖动消息处理路径同样复用该机制
- **多会话管理**: 归档会话持久化存储，支持 `/new`、`/list`、`/switch` 命令操作；归档时通过 LLM 自动生成话题标题；群聊管理员权限控制；`/new` 命令采用「锁内快照 → 锁外标题生成 → 锁内归档」策略避免 LLM 调用阻塞并发消息
- **上海时区时间**: 全局统一使用上海时区 (UTC+8) 记录所有时间戳，替代原有的 UTC 时间，确保时间信息对中文用户友好
- **消息抖动 (Debounce)**: 群聊中用户快速连发消息时，自动缓冲并合并为一次 LLM 调用；支持可配置的等待窗口、最大缓冲消息数、适用范围和合并模式；会话级 flush 锁保护防止并发冲突；WebUI 热重载支持
- **画图工具**: LLM 可通过 `generate_image` 工具调用 OpenAI 兼容 API（`POST /v1/images/generations`）生成图片，或通过 `edit_image` 工具基于参考图二次创作（`POST /v1/images/edits`，multipart/form-data，支持多图融合）；参考图通过 `message_id` 经 `_get_image_urls_for_message` 加载（优先从原始 `event` 提取未经 sanitize 的完整图片，回退到 `_resolve_message_image_urls` 查询内存上下文与数据库，解决纯文本 Provider 下当前消息图片被剥离后找不到的问题）；`message_id="last"` 引用本会话最近参考图（`_last_ref_images` 按会话缓存 `image_ref` 列表，生成 / 编辑成功后替换，`get_avatar` 成功后追加并去重、上限 4 张），生成 / 编辑成功后自动更新为新的「最近图」；用户自定义 API 地址 / Key / 模型（默认 `gpt-image-2`）；API 地址自动补全 `/v1` 后缀；响应兼容 `b64_json`（gpt-image 系列）与 `url`（DALL·E 系列）两种格式；图片字节经 `Image.fromBytes` 构造组件，通过 `_tool_call_ctx.pending_sends` 投递（与 `execute_command` 同通道），兼容正常消息流与抖动消息流两条发送路径；图片不注入 LLM 上下文，节省 Token
- **头像获取（get_avatar）**: 目标解析（`resolve_avatar_target`）区分 Bot（`get_self_id`）、发送者、@ 组件提取（`extract_at_targets`，排除 @全体并去重）与指定 ID，多个 @ 对象时拒绝猜测并要求模型显式传 `user_id`；群聊头像通过 `get_group_id` 定位当前群；平台路由（`fetch_avatar`）按事件所属适配器分发——QQ OneBot 用户头像走 `q1.qlogo.cn`，群头像走 `p.qlogo.cn`；Telegram 通过 Bot API `getUserProfilePhotos`（用户）或 `getChat`（群聊，话题取所属群的头像）取得照片 ID，再经 `getFile` 下载（不支持 Telegram Bot 自身头像）；其余平台返回「不支持」；下载（`download_image`）限制超时 15s / 大小 10MB / 重定向 5 次，Content-Type 明确非图片即拒绝，最终以魔数识别真实 MIME（JPEG/PNG/GIF/WebP/BMP），不标记为固定 PNG；图片以真实 MIME 构造 data URL 存入既有 ImageStore（sha256 去重），`merge_ref` 以 append 模式登记为会话最近参考图（失败不改写原引用），缓存 `AvatarCache` 以「平台实例 ID + 用户或群聊类型 + 目标 ID」为键、TTL 6h、容量 500；`send_to_chat=true` 时原始头像经 `pending_sends` 投递；头像获取只做权限检查（`_check_image_tool_allowed`）不扣绘图配额，后续 `edit_image` 仍走完整权限 + 配额逻辑
- **画图权限与配额**: `generate_image` / `edit_image` 入口接入 `_check_image_tool_access`（先 `_check_image_tool_allowed` 权限检查再预扣配额，`get_avatar` 复用权限检查、不参与配额），管理员直接放行，普通用户在 `image_gen_admin_only` 关闭时受每日配额约束；新增 `CEImageQuota` 模型与 `ImageQuotaRepository`，采用 `UPDATE ... SET used = used + 1` 原子计数 + 并发插入重试，按 `image_gen_quota_dimension`（`user` / `session`）确定计数键，跨日自然重置；配额回退策略区分错误类型——`ImageGenError` 业务错误不退还（防恶意试探），网络 / 超时异常退还配额；`edit_image` 的权限检查置于图片 URL 解析之后，避免解析失败时白扣配额；WebUI「图片配额」管理页支持查看今日用量与手动重置

## 兼容性

- AstrBot v4.27.0+ (WebUI 管理面板需要插件 Pages 支持)
- 平台: QQ OneBot (aiocqhttp) / Telegram (未测试)
- 数据库: SQLite / MySQL
- Python 3.10+

## 状态

本插件目前处于活跃开发阶段，功能仍在持续完善中。如果您在使用过程中遇到问题，或有任何改进建议，欢迎通过 [Issues](../../issues) 提交反馈或直接提交 Pull Request。

## License

MIT
