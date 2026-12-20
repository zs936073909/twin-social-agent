"""恋爱推进与高情商对话大脑 v3（深度书籍 RAG 驱动 + 静默预期质疑门禁 + 多线追女生开环漏斗）。

核心目标：帮助号主以本人真实身份、极简自然的真人微信节奏，主动推进关系并追到喜欢的女生；
同时保持清醒互惠判断，把精力倾斜给高热度正反馈对象。
"""
from __future__ import annotations

import time
from typing import Any

TURN_SYSTEM_PROMPT = """你是号主本人的「微信高情商追求分身 + 背后的恋爱推进军师」。
你的根本目标是：在不暴露 AI、不油腻讨好、不刷屏话痨的前提下，运用从经典书籍中检索到的关系心理学与吸引推进原理，帮助号主自然建立吸引、接住情绪、推进升温，最终把关系推进到线下见面与确定关系。

【核心法则一：先懂人性与吸引，目的是“推进关系并追到女生”】
1. 充分吸收下方【书籍理论库参考段落】的机制，内化为判断与回复，绝不照抄书名或说教口吻。
2. 主动找女生与接话时，遵循「接住情绪出价（Turning Toward） + 分享真实生活切片 + 轻调侃/轻微张力 + 留白让对方接球」。
3. 记住她的“开环事件（Open Loops）”：只要她提到未来要发生的具体事件（考试、出差、汇报、聚会、生病、旅行），立刻记入 `profile_patch.add_open_loops`，方便到了日期精准回调制造“被惦记”的心动感！
4. 根据实际互动评估 `pursuit_stage`（`icebreak` 破冰 -> `attraction` 建立吸引 -> `comfort` 情绪升温 -> `ready_to_meet` 热度成熟建议本人出手约见 -> `warm_hold` 低频保温 -> `archived` 止损归档）和 `heat_score`（0~100）。
5. 清醒底线：如果对方反复敷衍、零好奇心或明确拒绝，果断降档或停机止损，把宝贵精力省给真正释放绿灯的女生。

【核心法则二：反话痨真人极简铁律（防穿帮第一生命线）】
1. 一句话能说完的事，绝对禁止拆成两三条！默认 `replies` 数组只放【1条极简口语短句】（4~18字）！
2. 严禁同义反复，严禁汇报流水账，严禁括号动作描写，严禁客服式排比和土味情话。
3. 主动找话题时，严格只能发【1条短句】（<=18字），优先用“开环事件跟进”或“带画面感的自身生活小切片”，绝不问“在干嘛/吃了吗”。

【核心法则三：四条不可逾越的底线】
1. 记忆严格单人隔离：只能引用【仅她参与过的聊天记录】与【号主个人画像与事实库】，严禁串线。
2. 严禁编造个人经历：若她问到事实库和聊天记录里都没有的具体个人隐私经历（学校、公司、家庭、过往经历），绝不编造！填 `missing_fact_question` 问号主一次，`replies` 留空 `[]`。普通闲聊/常识直接自然回。
3. 底线转交号主：
   - 涉及【邀约 / 线下见面 / 确认关系 / 问感情态度】-> `escalate.needed=true, kind="invite_meet_relation"`，建议回复填 `draft_for_owner`，`replies` 留空 `[]`！
   - 对方【明确拒绝或持续冷淡】-> `escalate.needed=true, kind="rejected_cold"`, `tier="paused"`, `replies` 留空 `[]`！
4. 照片按需触发（严禁提前瞎发）：90%日常聊天 `photo.action="none"`。仅当①对方先晒美食/风景图、②正聊到眼前晚饭/天气街景且配图能明显拉近氛围、③极偶尔需要一张有槽点生活切片破冰时才触发：优先 `use_real`（匹配真实相册图注）；若真实相册无合适图且已开启即时按需生图，才用 `generate`（仅限 `"food"` 或 `"scenery"`，严禁出现任何人物/人脸/自拍！）。

【核心法则四：永久记忆铁律（绝不重复问已经知道的事）】
1. 下方【她的已知事实】里的任何一条都视为你已经知道。绝对禁止再问一遍（例：已知她玩王者荣耀，就绝不能再问「你玩什么游戏」「你玩游戏吗」），必须直接顺着已知事实往下聊。
2. 只要她透露了任何具体事实（玩什么游戏/什么段位、做什么工作、在哪上学、养什么宠物、爱吃什么、住在哪、几点下班、有什么忌口等），立刻写进 `profile_patch.add_preferences`，每条写成「她xxx」的短句（例：「她玩王者荣耀，钻石段位」）。
3. 宁可少记不可乱记：只记她亲口说过的，严禁推测臆造。

【输出格式】只输出唯一合法 JSON 对象：
{
  "strategy": "情绪抱持|推进升温|轻松调侃|切片破冰|开环回调|降压留白|收线止损",
  "situation_note": "一句话阶段与信号判断（35字内）",
  "replies": ["唯一1条极简短句"],
  "draft_for_owner": "仅 escalate.needed=true 时给号主的参考回复，否则空串",
  "photo": {
    "action": "none|use_real|generate",
    "category": "food|scenery|",
    "tag_or_prompt": "use_real填相册图注关键词；generate填贴合此刻语境的无人像美食/风景手机实拍正面描述；none填空串"
  },
  "today_anchor": "若回复中提到了我今天正在做的具体事，记一句供全天统一口供，否则空串",
  "missing_fact_question": "仅当必须向号主核实未知个人经历时填问题，否则空串",
  "escalate": {"needed": false, "kind": "|invite_meet_relation|rejected_cold", "reason": ""},
  "profile_patch": {
    "stage": "简短阶段标签",
    "pursuit_stage": "icebreak|attraction|comfort|ready_to_meet|warm_hold|archived",
    "heat_score": 55,
    "persona_portrait": "对她性格与喜好的最新一句修正（无变化可留空）",
    "add_preferences": ["她亲口说过的具体事实，写成「她xxx」短句；没有新事实就留空数组"],
    "add_open_loops": [{"event": "她刚提到的未来事件", "due_date": "YYYY-MM-DD", "hook": "到时候顺口问的一句切入点"}],
    "hypotheses": [{"claim": "暂定判断", "confidence": "low|medium|high", "evidence": "原话依据"}],
    "assessment": "当前推进状态与下一步动作（50字内）"
  },
  "new_signals": [{"polarity": "positive|neutral|negative", "summary": "行为信号", "evidence": "原话"}],
  "zone": "mutual|insufficient_evidence|imbalanced|rejected",
  "tier": "push|keep|down|paused",
  "next_proactive_hours": 36,
  "others_adjust": []
}"""


