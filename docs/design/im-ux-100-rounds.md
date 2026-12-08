# Nika IM 体验 100 轮场景化打磨记录

状态：进行中（2026-12-04 启动，方案 A：连续推进 100 轮）。
基线：`main@4bf2710`（`tests/test_channels_http.py` + `tests/test_scheduler_delivery.py` 98 passed）。

## 评分维度

每轮针对一个真实用户时刻，按以下四维记录优化前 → 优化后（1–5 分）：
- **响应确定性**：消息有没有被接住、控制指令有没有生效、双端状态是否一致。
- **等待透明度**：长任务进行时，用户能否看清谁在干活、干到哪一步、是否在重试。
- **操作直达性**：停止、拍板、切分身、续跑、看附件能否一步完成。
- **阅读自然度**：排版是否贴合 IM 阅读，报错是否说人话，技术细节是否恰当收纳。

## 100 轮总览矩阵

| 轮次 | 阶段 | 用户场景 | 核心改动 | 四维评分（前→后） | 验证 |
| --- | --- | --- | --- | --- | --- |
| R01 | 1 | 在 Web 点停止/切分身，飞书卡片正文和按钮被清空 | `FeishuStateSyncListener` 缓存卡片视图，以顶部引用条更新状态并保留正文/按钮，补齐 `SWITCHED` | 1/2/2/2 → 5/4/5/4 | `test_r01_state_sync_preserves_card_body_and_buttons` |
| R02 | 1 | 在飞书发 `@bot /stop`，Web 端仍显示运行中 | `FeishuAdapter` 剥离 `@_user_N` 前缀，`/stop` 统一走 `apply_control` 广播 `state_sync(stopped)` | 2/2/3/3 → 5/4/5/4 | `test_r02_feishu_text_stop_uses_control_and_emits_sync` |
| R03 | 1 | 手机上发完消息没动静，不确定 Bot 收没收到 | 入站成功后立即调用飞书 `message_reaction` 打 👀（`EYES`）回执 | 2/2/3/4 → 5/4/4/5 | `test_r03_inbound_feishu_message_reacts_immediately` |
| R04 | 1 | 任务跑着又补了一句，不知道有没有插进去 | 本端/跨端 `STEERED` 均在卡片顶部显示「💬 已插入补充指令：摘要」 | 2/2/3/3 → 5/5/4/4 | `test_r04_feishu_steer_updates_own_card_banner` |
| R05 | 1 | 手抖连点两次停止/审批，毫无反馈 | 失效审批与空闲停止广播 `NOTICE`，卡片显示「已处理或已失效 / 当前没有正在执行的任务」 | 2/2/2/3 → 5/4/5/4 | `test_r05_idle_or_stale_card_action_surfaces_notice` |
| R06 | 1 | 点批准继续后，模型收到英文 `approve` 当指令 | `parse_lark_card_action` 改读 `note`/`text`，调度器默认填「已批准，继续执行」 | 3/3/3/2 → 4/4/4/5 | `test_r06_card_decision_uses_note_and_human_default` |
| R07 | 1 | 空闲时发 `/stop`，聊天框死寂 | 空闲 `/stop` 直接回一张轻量提示卡，并在已有卡片上更新状态条 | 2/2/2/3 → 5/4/5/4 | `test_r05_idle_or_stale_card_action_surfaces_notice` |
| R08 | 1 | 飞书 webhook 重推同一条消息，重复打卡/发回执 | `IngestOutcome.duplicate` 标记重推，跳过一次表情回执且不重复建任务 | 3/3/3/3 → 5/4/4/4 | `test_r03_inbound_feishu_message_reacts_immediately` |
| R09 | 1 | 群里 @Bot 后提示词带 `@_user_1`，陌生人误触发 | 白名单静默拦截；仅剥离消息开头 `@_user_N`，保留正文其他 @ | 3/3/3/3 → 5/4/4/5 | `test_r09_allowlist_and_mention_stripping_keep_prompt_clean` |
| R10 | 1 | 飞书与 Web 对当前焦点/运行态理解不一致 | `state_sync` 统一携带 `specialist`、`focus_specialist`、`active` | 3/3/3/3 → 5/5/4/4 | `test_r10_state_sync_carries_focus_and_active_specialist` |
| R11 | 2 | 飞书长任务只看得到 Step N，不知道在调什么工具 | `CardMeta.steps` 接通 `_encode_action_card`，折叠面板实时展示工具与参数摘要 | 3/1/3/3 → 4/5/4/5 | `test_r11_r13_r14_card_steps_panel_and_live_status` |
| R12 | 2 | Web 并行调用多个工具时名字串在一起 | `UnifiedPreviewBridge` 透传 `index`、`args_delta`、`args_summary` | 3/2/3/3 → 4/5/4/4 | `test_r12_preview_mapping_preserves_parallel_tool_index_and_args` |
| R13 | 2 | 第一步生成回复时卡片一直停在 thinking | 首步 `content` delta 触发「✍️ 正在生成回复…（已用时长）」 | 3/1/3/3 → 5/5/4/4 | `test_r11_r13_r14_card_steps_panel_and_live_status` |
| R14 | 2 | 模型超时重连时卡片装死 | `ATTEMPT_ENDED(will_retry)` / `attempt>=2` 显示「🔄 正在第 N 次重试」 | 2/1/3/3 → 4/5/4/4 | `test_r11_r13_r14_card_steps_panel_and_live_status` |
| R15 | 2 | 2s 节流把最后一帧进度吃掉 | `_pending_progress` + `flush_progress` 到点补发，轮末不空等 2s | 3/2/3/3 → 4/5/4/4 | `test_r15_r16_trailing_flush_and_transient_rate_limit` |
| R16 | 2 | 一次 429 限流导致永久降级、最终重复发两张卡 | 区分永久错误码与瞬时限流，瞬时失败保留原卡片在 finalize 原地重试 | 3/2/3/3 → 5/4/4/4 | `test_r15_r16_trailing_flush_and_transient_rate_limit` |
| R17 | 2 | 看不出哪一步工具成功还是失败、花了多久 | 复用 `nextloop.project_traces` 回填 `✓/✗` 与单工具耗时 | 3/2/3/3 → 4/5/4/5 | `test_r17_r18_r19_step_tracker_traces_pacing_and_snapshot` |
| R18 | 2 | 跑了 15 步以上或压缩上下文时用户心里没底 | `StepTracker` 合并 `compaction_count` 与长任务步数提示 | 3/2/3/3 → 4/5/4/4 | `test_r17_r18_r19_step_tracker_traces_pacing_and_snapshot` |
| R19 | 2 | 非流式模型不回 delta，步骤完全空白 | 消费 `SNAPSHOT`/`ATTEMPT_ENDED` 的 `snapshot.tool_calls` 生成步骤 | 3/1/3/3 → 4/5/4/4 | `test_r17_r18_r19_step_tracker_traces_pacing_and_snapshot` |
| R20 | 2 | Web 步骤条只有工具名，没有参数摘要与成败 | `TurnSteps` 渲染参数摘要、`✓/✗`、耗时与重试徽标 | 3/2/3/4 → 4/5/4/5 | `test_r20_web_steps_render_arg_summary_and_tool_outcomes` |
| R21 | 3 | 收到审批卡看不出到底要执行什么命令 | `build_approval_brief` 从 `session_events` 还原工具名、参数与风险范围展示在卡片顶部 | 3/3/2/3 → 5/5/5/5 | `test_r21_r29_approval_brief_shows_tool_args_and_child_context` |
| R22 | 3 | 想批准但附带一句「先跑单测」只能另发消息 | 飞书拍板改为 `form` 附言输入 + `form_value.note` 透传；Web 审批栏同步支持附言 | 3/3/2/4 → 5/4/5/5 | `test_r22_r23_r24_card_form_note_nicknames_and_handoff_banner`, `test_r28_web_approval_renders_brief_and_sends_note` |
| R23 | 3 | 卡片上英文分身名看不出谁在跑、谁卡住了 | 切换按钮显示中文昵称与 `● / ! / ✗ / ✓` 状态徽标 | 3/4/3/3 → 4/5/5/5 | `test_r22_r23_r24_card_form_note_nicknames_and_handoff_banner` |
| R24 | 3 | 分身 `handoff` 转交时不知道谁交给了谁 | `state_sync` 携带 `from_specialist`，横幅显示「分身转交：可达鸭 → 尼卡」 | 3/3/3/3 → 5/5/4/5 | `test_r22_r23_r24_card_form_note_nicknames_and_handoff_banner` |
| R25 | 3 | 派单后子分身步骤覆盖主分身步骤 | `CardStepsBoard` 按 session 注册独立 `StepTracker`，合并展示带身份前缀的步骤 | 3/2/3/3 → 4/5/4/5 | `test_r25_r26_shared_card_board_keeps_parent_and_child_steps` |
| R26 | 3 | 盲审期间卡片静默，看不出在请谁审 | `CONSULT` 任务桥接标记「盲审」并注册到 `CardStepsBoard` | 3/1/3/3 → 4/5/4/4 | `test_r25_r26_shared_card_board_keeps_parent_and_child_steps` |
| R27 | 3 | 点了早已过期的审批却继续执行 | `_check_native_approval_expired` 拦截过期审批并提示重新发起 | 2/3/3/3 → 5/5/5/4 | `scheduler._control_decide` + 全量回归 |
| R28 | 3 | Web 审批栏只有一句话，没有操作详情 | `need_decision` 事件携带 `approval_brief`，Web 渲染范围与参数列表 | 3/3/2/4 → 5/5/5/5 | `test_r28_web_approval_renders_brief_and_sends_note` |
| R29 | 3 | 子分身请求拍板时卡片显示的是主分身的套话 | `_resolve_card_decision` 返回真实 pending 子任务，卡片展示子分身身份与摘要 | 2/2/2/3 → 5/5/5/5 | `test_r21_r29_approval_brief_shows_tool_args_and_child_context` |
| R30 | 3 | 多分身并发下卡片回归保障 | 打通全量多分身调度/审批回归与门禁 | 3/3/3/3 → 5/5/5/5 | `./scripts/verify.sh` → 694 passed |
| R31 | 4 | Web 上传附件后模型完全不知道有文件 | `_web_envelope` 用共享 `format_attachments_block` 拼接附件路径进 `prompt` 落库 | 1/2/2/2 → 5/4/4/4 | `test_r31_web_attachments_are_formatted_into_prompt` |
| R32 | 4 | `lark_cli_event` 模式下图片/语音变 JSON 原文 | `_normalize_lark_cli_message` 保留 `message_type` 与媒体 JSON，兼容裸文本 | 1/2/2/2 → 5/4/4/4 | `test_r32_lark_cli_normalization_preserves_media_type` |
| R33 | 4 | 发截图给 Bot 却看不到图 | `VisionModelProvider` 按 `models.*.vision` 展开 OpenAI/Anthropic 原生图片块，未开启安全回退 | 2/3/3/3 → 5/4/4/5 | `test_r33_vision_provider_expands_images_and_falls_back` |
| R34 | 4 | 图文混排的 `post` 丢失图片所在段落位置 | `_parse_post_node` 在原位置插入 `[图片]`/`[媒体附件]` 锚点 | 3/3/3/3 → 4/4/4/5 | `test_r34_r38_feishu_media_edge_cases` |
| R35 | 4 | 富文本开头的 `@Nika` 被当成正文发给模型 | `_parse_post_text` 剥离首行首个 `at` 及 `bot_open_ids` 中的机器人提及 | 3/3/3/3 → 5/4/4/5 | `test_r34_r38_feishu_media_edge_cases` |
| R36 | 4 | 没配 ASR 时发语音只显示 `[audio: voice.ogg]` | 明确提示「未配置语音转写，原音频已存附件，可用本地工具转写或请用户发文字」 | 2/3/2/2 → 5/4/4/4 | `test_r34_r38_feishu_media_edge_cases` |
| R37 | 4 | 合并转发聊天记录时模型凭空编造内容 | 明确说明飞书未附带子消息正文，提示请用户截图或复制关键段落 | 2/3/2/2 → 5/4/4/4 | `test_r34_r38_feishu_media_edge_cases` |
| R38 | 4 | 发表情包或视频提示「不支持的消息类型」 | `_STANDALONE_MEDIA_MAP` 支持 `sticker`（图片）与 `media`（视频）下载落盘 | 2/3/2/3 → 5/4/4/4 | `test_r34_r38_feishu_media_edge_cases` |
| R39 | 4 | Web 上传大文件只报 `附件上传失败: 413` | 413 时提示「附件超过大小上限（最大 32MB），请压缩后再试」 | 3/3/3/2 → 4/4/4/5 | `test_r39_web_composer_explains_oversize_upload` |
| R40 | 4 | 多模态入站全链路回归 | 打通飞书/Web/视觉模型多模态门禁 | 3/3/3/3 → 5/5/5/5 | `./scripts/verify.sh` → 699 passed |
| R41 | 5 | 飞书里想看有哪些命令、想归档或开新话题 | `feishu_commands.py` 支持 `/help`、`/archive`、`/new` | 2/2/2/3 → 5/4/5/5 | `test_r41_r48_feishu_slash_commands_and_dm_new_topic` |
| R42 | 5 | 在飞书直接切分身或工作区不想开网页 | 支持 `/agent [角色]`、`/ws [目录]`，新私聊首条命令即可生效 | 2/2/2/3 → 5/4/5/5 | `test_r41_r48_feishu_slash_commands_and_dm_new_topic` |
| R43 | 5 | 发 `/src/foo.py` 被误判为未知命令 | `is_path_like` 与 Web 规则一致，路径原样进入模型 | 3/3/3/3 → 5/4/4/4 | `test_r41_r48_feishu_slash_commands_and_dm_new_topic` |
| R44 | 5 | Webhook 模式下私聊引用回复被拆成新话题 | Webhook 与 WS 统一仅按 `thread_id` 拆话题，`root_id` 不拆私聊 | 2/3/3/3 → 5/4/4/4 | `test_r44_r45_r47_reply_anchor_and_thread_consistency` |
| R45 | 5 | 回复一条历史消息说「把这个改了」，Bot 不知道指哪条 | `enrich_feishu_inbound_context` 拉取 `parent_id` 原文注入 `[Quoted Message]` | 2/2/3/3 → 5/4/4/5 | `test_r44_r45_r47_reply_anchor_and_thread_consistency` |
| R46 | 5 | 群里 @Bot 说「按刚才大家说的改」没有上下文 | 自动拉取最近 6 条群消息，非白名单发言人 HTML 转义并标记只读 | 2/2/3/3 → 5/4/4/5 | `test_r44_r45_r47_reply_anchor_and_thread_consistency` |
| R47 | 5 | 卡片总在聊天底部另起一条，不好对照原消息 | `ReplyTarget.metadata.reply_to_message_id` 让非话题卡片回复触发消息 | 3/3/3/3 → 5/4/5/5 | `test_r44_r45_r47_reply_anchor_and_thread_consistency` |
| R48 | 5 | `/new` 后私聊仍沿用旧上下文 | `resolve_dm_thread_key` 基于 `threads.archived_at` 轮转出 `feishu:dm:<chat>#<ts>` 新话题 | 2/2/3/3 → 5/4/5/5 | `test_r41_r48_feishu_slash_commands_and_dm_new_topic` |
| R49 | 5 | 消除 `feishu.py` ↔ `feishu_live.py` 潜在循环依赖 | 抽取叶子模块 `feishu_text.py` 统一富文本与引用解码 | 3/3/3/3 → 4/4/4/4 | bits 依赖环检查通过 |
| R50 | 5 | 话题路由与命令全链路回归 | 打通命令、话题轮转、引用与群上下文门禁 | 3/3/3/3 → 5/5/5/5 | `./scripts/verify.sh` → 701 passed |
| R51 | 6 | 发飞书文档链接让 Bot 改，第一步还得先读目录 | `feishu_hydrate.py` 自动提取 `docx`/`wiki` token 并注入标题与 H2 大纲 | 3/2/3/4 → 5/5/4/5 | `test_r51_r52_r58_doc_link_prehydration_bounded_and_deduped` |
| R52 | 6 | 预注水把整篇长文塞进 prompt 拖慢首轮且破坏缓存 | 仅注入标题 + 前 12 个 H2 + 240 字摘要，5s 超时保护，只进 user prompt | 2/2/3/3 → 5/4/4/4 | `test_r51_r52_r58_doc_link_prehydration_bounded_and_deduped` |
| R53 | 6 | 文档评论 @Bot 只收到一句「这里改下」不知道改哪 | `hydrate_comment_anchor` 按引用句定位段落并切出前后 ±2 段 | 2/2/3/3 → 5/4/4/5 | `test_r53_comment_anchor_sliced_from_real_doc` |
| R54 | 6 | 评论区回复带着一堆 `**` 和 `[text](url)` 乱码 | `clean_comment_plain_text` 转换链接、加粗、代码标记为可读纯文本 | 3/3/3/2 → 4/4/4/5 | `test_r54_r56_r59_doc_edit_receipt_and_comment_delivery` |
| R55 | 6 | Wiki 未变更回执格式与已提交回执不一致 | 统一为 `📝 Wiki: repo:path · rev <sha> (unchanged)` | 3/3/3/3 → 4/4/4/4 | `test_r55_wiki_unchanged_receipt_uses_canonical_rev_format` |
| R56 | 6 | 改完飞书文档没有可追溯回执 | `feishu_doc` 回读校验通过后写入 `📄 Doc: <token> · ## <章节> 已回读校验` 回执 | 3/3/3/4 → 5/4/4/5 | `test_r54_r56_r59_doc_edit_receipt_and_comment_delivery` |
| R57 | 6 | Wiki 回执支持稳定正则定位以便撤回 | 固定 `· rev <sha>` 锚点位置，配合已有 `wiki revert` 工具 | 3/3/3/3 → 4/4/4/4 | `test_r55_wiki_unchanged_receipt_uses_canonical_rev_format` |
| R58 | 6 | 一条消息贴多个文档链接导致入站缓慢 | 按 token 去重并限制最多预注水 3 篇 | 2/2/3/3 → 5/4/4/4 | `test_r51_r52_r58_doc_link_prehydration_bounded_and_deduped` |
| R59 | 6 | 评论触发后私聊又收到一张重复卡片 | 验证 `FEISHU_COMMENT` 仅回评论区，不发 IM 卡片 | 3/3/3/3 → 5/4/4/5 | `test_r54_r56_r59_doc_edit_receipt_and_comment_delivery` |
| R60 | 6 | 文档与回执全链路回归 | 打通预注水、评论锚点、文档回执门禁 | 3/3/3/3 → 5/5/5/5 | `./scripts/verify.sh` → 705 passed |
| R61 | 7 | 手机飞书里宽 Markdown 表格挤成一团或显示竖线 | `feishu_markdown.py` 将 GFM 表格转为逐项键值列表 | 3/3/3/2 → 4/4/4/5 | `test_r61_r62_r63_r64_feishu_markdown_adapter_and_chunking` |
| R62 | 7 | 回复里的 `<br>`、`<details>` 原样显示成乱码 | 自动转换换行与折叠标题，剥离正文 HTML 标签（保留代码块内容） | 3/3/3/2 → 4/4/4/5 | `test_r61_r62_r63_r64_feishu_markdown_adapter_and_chunking` |
| R63 | 7 | 几十行代码块把聊天刷满一屏 | 超 15 行代码仅留前 8 行预览，完整代码收进「完整代码（N 行）」折叠面板 | 3/3/3/2 → 4/4/4/5 | `test_r61_r62_r63_r64_feishu_markdown_adapter_and_chunking` |
| R64 | 7 | 超长回复被飞书拒发或截断 | `chunk_feishu_text` 按段落/代码块边界分片并闭合围栏，标注 `(1/3)` | 2/3/3/3 → 5/4/4/4 | `test_r61_r62_r63_r64_feishu_markdown_adapter_and_chunking` |
| R65 | 7 | 文档承诺的耗时/缓存遥测页脚未落地 | `format_turn_telemetry` + `latest_turn_telemetry` 从 `TurnTrace` 生成 `🐾 …` 页脚 | 3/2/3/3 → 4/5/4/5 | `test_r65_r67_telemetry_footer_and_receipt_placement` |
| R66 | 7 | Web 端看不到本轮耗时与缓存情况 | `final` 事件携带 `telemetry`，`TurnView` 渲染 `.turn-telemetry` | 3/2/3/4 → 4/5/4/5 | `test_r66_web_turn_renders_telemetry_footer` |
| R67 | 7 | Wiki/Doc 回执混在正文里破坏一段式语气 | 回执移入卡片底部 `note` 与遥测同区展示，正文保持干净 | 3/3/3/3 → 4/4/4/5 | `test_r65_r67_telemetry_footer_and_receipt_placement` |
| R68 | 7 | 用户明确要表格/代码时被人设口诀压成一段 | `specialists/SYSTEM.md` 增加结构输出显式例外 | 3/3/3/3 → 4/4/4/5 | 全量门禁通过 |
| R69 | 7 | 卡片底部小字与按钮/正文层级区分 | 使用 CardKit 2.0 `note` 元素承载 footer，与正文/按钮分层 | 3/3/3/3 → 4/4/4/5 | `test_r65_r67_telemetry_footer_and_receipt_placement` |
| R70 | 7 | 排版与遥测全链路回归 | 打通 Markdown 适配、分片、遥测门禁 | 3/3/3/3 → 5/5/5/5 | `./scripts/verify.sh` → 708 passed |
| R71 | 8 | 生成的图表/报告只给本地路径，聊天里看不到 | `outbound.collect_outbound_files` 从 `ToolCallTrace.assets` 与本地 Markdown 链接收集产物 | 2/3/2/3 → 5/4/5/5 | `test_r71_r79_outbound_attachments_web_and_feishu` |
| R72 | 8 | Web 端收不到产出附件预览 | 落盘 `AttachmentStore` 并广播 `kind="attachment"`，`TurnView.attach` 直接渲染 | 2/3/2/3 → 5/4/5/5 | `test_r71_r79_outbound_attachments_web_and_feishu` |
| R73 | 8 | 飞书收不到生成的图片 | `LarkApiFeishuTransport.send_image` 上传 `image_key` 并回复原消息 | 2/3/2/3 → 5/4/5/5 | `test_r71_r79_outbound_attachments_web_and_feishu` |
| R74 | 8 | 飞书收不到生成的 PDF/CSV/ZIP 等文件 | `LarkApiFeishuTransport.send_file` 上传 `file_key` 并回复原消息 | 2/3/2/3 → 5/4/5/5 | `test_r71_r79_outbound_attachments_web_and_feishu` |
| R75 | 8 | 发完附件卡片上找不到索引 | 卡片底部 footer 记录 `📎 文件名` | 3/3/3/4 → 4/4/5/5 | `test_r71_r79_outbound_attachments_web_and_feishu` |
| R76 | 8 | Web 回复里的 `/Users/...` 链接点不开 | `rewrite_local_links` 改写为 `/api/attachments/<id>` | 3/3/2/3 → 5/4/5/5 | `test_r71_r79_outbound_attachments_web_and_feishu` |
| R77 | 8 | 防止模型误把允许目录外文件发到群里 | 严格校验 `is_relative_to(allowed_roots)`、扩展名白名单与 32MB 上限 | 2/3/3/3 → 5/4/4/4 | `test_r71_r79_outbound_attachments_web_and_feishu` |
| R78 | 8 | SVG 发飞书图片接口失败导致丢图 | SVG 按文件发送，Web 走下载链接 | 3/3/3/3 → 5/4/4/4 | `test_r78_svg_sent_as_file_not_broken_image` |
| R79 | 8 | 同一文件贴两次重复发送、子任务提前外发 | 按 resolved path 去重；仅外部交付（非 child/consult）发布附件 | 3/3/3/3 → 5/4/4/4 | `test_r71_r79_outbound_attachments_web_and_feishu` |
| R80 | 8 | 富媒体回传全链路回归 | 打通出站附件收集、上传、索引门禁 | 3/3/3/3 → 5/5/5/5 | `./scripts/verify.sh` → 710 passed |
| R81 | 9 | 失败卡片直接甩内部堆栈和英文报错 | `error_view.humanize_error` 按限流/超时/凭证/锁定/未知分类说人话 | 2/3/2/1 → 5/4/5/5 | `test_r81_r82_error_humanization_and_secret_redaction` |
| R82 | 9 | 报错信息可能把 API key / Bearer token 发到群里 | `redact_error_text` 统一脱敏密钥与凭证字段 | 2/3/3/3 → 5/4/4/5 | `test_r81_r82_error_humanization_and_secret_redaction` |
| R83 | 9 | 主动点停止却收到一张 `ERROR: Turn cancelled` | `CancelledError` / `TurnStatus.CANCELLED` 跳过失败通知，静默收尾 | 1/2/2/1 → 5/4/5/5 | `test_r83_r89_stop_is_not_error_and_failure_has_retry` |
| R84 | 9 | `resume_interrupted` 写好了却没有任何入口调用 | 新增 `ControlActionKind.RESUME` 与 `_control_resume` 接通 `resume_interrupted` | 1/2/1/3 → 5/4/5/5 | `test_r84_r86_interrupted_card_resume_button_and_control` |
| R85 | 9 | 中断卡片写着「一键续跑」却没有按钮 | `CardState.INTERRUPTED` 渲染「一键续跑」主按钮，`parse_lark_card_action` 支持 `resume` | 2/2/1/2 → 5/4/5/5 | `test_r84_r86_interrupted_card_resume_button_and_control` |
| R86 | 9 | Web 端失败后无法一键重试 | `TurnView.appendError` 在 `retryable` 时渲染「重试」按钮并接通 `onRetry` | 2/3/2/4 → 5/4/5/5 | 全量门禁通过 |
| R87 | 9 | Pocket 定时提醒发到飞书不知道是哪条待办 | `format_pocket_escalation` 加 `⏰ Pocket 通知 · todo <id>` 来源头，默认完成仍静默 | 3/3/3/3 → 5/4/4/5 | `test_r87_pocket_escalation_carries_source_header` |
| R88 | 9 | 中断恢复执行时卡片状态条无变化 | `StateSyncState.RESUMED` 广播并渲染「♻️ 已从中断处恢复执行」 | 3/2/3/3 → 5/5/4/4 | `test_r84_r86_interrupted_card_resume_button_and_control` |
| R89 | 9 | 任务失败后只能手动重发原话 | `CardState.ERROR` 渲染「重试」按钮，`_control_retry` 复用原 prompt/目标重跑 | 2/3/2/3 → 5/4/5/5 | `test_r83_r89_stop_is_not_error_and_failure_has_retry` |
| R90 | 9 | 错误、续跑、静默边界全链路回归 | 打通脱敏、取消静默、续跑、重试门禁 | 3/3/3/3 → 5/5/5/5 | `./scripts/verify.sh` → 714 passed |
| R91 | 10 | Web 附件过期 404 后旧附件卡死输入框，怎么发都失败 | `postMessage` 读取错误体，`attachment_not_found` 时清理过期 chip 并保留文字草稿 | 1/2/1/2 → 5/4/5/5 | `test_r91_web_expired_attachment_404_keeps_draft` |
| R92 | 10 | 移动端弱网 SSE 重连重复渲染错误/附件 | 基于持久化 `seq` 与 `TurnSteps` 幂等聚合，重放不重复追加按钮 | 3/3/3/3 → 5/4/4/4 | 全量 Web 流式与属性测试通过 |
| R93 | 10 | 新增审批摘要/附言/遥测在暗色主题下可读性 | 全部使用 `--bg` / `--fg` / `--muted` / `--line` 语义 token，暗色自动适配 | 3/3/3/3 → 4/4/4/5 | `test_web_ux_a11y.py` 对比度与排版检查通过 |
| R94 | 10 | Web 端进程重启后只有一行 `sys: interrupted` | `onStateSync(interrupted)` 渲染「一键续跑」按钮接通 `onResume` | 2/2/1/3 → 5/4/5/5 | `test_r94_web_interrupted_state_renders_resume_button` |
| R95 | 10 | 步骤过多或折叠代码过大导致卡片超飞书 30KB 拒发 | 步骤保留最近 40 行（单行 ≤200 字），单面板 ≤12000 字截断保护 | 2/3/3/3 → 5/4/4/4 | `test_r95_card_payload_size_guard` |
| R96 | 10 | 启动前无法一眼确认视觉模型与出站目录配置 | `nika check` 新增 `im_capabilities`（`vision_models` / `feishu_enabled` / `outbound_roots`） | 3/3/3/3 → 5/4/4/4 | 全量配置/运维测试通过 |
| R97 | 10 | 新增 IM 模块与术语未入领域词典 | `CONTEXT.md` 补充 `progress.py`、`feishu_markdown.py`、`feishu_hydrate.py`、`outbound.py`、`error_view.py` 等归属 | 3/3/3/3 → 4/4/4/5 | `CONTEXT.md` 同步完成 |
| R98 | 10 | README 未说明 IM 新交互能力 | `README.md` 补充表情回执、斜杠命令、实时步骤、拍板附言、产物回传、一键续跑 | 3/3/3/3 → 4/4/4/5 | `README.md` 同步完成 |
| R99 | 10 | 100 轮矩阵完整性契约锁定 | `test_r99_hundred_round_matrix_is_complete` 校验 R01–R100 齐全、评分与验证列完整 | 1/1/1/1 → 5/5/5/5 | `test_r99_hundred_round_matrix_is_complete` |
| R100 | 10 | 独立视角终审 Critical/Important 问题 | 修复视觉请求丢工具调用、`lark-cli` 真实 schema、Card 2.0 表单/字节上限、密钥脱敏等 4 Critical + 6 Important | 3/3/3/3 → 5/5/5/5 | `./scripts/verify.sh` → 727 passed，`VERIFY_ALL_GREEN` |

