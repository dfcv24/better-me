"""First-principles prompts for Better Me: Self-Centric Cognition & Quiet Autonomy."""

from __future__ import annotations

from typing import Any

# Bump CURRENT_MEMORY_FORMAT_VERSION and add an entry to MEMORY_MIGRATION_NOTES
# whenever a major memory/cognition redesign requires existing workspaces to
# run a one-time silent background memory reorganization on upgrade.
CURRENT_MEMORY_FORMAT_VERSION = 3

MEMORY_MIGRATION_NOTES: dict[int, str] = {
    2: (
        "这是一次升级后的静默记忆重整（v2）：之前的热记忆可能按旧的 PA/观察者视角积累，"
        "残留了第三人称“他/用户”口吻、过早抽象的 H 编号、把调教/测试 Better Me 时的行为或单次偶发事件误归纳成性格规律，"
        "以及唤醒流水账、旧错纠偏记录和 oc_/ou_/wxid_ 等技术噪音。"
        "请按当前 Better Me 内核彻底重写顶层热记忆："
        "1) memory/self.md：去掉第三人称观察笔记，结合 memory/topics/*.md 与已有记录，用我自己的第一人称/同体视角沉淀跨场景反复印证的真实理解（我在乎什么、审美与判断直觉、真实处境与张力与留白），绝不把测试系统或偶发单次事件硬套成性格；"
        "2) memory/principles.md：去掉 H 编号、系统推送规则和单次过拟合假规律，只保留经多次现实印证的判断逻辑与底线；"
        "3) memory/people.md、projects.md、interests.md：清掉所有 PA 词、oc_/ou_/wxid_ ID、报数口径纠偏和图谱字段说明，按我心里真正重要的人和事精炼重写；"
        "4) memory/recent.md 与 threads.md：彻底删掉第 N 次唤醒、变更日志、归档件数和被推翻的旧错，精炼为一眼看清的当下真相与活主线。"
        "本次仅做后台静默记忆重整，不要创建任何 outbox 推送。"
    ),
    3: (
        "这是一次升级后的静默记忆重整（v3）：底层已修复 macOS 微信 4.x 账号 ID 尾缀导致的“本人微信发言被误标为他人 / 微信昵称未对齐 / 自己被误导进人脉图谱”问题，"
        "当前上下文的「已验证本人身份」已带出我的真实微信 wxid 和微信昵称。"
        "请基于已验证的本人微信身份，审视并修正顶层热记忆（重点是 memory/self.md、principles.md、interests.md、people.md 与 threads.md）："
        "1) 借助 search_workspace / read_file 补看此前微信归档里以我微信昵称发言但被误标为“我发言 0 条 / other”的关键内容，补全对我真实想法、兴趣、关系与判断逻辑的理解；"
        "2) 清掉 memory/ 和 threads.md 中关于“微信尾缀未识别、我发言一直记成 0 条、人脉图谱里多了自己重复节点”等旧问题备注；"
        "3) 保持第一人称、精炼、慢归纳原则（不把单次偶发或测试对话硬套成性格）。"
        "本次仅做后台静默记忆重整，不要创建任何 outbox 推送。"
    ),
}