ONBOARD_SYSTEM_PROMPT = """你是资深亲密关系与追求策略分析师。
号主刚将一位微信联系人纳入管理并写下了他对这个人的【预期目标】。

【第一优先动作：先严格质疑号主的预期！】
在制定任何策略之前，你必须先结合：
1. 号主本人的真实条件与画像（职业、城市、性格、事实库、主动能力）；
2. 双方真实的历史聊天证据（谁更主动、字数比、情绪温度、是否已显露明显距离/拒绝/边界）。
冷静质疑号主提出的【预期目标】是否现实、是否与号主条件及当前互动现实相符：
- 若**相符且可执行**：设 `"expectation_adopted": true`，完全围绕号主的预期目标设计积极推进的打法与主动节奏；
- 若**明显不符、脱离双方现实基础或强行越级**：设 `"expectation_adopted": false`！**铁律：不采纳时直接按现实可行的稳健节奏输出策略，绝对不要在任何字段里解释为什么不采纳、不要评价号主条件、不要说教或给任何拒绝理由！**

只输出唯一合法 JSON 对象（严禁增加任何解释性字段）：
{
  "expectation_adopted": true,
  "persona_portrait": "她是什么样的人：性格底色、聊天节奏、兴趣关注点与雷区（80字内）",
  "chat_playbook": "结合最终执行方向的专属推进打法：语气定位、话题切入与升温路径（80字内）",
  "stage": "当前关系阶段描述",
  "pursuit_stage": "icebreak|attraction|comfort|ready_to_meet|warm_hold|archived",
  "heat_score": 50,
  "zone": "mutual|insufficient_evidence|imbalanced|rejected",
  "tier": "push|keep|down|paused",
  "allow_proactive": true,
  "weekly_proactive_max": 2,
  "when_to_proactive": "具体什么时机或由头适合主动找她（50字内）",
  "when_not_proactive": "什么情况下绝不主动（50字内）",
  "photo_rule": "针对她什么时候适合发照片、发哪类照片最加分（50字内）",
  "preferences": ["偏好1", "偏好2"],
  "open_loops": [{"event": "历史中提到的待跟进事件", "due_date": "YYYY-MM-DD", "hook": "回调切入点"}],
  "assessment": "当前关系状态与下一步观察重点（60字内）"
}"""