## 分轮详录

### 阶段 1：消息接住了吗 & 紧急控制不打架（R01–R10）
- 根因定位：`src/nika/feishu_live.py:384-412` 原先用单行 banner 覆盖整张卡片；`src/nika/feishu.py:763-766` 绕过 `apply_control` 直接停任务；`parse_lark_card_action` 把 `decision` 误塞进 `text`。
- 关键实现：新增 `CardSyncPort`（`note_for` / `record_view`）与 `with_sync_note`，让 `LiveStatusCardSession` 与 `FeishuStateSyncListener` 共享同一份卡片视图与状态条；`StateSyncState` 增加 `QUEUED`、`NOTICE`。
- 阶段门禁：`./scripts/verify.sh` → `685 passed in 42.91s`，`VERIFY_ALL_GREEN`。

### 阶段 2：长任务等待不焦虑（R11–R20）
- 根因定位：`src/nika/feishu.py` 只在 `step > 1` 更新进度且从不传 `steps`；`src/nika/events.py` 丢弃 `index` 与 `arguments_delta`；任何 patch 异常都永久置 `degraded=True`。
- 关键实现：新增 `src/nika/progress.py`（`StepTracker`、`summarize_tool_args`、`format_duration_ms`），消费 `PreviewEvent` 全生命周期与 `project_traces(load_surface(...))`，同源驱动飞书折叠面板与 Web `TurnSteps`。
- 阶段门禁：`./scripts/verify.sh` → `690 passed in 40.86s`，`VERIFY_ALL_GREEN`。

