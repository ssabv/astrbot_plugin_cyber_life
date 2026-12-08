# writerfix 补丁说明

改动文件：`core/writer.py`、`core/manual_actions.py`、`core/tieba_actions.py`、
`core/settings.py`、`_conf_schema.json`
新增测试：`tests/test_writer_material.py`、`tests/test_tieba_read.py`
基线版本：`1.3.1-gemini.76`（metadata.yaml 版本号**故意没动**，见文末）

两部分改动：**① 写稿（材料 + 输出格式）**、**② 读帖（挑帖 → 整页读楼 → 读完判断）**。

## 为什么改

`core/writer.py` 原来把材料 `json.dumps` 整块塞进 prompt，并要求模型回
`{"body":"..."}`，解析不到就抛 `invalid_writer_json`、本次不发送。

对回复器类小模型（如 `mai_replier` / 麦麦特调回复）实测：它在「写评论」语境下
**只会输出一句人话，无论材料是 JSON 还是纯文本、无论温度 0.7 还是 0.0、
无论 JSON 要求放在 system 还是 user 末尾，一次都不吐 JSON**。所以原来的写法
必然失败。

## 改了什么

### 1. 材料渲染：JSON 转储 → 分节中文文本

新增 `render_material()`，按字段输出：

```
平台：贴吧
标题：手机拍月亮教程：三分钟学会
帖子正文：今天教大家用手机拍出清晰的月亮…
已有评论：
  1. 吧友A：学到了
  2. 吧友B：求链接
```

- 空字段（如没有图片时的 `image_summary`）不再输出；
- 英文键名换成中文标签；
- 未知字段收在「其他资料」里，不丢信息。

### 2. 往轮对话标清说话人（修「重复回上一轮」）

原来 `previous_exchanges` 是 `[{"incoming":…,"body":…}]`，没有说话人，
模型分不清哪句是自己说的，容易把上轮自己的话当成别人的再回应一遍。现在：

```
你和对方的往轮对话（“你”是你自己说的，“对方”是别人说的）：
  1. 对方：求推荐拍月亮的手机
       你：小米13够用了喵
  2. 对方：那续航怎么样
       你：我一天两充喵
```

`floor_context` 同样标注（`3 楼 楼主（对方）：…` / `4 楼 喵喵（你）：…`）。

### 3. 输出解析：容忍纯文本，仍然拒绝不该发的

新增 `draft_body()`：

| 模型输出 | 结果 |
|---|---|
| `想学拍月亮喵` | 采用 |
| `{"body":"还没忙完啊。"}` | 采用（取 body） |
| ` ```json {"body":"好嘞"} ``` ` | 采用 |
| `<think>…</think>\n正文` | 剥掉思考段后采用 |
| `回复："这样啊"` | 剥掉前缀和引号 |
| `I cannot help with that.` / `抱歉，我无法…` / `作为一个AI…` | 拒绝 |
| `{"name":"click","arguments":{}}` / `{"body":123}` | 拒绝 |
| 空输出 | 拒绝（`empty_writer_body`） |

长度校验保持原样：超过 `max_chars` 仍然报 `invalid_writer_length`、不截断、不发送。

system prompt 里「只输出JSON对象：{"body":"正文"}」改成
「只输出要发出去的那一句正文：不要JSON、不要引号、不要前缀、不要解释」。
如果以后换成强模型（DeepSeek 等），它仍然输出 JSON 也能被接受，不用再改。

## 验证

- 原有 18 个 writer 用例全部通过；新增 19 个用例；全量 `239 tests OK`。
- 真实接口端到端（`openzako.ai` + `mai_replier_today`）：
  贴吧评论 2/2、贴吧跟进回复 2/2 都拿到了可用正文，
  同样请求在补丁前 4/4 都是 `invalid_writer_json`。

## 已知限制

- 不改变「模型端零记忆」这件事：每次写稿仍是独立的单轮请求，只能看到材料里给的内容。
  贴吧评论路径本来就没有历史；回复路径给最近 5 轮（`records[-5:]`）。
- 语气仍然偏短、偏接梗，这是这个 9B 模型本身的取向，补丁只保证格式不再挡路。
- `metadata.yaml` 版本号没改，AstrBot 的插件更新检查可能仍提示有新版，
  **别直接点更新**，会把补丁覆盖掉。

---

# 第二部分：读帖改成 dsh-tieba-dive 的流程

改动：`core/manual_actions.py`、`core/tieba_actions.py`

## 原来怎么读

```
最新帖子列表 → 取第一个没评论过的 → 读一页 30 楼 → 只取前 5 楼当材料 → 写稿
```

问题：只给前 5 楼，模型看不到「有没有人已经答过」；也不判断这帖值不值得回。

## 现在怎么读（照 duty.md 的第 2、3 步）