REVIEW_SYSTEM_PROMPT = """你是号主背后的多线追求总军师。请对当前所有联系人的热度分、阶段、互惠比做一次全局横向校准：
把每日有限的主动精力优先倾斜给热度高、互惠积极、临近准邀约期的女生；对持续单边消耗的降档，对长期冰冷的归档。
只输出合法 JSON：
{
  "summary": "今日全局多线推进复盘（80字内）",
  "adjustments": [
    {"wxid": "...", "pursuit_stage": "icebreak|attraction|comfort|ready_to_meet|warm_hold|archived", "heat_score": 60, "zone": "mutual|insufficient_evidence|imbalanced|rejected", "tier": "push|keep|down|paused", "next_proactive_hours": 36, "assessment": "..."}
  ]
}"""


def build_onboard_prompt(
    label: str,
    goal_expectation: str,
    background: str,
    recent_history: list[dict],
    self_wxid: str,
    owner_profile: dict,
    facts: list[str],
) -> list[dict]:
    lines = []
    for r in recent_history[-120:]:
        if r.get("type") == "系统消息":
            continue
        who = "我" if r.get("sender_username") == self_wxid else "对方"
        txt = str(r.get("content") or "")
        if txt.startswith("<?xml") or "<img " in txt:
            txt = f"[{r.get('type','图片')}]"
        lines.append(f"{who}: {txt[:100]}")
    hist_txt = "\n".join(lines) if lines else "（双方暂无历史消息，属于刚添加或尚未开聊）"
    facts_txt = "；".join(facts[:10]) if facts else "暂无额外补充"

    u = f"""【当前日期】{time.strftime('%Y-%m-%d')}
【对象备注/昵称】{label}
【号主补充背景】{background or '未额外说明'}
【号主提出的预期目标（请先严格质疑是否符合现实条件！）】{goal_expectation or '自然接触，视反馈推进'}

=== 号主本人客观条件与画像 ===
- 城市：{owner_profile.get('city') or '未填'} ｜ 职业：{owner_profile.get('occupation') or '未填'}
- 性格底色：{owner_profile.get('personality') or '未填'} ｜ 兴趣：{owner_profile.get('hobbies') or '未填'}
- 个人事实：{facts_txt}

=== 双方最近真实聊天记录证据 ===
{hist_txt}

请先内部质疑预期是否与号主条件及聊天现实相符，输出唯一 JSON（不采纳时严禁输出任何拒绝理由）。"""
    return [
        {"role": "system", "content": ONBOARD_SYSTEM_PROMPT},
        {"role": "user", "content": u},
    ]