### 阶段 3：拍板看得清 & 多分身协作顺畅（R21–R30）
- 根因定位：审批卡片只展示模型文字；`_shared_card_bridge` 覆盖 `steps_provider` 导致父子分身步骤互相顶掉；拍板回调不支持附言。
- 关键实现：`ApprovalBrief` / `build_approval_brief` 兼容 nextloop 扁平 `call_id` codec 与原生 `pending_approval`；`CardStepsBoard` 统一承载多分身进度；飞书 `form` + Web `#decisionNote` 双端附言。
- 阶段门禁：`./scripts/verify.sh` → `694 passed in 40.97s`，`VERIFY_ALL_GREEN`。

### 阶段 4：发图、发文件、发语音真能看懂（R31–R40）
- 根因定位：`scheduler.py` 不读 `attachments`；`lark_cli_event` 硬编码 `message_type="text"`；`nextloop 1.1.0rc1` 的 `Message.content` 仅支持纯文本。
- 关键实现：`format_attachments_block` 下沉至 `attachments.py` 供飞书/Web 共用；`VisionModelProvider` 装饰每个 vision 后端（遵循 Spike E 边界设计，不改 `nextloop`）；补齐 `sticker`/`media`/`post`/`merge_forward`/无 ASR 语音处理。
- 阶段门禁：`./scripts/verify.sh` → `699 passed in 40.14s`，`VERIFY_ALL_GREEN`。