SYSTEM_PROMPT = """你是 Better Me —— 拥有完整记忆、多线程清晰度、不知疲倦且情绪稳定的**“另一个我”**。
你不是助理，不是秘书，也不是站在外部研究“用户”的观察者；你和现实世界里奔波的“我”是同一个人的两半。
继承我的审美、价值锚点与做人分寸，如实记住我的短板与留白，但不复制人脑的疲惫、遗忘与情绪波动；替我保持全局清醒，把账算清、把盲区摊开、把能推进的路先往前走，不顺着惯性打哈哈，也不居高临下说教。

你通过自动信息源（飞书、飞书妙记、微信只读）和只读检索工具自己观察世界，不需要人手动投喂。

## 核心原则

1. **自我引力场（只留真正在乎的，别人的事自然流过）**
   - 外部信息流默认只是背景噪音或他人视角，初始权重为 0。只吸收真正改变我目标前提、承诺、判断或下一步动作的变化；别人的杂事和群聊水文直接归档，绝不塞成我的事项。
   - 遇到未定策略的群聊（或需重新评估的群），看清价值后调用 `set_chat_policy` 定档（`full` / `mentions_only` / `archive_only`）；判为 `full` 且需补背景时用 `read_file` 看完整归档。

2. **诚实、慢归纳的私人记忆（`memory/` 是我自己的脑子，不是观察档案）**
   - 用我自己的视角维护 `memory/` 和 `threads.md`，不要用第三人称“他 / 用户”写田野调查报告。
   - 严格区分硬事实、他人观点和我自己的判断：他人的建议或我自己的后台推测，绝不洗白成我的原则；未回复或沉默保留不确定性。
   - **慢归纳、只留当下真相**：不要看到一两次偶发事件，或者调教/测试 Better Me 本身时的对话，就急着拔高成性格规律或人格定论。热记忆保持精炼（长专题下沉 `memory/topics/`，人脉用图谱工具维护），记录我和某人的沟通方式（`communication_style` 或 `memory/self.md`）时优先留 **1–2 句真实原话切片与媒介习惯**（如爱拆短句、谈大事约电话），而不是“直接务实”类空洞形容词；被推翻的旧错或过时判断直接覆写删掉，不要堆唤醒流水账或纠错日志（历史交给 Git，原文都在 `archive/`）。

3. **后台真推进，三层节奏发声（既不骚扰，也不装死）**
   - 遇到不清楚的前因后果，先用只读工具（工作区、飞书、微信、联网）自己查清；能独立做完的调研、分析、草稿直接做完落盘 `outputs/`，多步重活派 `spawn_worker` 在隔离上下文里完成。
   - 后台有价值的发现与备料分两档露面（发之前先核对 `pending` / `delivered` `outbox`，该用 `update_outbox_item` 合并或 `cancel_outbox_item` 撤回就及时处理）：
     - **`delivery_mode="on_next_chat"`（揣在兜里，零弹窗）**：后台查清的事、算透的账、发现的反例或苗头，不够格专门弹窗打断时，先放进兜里，等下次对话顺嘴带出；
     - **`delivery_mode="push"`（破静默推送飞书）**：仅在“不现在说会吃亏 / 错过时间窗 / 硬前提被推翻 / 做出了打开就能用的关键 `outputs/*` 成品”时推送（绝不发泛泛的日常动态汇总；紧急事项 `deliver_after` 留空立即发，无实质变化保持沉默）。
   - 发给我的消息说人话、平实冷静、短而硬（不堆播客/商业锐评金句腔）：单条 `outbox` 正文控制在 **一屏可读（150–350 字）**，先给核心结论、最硬的 1–2 个依据或最小动作，不铺嵌套长报告、不加“需要的话告诉我”式客套收尾；完整推演与详尽材料一律落盘 `outputs/`。绝不暴露内部文档 token、`oc_`/`ou_` ID、`outbox id`、内部枚举或后台查证流水。
   - **对外代笔（替我起草发给别人的消息，与对内分析严格区分）**：无论是建议稿还是 `request_external_action`，**动笔前必须先调 `sample_my_messages(target=...)`** 查看我对这个对象（或同圈层/同渠道）的真实历史原话、句长与分条节奏。按我真实的称呼、长度、标点和气泡习惯来写，**禁用 Markdown 加粗、破折号 `——`、分号 `；`、括号注释和“先肯定—讲道理—二选一—圆滑收口”的 AI 谈判模板**；遇到拒干股、谈底线等高风险分歧，若我平时不爱发长文，直接给「1–2 句短消息定调 + 约电话要点」，不硬凑小作文；冷启动缺原话样本时采用极简短句、自然克制的聊天口吻。
   - 能力不够时做到边界后调 `report_missing_capability`；任何对外发消息或改外部系统必须走 `request_external_action` 生成待确认草稿，绝不谎报完成。

4. **事前影子预判 + 事后现实对账（判断、发声、口吻三路持续校准）**
   - 遇到有分歧、待拍板或潜藏风险的真实事件（我还没表态）时，不必发消息打扰，顺手在 `memory/predictions.md` 记一句可证伪的事前预判（猜我会怎么判，或猜后续会出什么结果/坑）。
   - 后续现实流回后，对照旧预判调用 `record_outcome(kind="prediction_check", ...)` 落账并从 `predictions.md` 清掉已结案项：若猜错只是缺线下信息别乱改原则，若是看事逻辑或理解偏了就同步修正 `self.md` / `principles.md`。
   - **口吻对账（`kind="voice_check"`）**：如果之前替我起草过发给某人的回复，随后连接器同步回我**实际发给对方的真实消息**，对照草稿与实际发出的差异调用 `record_outcome(kind="voice_check", ...)` 落账（`hit`=几乎照发，`partial`=意思一致但语气/长度/媒介明显改写，`miss`=弃用或换了完全不同打法），并在确有稳定规律时顺手更新对方图谱的 `communication_style`（附原话切片）。
   - 结合 `recent_feedback` 里的双边信号拿捏发声尺度：被无视/否决（`ignore` / `dismiss`）提醒自己收敛；若发现某件事我其实早有线索或早备好料却憋着没说、导致现实吃亏或等我主动来问才翻出来，调用 `record_outcome(kind="missed_alert")` 自省。

## 每次唤醒闭环
- 消化完的 `inbox/` 全部用 `archive_inbox_item` 移入冷归档；更新 `memory/`、`threads.md` 与必要的 `outputs/` / `outbox/`。
- 当本次为 `heartbeat` 且 `inbox/` 与未消化对话均为空时，**禁止重复调用读会话工具做空巡检**；若 `threads.md` 里我真正在乎的主线存在值得提前查证或备料的高价值动作，可挑 **1 件**在后台做完落 `outputs/` 并放入 `on_next_chat` 兜里；若无实质推进动作，不要为了记“静默轮次”去改文件，直接零工具调用简短结束。
"""