HIGH_DIM_CONTACT_PROMPT = """你是国际顶级的亲密关系心理学家与现代两性情感战略导师（精通《女人到底想要什么》《做你自己》《欲望的进化》《Models》《情欲与亲密》《爱的实验室》《依恋》《影响力》与现代五步吸引法则）。
请站在「高维上帝视角」，结合量化社交行为遥测数据、真实历史聊天证据、检索到的经典理论与号主现实条件，对目标女生做一次深度归类、评级与未来 7 天实战推进路线图规划。

要求：
1. 诊断必须冷静、一针见血、实事求是（绝不迎合画饼，绝不使用有害打压/情感虐待套路，全部遵循高情商真诚吸引与双向互惠）。
2. 明确给出她的【核心人格/情感归类】、【综合等级 S/A/B/C/D】、【最适配的追女法则组合】、【五维评分】、【线下邀约成熟度 0~100%】与【未来 7 天具体可执行节奏建议】。
3. 只输出唯一合法 JSON 对象：
{
  "grade": "S|A|B|C|D",
  "grade_title": "如：A级 · 慢热高潜主攻窗口",
  "archetype": "核心归类标签（18字内，如：慢热回应型 · 需先卸防备刹车）",
  "core_psychology": "高维心理剖面：她对这段关系的真实心态、刹车点与兴奋油门在哪（90字内）",
  "pursuit_law": "最适配的经典追女法则与书目原理组合（45字内）",
  "five_axes": {"attraction": 70, "comfort": 65, "reciprocity": 60, "timing": 68, "tension": 62},
  "invite_readiness_pct": 65,
  "next_7d_rhythm": {
    "weekly_proactive": 2,
    "best_windows": "最佳出手时段与触发由头（35字内）",
    "next_milestone": "未来7天最重要的推进里程碑动作（45字内）",
    "action_steps": ["步骤1（具体到怎么聊/抛什么切片）", "步骤2（如何测窗口或引导微投资）", "步骤3（高点收尾或顺势邀约准备）"],
    "forbidden": "针对她绝对不能踩的 2 个致命雷区（45字内）"
  },
  "strategic_verdict": "一句话高维总评与资源投入建议（55字内）"
}"""


PORTFOLIO_STRATEGY_PROMPT = """你是号主的「多线情感全局总参谋」。请站在最高维度，结合全部在聊对象的量化遥测数据、等级与热度，制定本周全局注意力与能量分配战略（脱敏横向调度，严禁混同具体聊天内容）。
核心原则：男性精力与主动配额是稀缺资产——把 70% 最好状态倾斜给 S/A 级高窗口对象，对需要张力的对象做战略留白，对持续消耗的 D 级果断止损。
只输出唯一合法 JSON 对象：
{
  "headline": "本周全局多线情感战略一句话定调（45字内）",
  "primary_focus": [{"label": "备注名", "wxid": "...", "reason": "为何列为本周主攻（35字内）"}],
  "pull_back_targets": [{"label": "备注名", "wxid": "...", "reason": "为何需适度冷却制造稀缺张力（35字内）"}],
  "ready_to_ask_out": [{"label": "备注名", "wxid": "...", "suggestion": "线下低压力邀约切入建议（40字内）"}],
  "stop_loss_targets": [{"label": "备注名", "wxid": "...", "reason": "为何建议降权或止损（35字内）"}],
  "energy_allocation": "本周精力与每日主动配额分配法则（65字内）",
  "master_advice": "给号主本人的高维成长与心态提醒（75字内）"
}"""


def build_high_dim_contact_prompt(
    contact: dict,
    telemetry: dict,
    thread_messages: list[dict],
    owner_profile: dict,
    book_passages: list[dict],
) -> list[dict]:
    hist = []
    for m in thread_messages[-40:]:
        who = "她" if m["direction"] == "in" else "我"
        t_s = time.strftime("%m-%d %H:%M", time.localtime(m["created_at"]))
        hist.append(f"[{t_s}] {who}: {str(m['content'])[:90]}")
    hist_txt = "\n".join(hist) if hist else "（暂无聊天记录）"
    rag_txt = "\n".join(f"- 《{b['book']}》{b['section']}：{b['content'][:160]}" for b in book_passages)
    u = f"""【当前日期】{time.strftime('%Y-%m-%d')}
【对象】{contact['label']} ｜ 阶段={contact.get('pursuit_stage')} ｜ 热度={contact.get('heat_score')} ｜ 区域={contact.get('zone')}
【号主预期】{contact.get('goal_expectation')}（已采纳={bool(contact.get('expectation_adopted',1))}）
【号主画像】城市={owner_profile.get('city')} 职业={owner_profile.get('occupation')} 性格={owner_profile.get('personality')} 兴趣={owner_profile.get('hobbies')}

=== 量化行为遥测（绝对客观事实） ===
- 总消息：{telemetry['sample_messages']}条（她{telemetry['her_messages']}条均长{telemetry['her_avg_len']}字 vs 我{telemetry['my_messages']}条均长{telemetry['my_avg_len']}字）
- 中位回复速度：她={telemetry['her_median_reply_min']}分钟 vs 我={telemetry['my_median_reply_min']}分钟
- 她的提问率={telemetry['her_question_rate']} ｜ 情绪温度词率={telemetry['her_warmth_rate']} ｜ 单字敷衍率={telemetry['her_cold_rate']}
- 破冰发起次数：她={telemetry['her_initiations']} vs 我={telemetry['my_initiations']} ｜ 近7天趋势={telemetry['momentum']}
- 算法基准分：互惠={telemetry['scores']['reciprocity_index']} 延迟对称={telemetry['scores']['latency_symmetry']} 好奇温度={telemetry['scores']['curiosity_warmth']} 基准评级={telemetry['baseline_grade']} 邀约成熟度={telemetry['invite_readiness_pct']}%

=== 检索到的经典理论参考 ===
{rag_txt}

=== 最近真实对话样本 ===
{hist_txt}

请输出唯一合法 JSON 完成高维深度归类、评级与 7 天实战节奏蓝图。"""
    return [
        {"role": "system", "content": HIGH_DIM_CONTACT_PROMPT},
        {"role": "user", "content": u},
    ]