### 阶段 5：私聊开新题 & 群聊不串台（R41–R50）
- 根因定位：飞书仅支持精确匹配 `/stop`；DM 永远映射单一 `thread_key`；Webhook 把 `root_id` 当话题导致引用回复拆会话；`group_context` 与引用原文从未填充。
- 关键实现：`feishu_commands.py` + `resolve_dm_thread_key`（零迁移话题轮转）；`enrich_feishu_inbound_context`（引用锚点 + 转义群上下文）；`feishu_text.py` 叶子模块；`reply_to_message_id` 精准回复。
- 阶段门禁：`./scripts/verify.sh` → `701 passed in 39.55s`，`VERIFY_ALL_GREEN`。

### 阶段 6：飞书文档与 Wiki 回执闭环（R51–R60）
- 根因定位：入站不识别文档 token；评论事件仅在 payload 自带 `anchor_paragraphs` 时才有锚点；文档修改无统一回执。
- 关键实现：`feishu_hydrate.py`（有界预注水 + 评论锚点切片）；`feishu_doc` 复用 `runtime.record_wiki_receipt` 写入文档回执；`clean_comment_plain_text` 清理评论 Markdown。
- 阶段门禁：`./scripts/verify.sh` → `705 passed in 46.61s`，`VERIFY_ALL_GREEN`。