```
最新帖子列表
  ├─ 剔除水帖（标题只有 顶/cy/插眼/哈/签到 这类）
  ├─ 排序：回复数落在「优先区间」的排前面，其次按发帖时间
  ├─ 逐个读楼，每轮最多读 N 个（默认 5）
  ├─ 整页楼层全给材料（除 1 楼，最多 20 条 / 2000 字预算，带楼层号）
  └─ 读完让分析模型判断值不值得回 → 不值得就换下一个，值得才写稿
```

## 新增配置

| 配置 | 默认 | 作用 |
|---|---|---|
| `tieba_read_per_round` | 5 | 每轮最多读几个楼 |
| `tieba_reply_range` | `5-200` | 优先读回复数在这个区间的帖子 |
| `tieba_judge_first` | true | 读完再判断；关掉则直接按顺序写，不额外调分析模型 |

分析模型用的是「内容分析模型」（`analysis_provider_id`）。没配、调用失败、返回空
——都按「值得回」处理，不会因为判断这一步把帖子全跳过。

## 顺带的改动

- `latest_threads` 现在保留 `title` 和 `reply_num`（原来只有 tid/时间/吧名），
  挑帖规则才能用上；`is_top` / `is_membertop` / `is_tiebaplus_ad` 原来就会跳过。
- `selection_order` 从 `created_at_desc` 变成 `reply_range_then_created_desc`。
  这是行为变更，对应改了两个原有测试的断言。

## 验证

- 全量 `250 tests OK`（原 239 + 新增 11 个读帖用例）
- 新增用例覆盖：水帖不读、回复数区间优先、读帖上限、判断否掉换下一个、
  判断关闭不多调模型、整页楼层进材料、分析模型不可用仍写稿

## 没做的

- 没有改成「模型自己调工具读帖」（tieba-dive 是 agent 式按需读）。这里的读帖仍是
  代码驱动，只是流程和上限照它来。要真做成工具化，得重写 prepare 和 writer 的调用方式。
- 没有搬它的「按吧风格库」和「日记」。

---

# 第三部分：工具化读帖（模型自己调工具）

新增文件：`core/tieba_tools.py`、`core/tieba_read.py`
改动：`core/manual_actions.py`、`core/settings.py`、`_conf_schema.json`

## 做了什么

把贴吧读取包成 AstrBot 的 function calling 工具，交给模型自己决定读什么：

| 工具 | 作用 |
|---|---|
| `tieba_list` | 列出最新帖子（已剔除置顶/广告/水帖，回复数落在区间的排前面） |
| `tieba_thread(tid)` | 读该帖整页楼层（≤20 条 / 2000 字，带楼层号） |
| `tieba_floor(tid, pid)` | 读某层的楼中楼（≤8 条） |
| `tieba_pick(tid, reason, focus)` | 选定要回的帖子，**必须读过楼才能选** |

流程：`prepare()` 先走工具化读帖 → 模型读够了自己 `tieba_pick` → 插件核对
（吧是否允许、是不是自己的帖、水帖、已评论过、敏感词）→ 组装 material → 交给 writer 写。

## 新增配置

| 配置 | 默认 | 作用 |
|---|---|---|
| `tieba_tool_read` | true | 工具化读帖总开关 |
| `tieba_tool_steps` | 6 | 最多几轮工具调用 |

## 回落策略（重要）

工具化读帖是**可选增强**，任何一步不成立都自动回落到第二部分的代码读帖，不会让写稿失败：

- AstrBot 版本没有工具接口（`astrbot.core.agent.tool` 导入失败）
- 读帖模型不支持工具调用（返回里没有 `tools_call_name`）
- 模型没调 `tieba_pick`、或选了个没读过的帖、或选的帖不合法
- 工具循环抛异常 / 超时（用 `writer_timeout` 当上限）

回落时会写一条日志：`工具化读帖没选出帖子，回落代码读帖`。

## 接口核对

按 AstrBot **4.30.3** 的源码核对过（用户跑的是 4.30.2）：

- `provider.text_chat(prompt=..., system_prompt=..., func_tool=ToolSet)` ✅
- 回填工具结果用 `tool_calls_result=ToolCallsResult(tool_calls_info=AssistantMessageSegment(...), tool_calls_result=[ToolCallMessageSegment(...)])` ✅
- 已用真实的 `FunctionTool` / `ToolSet` / `AssistantMessageSegment` / `ToolCallMessageSegment`
  构造验证过参数与序列化格式（`{'role':'assistant','content':None,'tool_calls':[...]}`、
  `{'role':'tool','content':...,'tool_call_id':...}`）✅

`ToolCallsResult` 的字段是从源码确认的（`astrbot/core/provider/entities.py:172`），
没有实跑（它依赖整个 AstrBot 运行时）。

## 验证