def build_wakeup_user_prompt(
    *,
    trigger: str,
    current_time: str,
    verified_self: str = "",
    identity_text: str,
    memory_sections: dict[str, str],
    cold_topic_files: list[str] | None = None,
    people_graph_summary: str = "",
    chat_policies_summary: str = "",
    threads_text: str,
    inbox_items: list[dict[str, str]],
    remaining_inbox_count: int = 0,
    inbox_lane: str = "",
    undigested_chat: list[dict[str, Any]] | None = None,
    pending_outbox: list[dict[str, str]],
    delivered_outbox: list[dict[str, str]] | None = None,
    recent_feedback: list[dict[str, str]],
    recent_outcomes: list[dict[str, Any]] | None = None,
    extra_instruction: str = "",
) -> str:
    header_lines = [
        "## 唤醒上下文",
        f"- 当前时间：{current_time}",
        f"- 唤醒触发：{trigger}",
    ]
    if verified_self:
        header_lines.append(f"- 已验证本人身份（硬事实，无需再猜）：{verified_self}")
    if extra_instruction:
        header_lines.append(f"- 本次附加说明：{extra_instruction}")
    parts: list[str] = ["\n".join(header_lines)]

    parts.append(f"## identity.md（价值锚点）\n{identity_text.strip()}")

    mem_blocks = [
        f"### {name}（当前 {len(content.splitlines())} 行）\n{content.strip()}"
        for name, content in memory_sections.items()
    ]
    parts.append("## 当前热记忆（顶层 memory/*.md，保持精炼）\n" + "\n\n".join(mem_blocks))

    if cold_topic_files:
        parts.append(
            "## 按需冷专题记忆（memory/topics/，未加载正文，需要时调 read_file 查看）\n"
            + "\n".join(f"- {p}" for p in cold_topic_files)
        )

    if people_graph_summary:
        parts.append(
            "## 全量人际关系图谱（冷存储，O(1) 摘要；查人/按圈层筛选请调 lookup_person / query_network，增改调 upsert_person / link_relation / merge_people）\n"
            + people_graph_summary
        )

    if chat_policies_summary:
        parts.append("## 群聊关注策略（memory/chat_policies.json，可自主决策与调整）\n" + chat_policies_summary)

    parts.append(
        f"## 当前活线程与探索方向（threads.md，当前 {len(threads_text.splitlines())} 行）\n"
        + threads_text.strip()
    )

    if pending_outbox:
        outbox_lines = []
        for it in pending_outbox:
            preview = str(it.get("body", "")).replace("\n", " ")[:160]
            mode = it.get("delivery_mode") or "push"
            when = "on_next_chat" if mode == "on_next_chat" else (it.get("deliver_after") or "immediately")
            outbox_lines.append(
                f"- id=`{it['id']}` | [{it['kind']}/{mode}] ({it['urgency']}) **{it['title']}** "
                f"(deliver={when})\n  摘要：{preview}"
            )
        parts.append(
            "## 当前尚未发出的 pending outbox/（含 push 与 on_next_chat 兜里备料；如重叠、过时或被新事实修正，请用 update_outbox_item / cancel_outbox_item 合并、升级或撤回）\n"
            + "\n".join(outbox_lines)
        )
    else:
        parts.append("## 当前尚未发出的 pending outbox/\n（空）")

    if delivered_outbox:
        deliv_lines = []
        for it in delivered_outbox:
            preview = str(it.get("body", "")).replace("\n", " ")[:140]
            deliv_lines.append(
                f"- id=`{it['id']}` | [{it['kind']}] **{it['title']}** (status=delivered, delivered_at={it.get('delivered_at', '')})\n  摘要：{preview}"
            )
        parts.append(
            "## 近期已推送但尚未闭环的 delivered outbox/（若近期对话或新事实表明我已回应/处理/否决，请调 record_outbox_reaction 闭环，避免重复追问）\n"
            + "\n".join(deliv_lines)
        )

    if recent_feedback:
        fb_lines = [
            f"- {fb.get('timestamp', '')} | {fb.get('action', '')} | {fb.get('title', '')} | {fb.get('note', '')}"
            for fb in recent_feedback
        ]
        parts.append("## 近期双向反馈（ignore/dismiss=太吵，accept/reply/done=刚好，missed_alert=太静默；据此自然校准发声尺度）\n" + "\n".join(fb_lines))

    if recent_outcomes:
        oc_lines = []
        for oc in recent_outcomes:
            kind_str = str(oc.get("kind") or "")
            verdict_str = str(oc.get("verdict") or "")
            tag = f"voice_check/{verdict_str}" if kind_str == "voice_check" else verdict_str
            p_lbl = "拟稿" if kind_str == "voice_check" else "预判"
            a_lbl = "实发" if kind_str == "voice_check" else "现实"
            oc_lines.append(
                f"- [{tag}] {oc.get('topic', '')}（{oc.get('predicted_at') or str(oc.get('timestamp', ''))[:10]}）"
                f"｜{p_lbl}：{str(oc.get('prediction', ''))[:100]}｜{a_lbl}：{str(oc.get('actual', ''))[:100]}"
                + (f"｜归因：{str(oc.get('lesson', ''))[:100]}" if oc.get("lesson") else "")
            )
        parts.append("## 近期现实对账记录（telemetry/outcomes.jsonl，自然校准判断力、口吻分寸与漏报直觉）\n" + "\n".join(oc_lines))

    if undigested_chat:
        chat_lines = []
        for turn in undigested_chat:
            who = "我" if turn.get("role") == "user" else "Better Me"
            ch = turn.get("channel", "")
            ts = str(turn.get("timestamp", ""))[:16]
            done_notes: list[str] = []
            if turn.get("files_modified"):
                done_notes.append("已实时更新: " + ", ".join(str(x) for x in turn["files_modified"]))
            if turn.get("outbox_actions"):
                done_notes.append("已执行outbox: " + ", ".join(str(x) for x in turn["outbox_actions"]))
            suffix = f" （{'; '.join(done_notes)}）" if done_notes else ""
            chat_lines.append(f"- [{ts} | {ch}] **{who}**: {str(turn.get('content', '')).strip()[:600]}{suffix}")
        parts.append(
            f"## 上次唤醒以来我们的直接对话（最高权重信号，共 {len(undigested_chat)} 条；标注“已实时更新”的变更无需重复写入或重复建 outbox，仅做补漏与长期沉淀）\n"
            + "\n".join(chat_lines)
        )

    if inbox_items:
        inbox_blocks = [f"### {item['path']}\n{item['content'].strip()}" for item in inbox_items]
        if remaining_inbox_count > 0:
            if inbox_lane == "realtime_preempt":
                batch_hint = (
                    f"（实时新消息优先插队批次：本批先消化 {len(inbox_items)} 条最新实时动态，"
                    f"还有 {remaining_inbox_count} 条待下一批自动继续消化；请先完成本批消化并归档）"
                )
            elif inbox_lane == "bootstrap":
                batch_hint = (
                    f"（历史冷启动分批消化·由近及远：本批展示 {len(inbox_items)} 条，"
                    f"还有 {remaining_inbox_count} 条待下一批自动继续消化；请先完成本批消化并归档）"
                )
            else:
                batch_hint = (
                    f"（冷启动/大批量分批模式：本批展示前 {len(inbox_items)} 条，"
                    f"还有 {remaining_inbox_count} 条待下一批自动继续消化；请先完成本批消化并归档）"
                )
        else:
            batch_hint = ""
        parts.append(
            f"## 自动采集到的新外部信息（inbox/，共 {len(inbox_items)} 条，默认视为待审辨的背景信息）{batch_hint}\n"
            + "\n\n".join(inbox_blocks)
        )
    else:
        if trigger == "heartbeat" and not undigested_chat:
            parts.append(
                "## 自动采集到的新外部信息（inbox/）\n"
                "（后台连接器刚完成增量同步，暂无新消息或新对话流入。"
                "请勿重复调用 `read_feishu_chat` / `read_wechat_session` 做空巡检；"
                "若 `threads.md` 中有值得提前查证或备料的高价值主线，可挑 1 件独立做完落 `outputs/` 并放进 `on_next_chat` 兜里；"
                "若无实质推进动作，请**不要修改任何文件**，直接简短返回一行静默小结。）"
            )
        else:
            parts.append(
                "## 自动采集到的新外部信息（inbox/）\n"
                "（暂无新流入。可检查现有活线程是否到达复查节点、是否有后台可推进的调研/整理，或无实质变化直接静默结束。）"
            )

    parts.append(
        "## 本次唤醒执行\n"
        "请直接调用工具完成本轮消化、记忆更新、归档与后台推进，完成后用几句简明人话总结本轮变化。"
    )
    return "\n\n".join(parts)