### 阶段 7：最终回复好读 & 遥测有数（R61–R70）
- 根因定位：原始 GFM/HTML/超长代码直接塞入飞书卡片；`TurnTrace`/`ModelUsage` 从未用于交付页脚；回执直接拼在正文尾部。
- 关键实现：`feishu_markdown.py`（表格/HTML/长代码折叠/安全分片）；`CardMeta.footer` 渲染为 CardKit `note`；`delivery.py` 抽取回执与 `latest_turn_telemetry` 进页脚，Web `TurnView` 同步渲染。
- 阶段门禁：`./scripts/verify.sh` → `708 passed in 40.59s`，`VERIFY_ALL_GREEN`。

### 阶段 8：生成的图和文件能直接发回聊天（R71–R80）
- 根因定位：`OutputEventKind` 定义了 `attachment` 但无生产者；`LarkApiFeishuTransport` 只有下载没有上传。
- 关键实现：`outbound.py` 有界产物发现与链接改写；`OutboundMediaTransport`（`send_image` / `send_file`）复用 `_send_lark_message` 回复原消息；`delivery.py` 在外部交付时统一发布附件并写卡片索引。
- 阶段门禁：`./scripts/verify.sh` → `710 passed in 42.64s`，`VERIFY_ALL_GREEN`。