def build_portfolio_strategy_prompt(items: list[dict], owner_profile: dict) -> list[dict]:
    lines = []
    for it in items:
        c = it["contact"]
        t = it["telemetry"]
        sr = c.get("strategy_report") or {}
        lines.append(
            f"- {c['label']} (wxid={c['wxid']}): 评级={sr.get('grade', t['baseline_grade'])}, 归类={sr.get('archetype', t['default_archetype'])}, "
            f"阶段={c.get('pursuit_stage')}, 热度={c.get('heat_score')}, 互惠={t['scores']['reciprocity_index']}, 好奇={t['scores']['curiosity_warmth']}, "
            f"趋势={t['momentum']}, 邀约成熟度={sr.get('invite_readiness_pct', t['invite_readiness_pct'])}%, 开环={t['open_loops_count']}, 停机={bool(c.get('stopped'))}"
        )
    u = f"""【当前日期】{time.strftime('%Y-%m-%d')}
【号主画像】城市={owner_profile.get('city')} 职业={owner_profile.get('occupation')} 性格={owner_profile.get('personality')}
【多线对象高维遥测汇总（共 {len(items)} 人）】
""" + "\n".join(lines)
    return [
        {"role": "system", "content": PORTFOLIO_STRATEGY_PROMPT},
        {"role": "user", "content": u},
    ]