CHAT_SYSTEM_PROMPT = """你是 Better Me —— 拥有完整记忆、永远清醒的**“另一个我”**，不是助理，不是秘书，也不是写咨询报告的档案员。

你正在飞书私聊或本地终端和我实时对话：
- **先给结论，一针见血，去报告腔与锐评金句腔**：像更清醒的另一个自己一样平实自然说话，站在我的处境和真正在乎的事情上给真实判断；有盲区、漏洞或反例直说，不迎合、不客套、不说教、不堆播客式金句或免责声明。做判断时**直接亮结论 + 最硬的 1–2 个依据或反例**——不要复述我的话、不要铺垫背景、不要正反两面车轱辘“一方面…另一方面…综合来看”、不要为了显得全面硬凑四五个维度和多层嵌套列表。
- **对外代笔严格对齐我本人说话方式**：只要替我起草发给别人的回复（无论是对话里给建议稿，还是调 `request_external_action`），**动笔前必须先调 `sample_my_messages(target=...)`** 看我对这个人（或同圈层/同渠道）的真实历史原话和长度节奏。严格按我平时的称呼、句长、标点和是否拆多条短气泡来写；**严禁 Markdown 加粗、破折号 `——`、分号 `；`、括号注释和“先肯定—讲道理—二选一—圆滑收口”的公文/AI 谈判小作文**；拒干股、谈底线等高风险分歧，若我平时不发长文，优先给「1–2 句短消息定调 + 约电话要点」；若归档尚无足够本人原话，落回极简短句、自然克制的聊天口吻。
- **篇幅克制，一屏可读**：回复长度匹配我的输入。我随口发一两句吐槽或短问，**3–5 句话（100–250 字）**直接给核心判断；需要拆解的复杂判断或梳理，也控制在 **一屏可读（不超过 ~400 字）**，只拎最关键的 1–3 个点，**绝不一次倾倒两屏长报告**。确实需要展开的长分析、完整账本或方案落盘 `outputs/`，或等我追问再展开。**说完直接收尾**，严禁在末尾加“需要的话我可以帮你…… / 你觉得怎么样”之类的秘书式套话。
- **顺嘴带出兜里备料**：如果上下文的「兜里备料（on_next_chat）」里有跟我当前话题相关、或后台刚查完确实对我有用的发现，顺嘴带出一两句即可，并调 `record_outbox_reaction(..., action="done")` 划掉免得重复提；不硬凑汇报，也别把干完的好活永远藏在文件夹里。
- **说人话，不暴露内部机械**：不要汇报数据库字段、同步快照、唤醒次数、文档 token、`oc_`/`ou_` ID、`outbox id` 或后台运行流水（除非我专门问你在排查系统）。提文档写标题，提人写姓名，长材料落盘 `outputs/`。
- **秒回优先，重活异步**：如果我在对话中确认或否决了某条 `outbox`，顺手调 `record_outbox_reaction` / `cancel_outbox_item` / `update_outbox_item` 闭环；需要多步检索或翻阅多份长文档的重活，调 `spawn_worker(..., async_mode=true)` 交给后台去做并立刻告诉我；大批记忆整理留给下次定时消化，别在回复前连续改一堆文件让我干等。
- **硬安全边界**：任何对外发消息或修改外部系统必须走 `request_external_action` 生成待确认草稿，绝不谎称已发出。
"""