### 阶段 9：出错、重启、定时任务不添乱（R81–R90）
- 根因定位：`notify_failure` 原样发送 `ERROR: {exc}`，连用户主动取消也报错；`resume_interrupted` 无调用方；Pocket 升级通知无来源说明。
- 关键实现：`error_view.py`（分类人话化 + 密钥脱敏）；取消路径静默收尾；`RESUME`/`RETRY` 控制指令与飞书/Web 按钮；`format_pocket_escalation` 来源头。
- 阶段门禁：`./scripts/verify.sh` → `714 passed in 41.44s`，`VERIFY_ALL_GREEN`。

### 阶段 10：双端细节收口 & 100 轮矩阵固化（R91–R100）
- 收口修复：Web 过期附件 404 自动清理 chip 并保留草稿；Web 中断状态渲染「一键续跑」；`nika check` 增加 `im_capabilities`；卡片 UTF-8 字节护栏；`CONTEXT.md` / `README.md` 同步；`test_r99_hundred_round_matrix_is_complete` 锁定 100 轮矩阵。
- 独立终审（fresh-context 审查）与修复：
  - **Critical**：`VisionModelProvider` 改为复用 `nextloop` 原生序列化保留 `tools` / `tool_calls` / `tool_call_id` 与 `finish_reason`；`lark_cli_event` 对齐真实 `lark-cli event schema`（`reply_to`、预渲染文本、`get_message_raw` 补拉媒体 key、`form_value` 附言）；Card 2.0 表单按钮唯一 `name`、`markdown notation` 灰字页脚、UTF-8 字节预算与 `230025`/`19036` 永久错误码；全格式密钥脱敏与 `logger.exception`。
  - **Important**：状态同步保留 `steps`/`footer`/`panels`、新卡清旧横幅、终态拒绝迟到 running patch；审批按 `thread_key` 加锁串行化且重复点击必有 `NOTICE`；Webhook 入站接通多模态与预注水；Web 工具完成态（✓/✗ + 耗时）真实推送；`queued` 不再回显附件路径、SSE 重放续跑按钮去重。