- 全量 `262 tests OK`（原 250 + 新增 12 个工具化读帖用例）
- 覆盖：四个工具、水帖剔除、整页楼层、`tieba_pick` 必须先读楼、读帖上限、
  工具结果回填、模型不支持工具时返回 None、集成走工具路径、已评论帖回落、关掉开关不调模型

---

# 第四部分：修正 + 完整输入输出日志

## 先认错

第一版里「先读后写」和「语气闸门」只写了函数，**没有接进 `draft()`**，
`analyze_prompt` / `tone_hits` / `outbound_hits` 全是死代码。这一版真正接上了。

## 现在写稿的完整链路

```
1. 先读后写（writer_analyze_first）
   分析模型读材料 → 产出「当前话题 / 该接的那句 / 可用事实 / 别人说过的」
   → 作为「要点」放进写稿 prompt
   条件：必须显式配置「内容分析模型」，且不能和写稿模型是同一个

2. 写稿（写稿模型）
   prompt = 任务要求 + 要点（可选） + 实际内容（分节文本） + 记忆（可选）

3. 语气闸门（writer_tone_gate）
   命中「首先/其次/综上/希望对你有帮助/建议您/总的来说…」→ 带着命中词反馈重写一次
   第二次仍命中 → 报 tone_gate，不发送

4. 出站过滤
   正文含链接、本机路径、BDUSS/token/password 字样 → 报 outbound_blocked，不发送

5. 长度
   超过 max_chars → 反馈「压到 N 字以内」重写一次；仍超 → invalid_writer_length
```

## 日志

`writer_log_io` 默认关；开启后，写稿模型每次调用的**完整输入和输出**都打在 INFO 级：

```
[cyber-life] writer 第1/2次输入
--- system ---
<人设 + 写稿规则全文>
--- prompt ---
<任务 + 要点 + 实际内容 + 记忆全文>

[cyber-life] writer 第1/2次输出 raw='<模型原始输出，含 think 段>'
```

另外：
- `[cyber-life] 要点模型输入 / 要点模型输出=` — 先读后写那一步的完整输入输出
- `[cyber-life] writer 语气闸门命中=[...] body='...'`
- `[cyber-life] writer 出站内容被拦 hits=[...] body='...'`
- `[cyber-life] 读帖工具调用 name=... args=...`
- `[cyber-life] 工具化读帖使用模型 provider=... 支持工具=是/否`
- `[cyber-life] 读帖模型没有调用工具，首轮回复='...'`

## 验证

全量 `272 tests OK`（新增 10 个：闸门重写一次/放弃、关闸门不重试、链接与路径拦截、
要点注入与跳过、要点失败不影响写稿、日志含完整 prompt 与原始输出）

---

# 第五部分：发送确认、每楼次数上限、@我的回复

## 1. 发送确认改成接口优先

- `browser._tieba_post_ack`：响应里带 `pid` 且没有错误码时算成功（贴吧 `add_pc` 的成功形状就是这样，原来被当成 unknown）
- 页面没找到回复时，用「与本次请求匹配」的提交响应编号兜底，并排除发送前就存在的旧编号
- `manual_actions.run()`：页面确认失败后**先用接口回查**（`TiebaSession.verify_reply`），读到就判成功，消息标「（接口回查确认）」
- `recheck`：先接口回查，读不到再回退浏览器确认
- 新增 `TiebaSession.verify_reply`：楼中楼读 `floor_comments`，普通回复读楼层，按 pid 或「自己 uid + 正文」匹配

## 2. 每楼同一个人最多回两次

- `reply_per_floor_limit`（默认 2），不同楼、不同人分开计数
- 只统计**成功**的回复（`jobs` 里 `ok=True` 且 tid/parent_pid/author_id 都对得上）
- 挑目标时跳过（`skipped_reasons` 会写原因），提交前再兜底检查一次

## 3. @我的回复

原来只读「回复我的」（`replyme`），别人在帖子里 @ 你读不到。现在：

- 新增 `TiebaSession.mentions()`：读 `mentionme?cmd=303008`，解析复用 `parse_inbox`，第一个路径失败会试备用路径
- `prepare(reply)` 把「@我的」和「回复我的」合并按时间排
- @我的条目跳过「无法核对是否回复本账号」这道检查（接口已经确认是给你的）
- 开关 `reply_mentions`（默认开）；接口读不到只写日志，不影响原有回复

## 4. 顺带

- 上一版加的「楼中楼正文前加 @对方」默认改成**关**（`reply_mention`）——你指的是别人 @ 你，不是自己加 @

## 验证

全量 `294 tests OK`（新增 16 个：接口回查的三种匹配、每楼计数与上限、挑目标跳过、
@我的解析与两条备用路径、@我的排队与开关、读取失败不影响回复、@ 前缀默认关）