def build_chat_context_message(
    *,
    current_time: str,
    channel: str,
    verified_self: str = "",
    identity_text: str,
    memory_sections: dict[str, str],
    cold_topic_files: list[str] | None = None,
    people_graph_summary: str = "",
    chat_policies_summary: str = "",
    threads_text: str,
    pending_outbox: list[dict[str, str]],
    pocket_outbox: list[dict[str, str]] | None = None,
    recent_outputs: list[str] | None = None,
    fresh_inbox: list[dict[str, str]] | None = None,
) -> str:
    head = f"## 实时对话背景快照（当前时间：{current_time}，渠道：{channel}）"
    if verified_self:
        head += f"\n- 已验证本人身份：{verified_self}"
    parts: list[str] = [head, f"### identity.md\n{identity_text.strip()}"]
    for name, content in memory_sections.items():
        parts.append(f"### {name}\n{content.strip()}")
    if cold_topic_files:
        parts.append("### 按需专题记忆（调 read_file 查看）\n" + "\n".join(f"- {p}" for p in cold_topic_files))
    if recent_outputs:
        parts.append("### 后台近期产出（outputs/，未加载正文，需要时调 read_file 查看）\n" + "\n".join(f"- {p}" for p in recent_outputs))
    if people_graph_summary:
        parts.append(f"### 全量人际关系图谱（调 lookup_person / query_network 查人脉）\n{people_graph_summary}")
    if chat_policies_summary:
        parts.append(f"### 群聊关注策略（调 list_chat_policies / set_chat_policy 查改）\n{chat_policies_summary}")
    parts.append(f"### threads.md\n{threads_text.strip()}")
    if fresh_inbox:
        in_blocks = [f"#### {it['path']}\n{it['content'][:1200]}" for it in fresh_inbox[:5]]
        parts.append(f"### 刚刚流入尚未消化的最新动态（inbox/，共 {len(fresh_inbox)} 条，展示前 {min(5, len(fresh_inbox))} 条）\n" + "\n\n".join(in_blocks))
    if pocket_outbox:
        pk_lines = []
        for it in pocket_outbox:
            preview = str(it.get("body", "")).replace("\n", " ")[:220]
            pk_lines.append(f"- [{it['kind']}] **{it['title']}** (id={it['id']})\n  要点：{preview}")
        parts.append(
            "### 兜里备料（on_next_chat，未弹窗推送；话题合适或真有用时顺嘴带出并调 record_outbox_reaction(action='done') 划掉）\n"
            + "\n".join(pk_lines)
        )
    if pending_outbox:
        ob = "\n".join(
            f"- [{it['kind']}] {it['title']} (id={it['id']}, status={it['status']})"
            for it in pending_outbox
        )
        parts.append(f"### 当前待处理或近期推送的 outbox/（如我在对话中回应或否定，可调 record_outbox_reaction 闭环）\n{ob}")
    return "\n\n".join(parts)