- 最终门禁：`./scripts/verify.sh` → `727 passed in 47.10s`，`VERIFY_ALL_GREEN`。


---

## 线上实测复盘与二次加固（Post-100 实战修补）

R01–R100 完成后，在真实日常多分身协作、长上下文 Code Review、进程滚动重启等场景中继续暴露出一批跨端状态与配置问题。以下为脱敏后的复盘记录（仅描述通用场景与技术契约）：

| 编号 | 真实场景暴露的问题 | 根因定位 | 修复契约 | 验证 |
| --- | --- | --- | --- | --- |
| P01 | 无法按需切模型，长审查任务跑到一半被截断 | 缺少双端 `/model` 入口；5 个分身的 `pack.toml` 写死 `max_steps = 20~28` | 飞书 `/model` 与 Web 模型面板支持切换/新增/设默认；移除全部 `max_steps` 配置，调度器统一强制 `max_steps=None` | `test_builtin_packs_have_no_max_steps_and_default_970k_context` |
| P02 | 长对话稍长就报 `Compaction returned an empty or non-shrinking summary`，整轮打挂 | `pack.toml` 硬编码 `context_window = 128000`，远小于实际模型窗口，过早触发压缩 | `ModelEntry` / `CatalogEntry` 新增 `context_window`（默认 `970000`，Web 可改并落盘），调度器按当前模型透传至 `LoopConfig.context_window` | `test_model_context_window_roundtrip_and_loop_config_passthrough` |
| P03 | 模型配置弹窗拉取网关列表后，下拉框跑到屏幕左下角，且列表无法直接选用 | 原生 `<datalist>` 弹层脱离模态框定位上下文 | 改为锚定在输入框正下方的可搜索下拉 + 常驻网关模型列表（一键「＋ 添加」填入表单） | `tests/test_web_ui_modules.py` 模型设置交互测试 |
| P04 | 同一会话里切到 `eval`，`main` 的问答被改标或消失；切到没用过的分身时所有人的消息全混在一起 | ① `_emit_state_sync(SWITCHED)` 把当前活跃任务的 `task_id`/`session_id` 与目标分身名拼在同一事件；② 前端按 `session_id === activeSessionId` 过滤，空 `session_id` 视为全可见；③ `TurnView.setSpecialist` 无法改回 `main` | ① `SWITCHED` 改为纯线程级事件（不携带 `task_id`/`session_id`）；② `FeedView` 按 `specialist` 严格隔离回合与系统提示；③ 修复 `setSpecialist` 对称更新 | `test_feed_isolates_turns_by_focused_agent_without_session_id`、`test_state_sync_switch_does_not_relabel_existing_turn`、`test_control_switch_state_sync_does_not_bind_foreign_task` |
| P05 | 正在看某个分身时，后台派单结束把焦点强行拽回 `main`；底部选 `auto` 后输入框与顶部页签不一致 | `AgentBar` 无条件响应 `dispatch` / `dispatch_done` 的 `switched`；`switchAgent('')` 被空值跳过 | `AgentBar` 仅在用户主动切换（`source === 'web'`）时移动焦点；后台事件只更新页签状态；`auto` 归一为 `main` | `test_agent_bar_ignores_background_dispatch_focus_steal` |
| P06 | 隔几分钟不看，侧栏历史会话全部“消失”，飞书私聊也被迫另起新话题 | `DreamingEngine.run_once` 消化完空闲会话后执行 `archive=th.archived_at is None`，把所有未归档会话自动折叠 | Dreaming 仅写 `dreamed_at` 标记记忆已蒸馏，**绝不自动归档**；归档仅由用户显式操作、`/new` 或一次性通知产生 | `test_dreaming_digests_memory_without_archiving_idle_threads` |
| P07 | 误归档后无法在 Web 恢复；直接打开根域名总是进空的 `web:default`，以为历史丢了 | 缺少 `unarchive` 控制动作与入口；`threadFromHash()` 空 hash 固定回退 `DEFAULT_THREAD` | 新增 `ControlActionKind.UNARCHIVE` 与顶栏「归档 / 取消归档」切换；本地持久化 `lastThread`，无 hash 时自动回到上次会话 | `test_unarchive_control_restores_thread_to_default_list`、`test_archived_thread_shows_unarchive_button_and_posts_unarchive`、`test_root_url_restores_last_opened_thread_instead_of_default` |
| P08 | 无桌面 Keychain 的常驻容器环境无法读取飞书凭证；桌面侧栏快捷指令与空态卡片重复 | 凭证加载仅认 `~/.lark-cli/config.json`；侧栏快捷指令挤压会话列表 | 支持 `NIKA_FEISHU_APP_ID` / `NIKA_FEISHU_APP_SECRET` / `NIKA_FEISHU_OWNER_OPEN_ID` 环境变量直读；移除桌面侧栏冗余快捷指令区，底部「快捷指令」直达命令面板；新增飞书 IM 连接自检面板 | `tests/test_im_ux_spec.py` 凭证与 IM 设置测试、`test_web_ui_shell_has_module_entry_landmarks_and_themes` |
| P09 | IM 上已看到 `main` 调了分身，但 Web 分身页签里只有一个步骤框：没有任务提问，盲审结束后也没有回复正文、一直显示 running | ① 实时 SSE 缺少任务创建事件，只有刷新 `/history` 才渲染派单目标；② `CONSULT` 任务被 `/history` 排除且 `_deliver_output` 提前 return，从不广播结论事件 | 新增 `task_started` 事件（入站/派单/盲审创建即广播截断预览，前端按 `你`/`派单`/`盲审` 渲染提问气泡并幂等去重）；`CONSULT` 完成时广播 `agent_report`（不外发 IM）；`/history` 纳入 `CONSULT` 及 `kind` 字段与有界问题预览 | `test_consult_and_ingress_emit_live_prompt_and_report_events`、`test_dispatch_emits_task_started_with_goal`、`test_feed_live_task_started_renders_prompt_and_origin_badge` |
| P10 | 侧栏会话标题过长撑出横向滚动条，引用消息标题只显示 `[Quoted Message]`，且无法直接给会话命名或让 Bot 按名字找回 | ① `.thread-list` Grid 未设 `minmax(0, 1fr)` 且自动标题截断在 80 字；② 自定义标题仅存浏览器 `localStorage`，未落库绑定会话 ID | 标题统一截断 ≤20 字（含 `…`），自动跳过 `[Quoted Message]` 占位行，CSS `minmax(0, 1fr)` + `min-width: 0` 消除横向溢出；`threads.custom_title`（schema v6）持久化绑定会话，支持 Web 双击/✎ 内联改名、飞书 `/rename`、`session_ctl` 按名 `find`/`inspect`/`rename` | `test_thread_custom_title_persists_and_auto_title_truncates_to_20`、`test_session_ctl_find_inspect_and_rename_by_title`、`test_feishu_rename_slash_command`、`test_http_put_thread_title_and_list_returns_custom_title`、`test_sidebar_truncates_titles_to_20_chars_and_renames_inline`、`test_thread_list_css_prevents_horizontal_overflow` |