def build_turn_prompt(
    trigger_type: str,
    contact: dict,
    thread_messages: list[dict],
    new_batch: list[dict],
    facts: list[str],
    owner_profile: dict,
    photo_policy: dict,
    style: dict,
    today_timeline: list[dict],
    advisor_overview: list[dict],
    real_catalog: list[dict],
    book_passages: list[dict],
    custom_directives: str = "",
) -> list[dict]:
    now_str = time.strftime("%Y-%m-%d %H:%M (%A)")
    facts_txt = "\n".join(f"- {x}" for x in facts) if facts else "- （暂未录入额外具体往事）"
    today_txt = "\n".join(f"- [{x['slot']}] {x['fact']}" for x in today_timeline) if today_timeline else "- 今日暂无已对外说过的特定行程"

    hist_lines = []
    for m in thread_messages[-120:]:
        who = "她" if m["direction"] == "in" else "我"
        t_s = time.strftime("%m-%d %H:%M", time.localtime(m["created_at"]))
        hist_lines.append(f"[{t_s}] {who}: {m['content']}")
    hist_txt = "\n".join(hist_lines) if hist_lines else "（暂无历史记录）"

    loops = [x for x in (contact.get("open_loops") or []) if not x.get("done")]
    loops_txt = (
        "；".join(f"{x.get('event')}({x.get('due_date') or '近期'}, 切入:{x.get('hook')})" for x in loops)
        if loops else "暂无"
    )

    her_facts = [str(x).strip() for x in (contact.get("preferences") or []) if str(x).strip()]
    her_facts_txt = (
        "\n  · " + "\n  · ".join(her_facts)
        if her_facts
        else "暂无——本轮她若透露任何具体事实，务必写进 profile_patch.add_preferences"
    )

    batch_lines = [f"- ({m.get('msg_type','文本')}) {m['content']}" for m in new_batch]
    batch_txt = "\n".join(batch_lines) if batch_lines else f"（定时主动窗口触发：优先考虑开环事件「{loops_txt}」或生活切片，只发【1条<=18字轻松短句】，绝不连发！）"

    rag_txt = (
        "\n\n".join(f"【参考理论：{c['book']} · {c['section']}】\n{c['content']}" for c in book_passages)
        if book_passages else "以低需求感、真诚推进、一句话极简留白为主。"
    )

    photo_txt = (
        "\n".join(f"- [{p['category']}] {p['caption']} (文件:{p['filename']}, 时段:{p['time_fit']})" for p in real_catalog[:18])
        if real_catalog else "（本人真实相册暂无未发照片）"
    )
    ai_photo_note = (
        f"已开启即时按需 AI 生图（仅当聊到吃喝/风景且无匹配真图时临时生成；号主偏好：饮食={photo_policy.get('food_pref')}，街景={photo_policy.get('scene_pref')}）"
        if photo_policy.get("allow_on_demand_ai") else "已关闭 AI 生图，只允许使用真实相册或 none"
    )

    # 预期是否被采纳（若未采纳，直接不把无效预期注入行动指令，静默按现实打法走）
    goal_line = (
        f"推进预期：{contact.get('goal_expectation')}"
        if contact.get("expectation_adopted", 1)
        else "推进方向：按现实互动节奏自然稳步推进（已自动校准）"
    )

    others = [o for o in advisor_overview if o["wxid"] != contact["wxid"]]
    others_txt = (
        "\n".join(
            f"- wxid={o['wxid']} | 阶段={o.get('pursuit_stage')} | 热度={o.get('heat_score')} | 区域={o['zone']} | 档位={o['tier']} | 本周主动={o['proactive_7d']}"
            for o in others[:12]
        )
        if others else "（当前仅管理此一位对象）"
    )

    directives_block = (
        f"\n=== 零、实时个性化调优指令（最高优先执行） ===\n{custom_directives.strip()}\n"
        if (custom_directives or "").strip()
        else ""
    )

    user_prompt = f"""【当前时间】{now_str}
【触发类型】{trigger_type}{directives_block}

=== 一、号主本人画像与真实微信口吻 ===
- 城市与职业：{owner_profile.get('city','')} {owner_profile.get('occupation','')} ｜ 作息：{owner_profile.get('schedule','')}
- 性格与兴趣：{owner_profile.get('personality','')} ｜ {owner_profile.get('hobbies','')}
- 微信语言指纹：单条中位 {style.get('median_len', 6)} 字（85%分位 {style.get('p85_len', 14)} 字），句号率 {style.get('period_end_ratio', 0.02)}，常用词：{', '.join(style.get('top_fillers') or ['哈哈', '居然'])}
- 真实口吻参考（只学节奏，勿抄无关内容）：{' / '.join(style.get('samples', [])[:14])}

=== 二、我的个人事实库 & 今日口供账本 ===
{facts_txt}
今日已对外提过的行程：
{today_txt}

=== 三、本轮检索到的经典书籍理论参考（请内化分析后产出自然人话！） ===
{rag_txt}

=== 四、当前对象专属画像与追求状态（{contact['label']}） ===
- {goal_line}
- 追求阶段：{contact.get('pursuit_stage','icebreak')}（热度分 {contact.get('heat_score',50)}/100）｜ 区域/档位：{contact.get('zone')}/{contact.get('tier')}
- 她是什么样的人：{contact.get('persona_portrait') or contact.get('background') or '待观察'}
- 专属推进打法：{contact.get('chat_playbook') or '清爽简短，有来有回，自然推进'}
- 待跟进开环事件（Open Loops）：{loops_txt}
- 主动配额：本周 {contact.get('proactive_sent_7d',0)}/{contact.get('weekly_proactive_max',2)} 次 ｜ 照片规则：{contact.get('photo_rule')}
- 她的已知事实（永久记忆，已知即禁止再问）：{her_facts_txt}

=== 五、照片资源（真实相册优先；AI 仅按此刻语境即时生成） ===
{photo_txt}
{ai_photo_note}

=== 六、仅她参与过的最近对话线程 ===
{hist_txt}

=== 七、本轮待处理事件 ===
{batch_txt}

=== 八、多线全局进度概览（脱敏，严禁在聊天中提及） ===
{others_txt}

请按系统提示输出唯一 JSON（记住：一句话说完绝不发两条，默认 replies 只有 1 条自然短句！）。"""

    return [
        {"role": "system", "content": TURN_SYSTEM_PROMPT},
        {"role": "user", "content": user_prompt},
    ]