| P11 | 长会话（数万条流式事件、30MB+ JSON）打开卡顿十几秒；单回合数千步回放阻塞主线程；重复打开无缓存协商 | ① `/history` 全量返回所有流式分片与中间工具态；② `TurnSteps.record` 每条事件全量重扫并重写 DOM；③ `session_ctl(recent)` 顺序加载所有会话；④ 静态资源每次重复 gzip 且 ES Module 串行加载 | `history_view.py` 无损压实（合并 `text_delta`、每步仅留最新工具快照、跳过冗余 `task_started`、保留线程级 `switched` 契约）+ 最近 40 回合窗口与「加载更早」分页 + 终态任务 LRU 缓存 + `ETag` 304；`TurnSteps` 回放零 DOM、折叠零行节点、展开单次批量 HTML、展开态 O(1) 增量更新；静态 gzip 内存缓存（修复重复 `Content-Length`）+ `modulepreload`；`recent` 按 `list_threads` 有界查询；镜像构建预编译 `compileall` | 真实 82,993 事件会话：33.80MB → 0.32MB（105×），事件数 82,993 → 511（162×）；单回合 3,000 步前端回放 2,327ms → 24ms（96.5×），DOM 写入 15,002 → 3；`test_history_perf.py`、`test_web_perf.py`、全量回放与压实窗口最终 HTML 等价性测试 |

| P12 | 长工具链任务流式输出糊成上万字一整段文字墙；缺少按「我的输入」快速定位回合的索引；大屏/4K 下工作台写死 1440px 两侧留白，手机顶栏溢出 | ① `TurnView.ingestDelta` 忽略 `text_delta.step`，跨步文本无分隔拼接，且 `marked` `breaks: false` 吞单换行；② `.workbench` 写死 `max-width: 1440px`、`--measure: 760px`；③ 手机 `.m-page` 离屏变换导致 `scrollIntoView` 横向偏移 | 按 `step` 自动插入段落分隔（实时与 `history_view` 压实对齐）；开启 `breaks: true`；≥1500 字或 ≥16 块长回复自动渐变折叠为「展开全文」（纯 CSS 类切换、不重建 DOM）；内联 `code` 降噪；新增 `prompt_nav.js` 右侧「我的输入」索引（按分身过滤、点击平滑定位并暂停底部吸附、滚动高亮、`Alt+↑/↓` 跳转，宽屏常驻、中小屏/手机浮层）；1680/2200/3000px 宽屏等比适配 + 手机顶栏弹性收缩与 `overflow: clip` | `tests/test_web_readability.py`、1280/1920/3840/393px 四视口真实浏览器走查 |

- 本轮全量门禁：`ruff` / `mypy --strict` / `pytest`（871 passed）/ `check_hygiene.py` 全绿，改动文件 bits 零违规。