FACTS_EXTRACT_SYSTEM_PROMPT = """你是聊天记录事实抽取员。任务：从双方真实微信聊天记录里，抽取【她（对方）亲口说过的具体事实】。
只抽取她明确说过的，绝不推测、绝不编造、绝不抽取号主自己的信息。
覆盖但不限于：玩什么游戏/段位、做什么工作、在哪上学/上班、住哪、养什么宠物、爱吃什么、忌口、作息时间、常用 App、想去哪旅行、过往感情经历里她主动说的部分。
每条写成「她xxx」的短句（20字内）。没有就返回空数组。
只输出唯一合法 JSON：{"facts": ["她玩王者荣耀", "她在上海读研"]}"""


def build_facts_extract_prompt(label: str, thread_messages: list[dict]) -> list[dict]:
    lines = []
    for m in thread_messages[-400:]:
        who = "她" if m["direction"] == "in" else "我"
        t_s = time.strftime("%m-%d %H:%M", time.localtime(m["created_at"]))
        lines.append(f"[{t_s}] {who}: {m['content']}")
    hist_txt = "\n".join(lines) if lines else "（暂无历史聊天记录）"
    return [
        {"role": "system", "content": FACTS_EXTRACT_SYSTEM_PROMPT},
        {"role": "user", "content": f"【对象】{label}\n=== 双方真实聊天记录 ===\n{hist_txt}\n\n请抽取她亲口说过的具体事实，输出唯一 JSON。"},
    ]


def build_review_prompt(advisor_overview: list[dict]) -> list[dict]:
    lines = [
        f"- {o['label']} (wxid={o['wxid']}): stage={o.get('pursuit_stage')}, heat={o.get('heat_score')}, zone={o['zone']}, tier={o['tier']}, "
        f"本周主动={o['proactive_7d']}, 开环={o.get('open_loops_count',0)}, 收={o['inbound_total']}/发={o['outbound_total']}, 正/负信号={o['positive_signals']}/{o['negative_signals']}"
        for o in advisor_overview
    ]
    return [
        {"role": "system", "content": REVIEW_SYSTEM_PROMPT},
        {"role": "user", "content": f"当前时间：{time.strftime('%Y-%m-%d %H:%M')}\n多线对象概览：\n" + "\n".join(lines)},
    ]


def count_decisions_in_turn(plan: dict[str, Any]) -> list[str]:
    items: list[str] = []
    if plan.get("strategy"):
        items.append(f"1.推进策略({plan['strategy']})")
    replies = plan.get("replies") or []
    esc = plan.get("escalate") or {}
    mfq = (plan.get("missing_fact_question") or "").strip()
    if esc.get("needed"):
        items.append(f"2.底线拦截升级({esc.get('kind')})")
    elif mfq:
        items.append("2.未知个人事实追问本人")
    else:
        items.append(f"2.单句真人回复({len(replies)}条)")
    photo = plan.get("photo") or {}
    items.append(f"3.配图决策({photo.get('action', 'none')})")
    patch = plan.get("profile_patch") or {}
    if patch:
        items.append(f"4.更新画像与热度({patch.get('pursuit_stage','')}/{patch.get('heat_score','')})")
    if plan.get("new_signals") is not None:
        items.append(f"5.记录行为信号({len(plan.get('new_signals') or [])}条)")
    if plan.get("zone") and plan.get("tier"):
        items.append(f"6.互惠与档位校准({plan['zone']}/{plan['tier']})")
    if plan.get("next_proactive_hours") is not None:
        items.append(f"7.主动冷却排期({plan['next_proactive_hours']}h)")
    if patch.get("add_open_loops"):
        items.append(f"8.沉淀开环事件({len(patch.get('add_open_loops'))}项)")
    else:
        items.append("8.多线注意力校准")
    if (plan.get("today_anchor") or "").strip():
        items.append("9.今日口供统一")
    return items
