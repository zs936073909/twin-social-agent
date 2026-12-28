# Twin · 量化亲密关系心理学引擎 & 微信 AI 分身多线推进双引擎系统

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](https://www.python.org/)
[![Platform: Windows](https://img.shields.io/badge/Platform-Windows%20%7C%20WeChat%204.x-07C160.svg)](#快速开始一分钟上手)
[![MCP v0.5.0](https://img.shields.io/badge/MCP-v0.5.0%20Zero--API-8A2BE2.svg)](#方案-b-接入纯原生零-api-agent-mcp)

> **Symbiotic Dyadic Social Agent (SDSA)**: An open-source, locally grounded, psychologically informed dual-engine relationship intelligence & WeChat 4.x autonomous communication framework.

---

## 为什么做 Twin？

市面上的微信机器人大多停留在「挂个大模型接口盲目自动回复」——话痨刷屏、满口 AI 客服味、跨人串线、盲目讨好、连发 5 条被拉黑、没有心理学底座，也没有任何可量化的关系诊断能力。

**Twin** 围绕「双边图灵测试」构建了一套**高可用、可量化、零构建、双引擎共生**的桌面系统：
1. **软件直觉易用且高可用**：零 Node 构建、开箱即用桌面端、中转站级多供应商故障转移与两段式真探活、三步准入硬锁、关窗即退后台；
2. **沟通高度拟人且有科学底座**：自动提取号主真实微信语言指纹、单气泡极简铁律、10 部经典两性心理与沟通著作 512d 本地向量 RAG、确定性量化社交遥测（$RI/LSS/CWI/IB$）、高维 S~D 评级与未来 7 天节奏规划、**方案 B 原生 Agent 实时零重启热整改方案 A**。

---

## 系统架构（双引擎共生设计）

```mermaid
flowchart LR
    WX["Windows WeChat 4.x<br/>(contact.db / session.db / UIA)"] <--> TR["Transport & Isolation Layer<br/>近30天热聊优先 + 单人绝对隔离"]
    TR <--> ENG["Plan A: 高自主常驻引擎<br/>(防话痨/四底线/开环调度/热调优)"]
    ENG <--> TEL["Quantitative Telemetry<br/>量化行为遥测 (RI/LSS/CWI/IB/五维)"]
    ENG <--> RAG["Hybrid Distillation RAG<br/>10部心理学与追女书库 + 512d BGE + LLM炼丹炉"]
    ENG <--> GW["Multi-Relay LLM Gateway<br/>单源多选批量入池 + 分级熔断 + 真探活"]
    ENG <--> DB[("Shared SQLite<br/>twin.sqlite3")]
    ENG <--> UI["Zero-Build Desktop WebUI<br/>Tailwind + Alpine + SVG五维雷达"]
    AGENT["外部 Frontier Agent<br/>(Claude / Gemini / Cursor / Codex)"] <-->|"Plan B MCP v0.5.0<br/>零外部API Key · 实时热整改方案A"| MCP["11-Tool Native MCP Bridge"]
    MCP <-->|"HTTP /api/agent/inspect & tune<br/>零重启实时个性化整改"| UI
    MCP <--> DB
    MCP <--> RAG
    MCP <--> TR
```

### 方案 A vs 方案 B 分工一览

| 维度 | 方案 A · 混合型高自主常驻系统 | 方案 B · 纯原生 Agent MCP (v0.5.0) |
| :--- | :--- | :--- |
| **适用场景** | 独立桌面端 24h 自动值守、可视化看雷达/传照片/管理中转站 | 在 Claude Desktop / Cursor / Codex / Antigravity 中用自然对话指挥 |
| **模型与费用** | 内置多中转站路由池（支持免费额度轮询/故障顺次兜底/本地 Ollama） | **零外部 API Key、零双份 Token**，100% 复用宿主 Agent 自己的模型 |
| **协同关系** | 共享同一 SQLite 与 BGE 书库，开放 `/api/agent/inspect` 与 `/api/agent/tune` | 可直接实时巡检并**零重启热整改**运行中的方案 A（指令/节奏/打法/书库） |

---

## 核心特性

### 1. 确定性量化社交行为遥测 & 高维战略总览（[twin/analytics.py](twin/analytics.py)）
完全基于单人真实聊天时间戳与文本特征的确定性数学建模（零大模型幻觉）：
- **双向投入比 ($RI \in [5, 100]$)**：综合对方与我方平均字数比 $\sqrt{(L_{her}+2)/(L_{me}+2)}$ 与消息条数比；
- **响应延迟对称度 ($LSS \in [10, 100]$)**：剔除 $>8\text{h}$ 过夜间隔后的双方有效回合中位回复延迟对数比；
- **好奇与情绪温度 ($CWI \in [5, 100]$)**：融合对方提问率、正向情绪词密度、连发分享率与单字敷衍率；
- **破冰发起比 ($IB \in [0, 100]$)**：沉默 $>6\text{h}$ 后的新会话主动发起比例；
- **五维情感雷达 + S~D 评级 + 7 天节奏蓝图**：可视化渲染 **吸引 / 舒适 / 互惠 / 时机 / 张力** 纯 SVG 雷达图、线下邀约成熟度进度条、单人深度诊断与**全局多线精力分配沙盘**（本周主攻 / 战略留白 / 准邀约窗口 / 止损降权）。

### 2. 10 部经典两性心理与追女书库 + 混合 LLM 蒸馏炼丹炉（[twin/kb.py](twin/kb.py)）
内置纯 NumPy 推理的 **`BAAI/bge-small-zh-v1.5`（512d，0 显存占用，按分片哈希增量缓存）**，沉淀 10 部深度著作（42 个可执行策略段），每轮跨书多样性召回直接驱动回复与主动推进：
1. 《Models》Mark Manson（非需求感、真诚极化、生活切片）
2. 现代四阶段推进地图（破冰 → 吸引 → 舒适 → 准邀约与钩子点）
3. 约翰·戈特曼《爱的实验室》× 罗兰·米勒《亲密关系》（情感竞价 Bids 与 **Open Loops 开环记忆**）
4. 《依恋 Attached》× 温尼科特抱持环境（回避型降压与内在小孩情绪镜像）
5. 《理性男性》清醒框架（行为兑现、投入对等与客观阈值止损）
6. 《非暴力沟通》× 高情商赞美与四步乒乓
7. **《女人到底想要什么？》×《做你自己》×《欲望的进化》**（回应型欲望、双重控制“先卸刹车再踩油门”、演化双轨吸引）
8. **现代五步吸引与双向投资法则（去暗黑操控重构版）**（保留好奇钩子、真实反差、双向微投资，坚决剔除精神打压与情感虐待，正向升级为独立框架与顺势邀约）
9. **埃丝特·佩瑞尔《情欲与亲密》×《诱惑的艺术》**（爱与欲望悖论、心理独立性、感官画面语言、峰终定律高点收尾）
10. **罗伯特·西奥迪尼《影响力》× 高阶多线节奏**（小承诺阶梯、废物测试三大黄金化解法、冷静期重启）

> 支持在控制台直接上传自定义 **`.md / .txt / .docx / .pdf / .html / .json`**，一键开启 **「大模型 API 精华蒸馏 + 本地 BGE 增量向量化」**，将任意书籍笔记转化为聊天推进能源。

### 3. 中转站级多供应商路由 + 单源多选批量入池 + 真探活（[twin/llm.py](twin/llm.py)）
- 内置 11 种常见供应商一键预设（魔搭、DeepSeek、硅基流动、OpenRouter、通义、智谱、Kimi、火山方舟、OpenAI、本地 Ollama、自定义 New API / One API 中转站）；
- 填一次 URL 与 Key，点 `/models` 拉取后按厂商筛选**一次勾选多个模型批量入池**；
- 支持 **优先级顺次兜底 / 轮询分摊额度 / 最低延迟优先** 三种策略；按 HTTP 状态码分级熔断（`401/402/403/404` 长熔断立刻切备胎，`429` 指数短冷却，`5xx/SSL` 双栈快试），冷却到期零浪费半开自愈；
- **两段式真连通探活**：拦截伪 200 网页 HTML、实测真实对话与 JSON 遵循及延迟（ms），彻底告别“假连上”。

### 4. 人性化防翻车硬底线与产品细节
- **近 30 天热聊优先**：加人弹窗默认锁定近 30 天正在聊的活跃好友（屏蔽长期未联僵尸好友），同时支持全量姓名/备注/全拼/拼音首字母毫秒搜索；
- **预期先质疑、不符静默拒纳**：建档时先结合号主客观条件与历史聊天校验预期，不符则静默校准，不输出拒绝理由不说教；
- **逐张独立标注真图 + 零预生冗余 AI 图**：一次上传 `N` 张照片展开 `N` 张独立标签卡片；AI 生图仅在聊天确实需要美食/风景照且无匹配真图时现场按需生成（硬性拦截任何人物与自拍）；
- **四重防轰炸与三底线锁**：默认单气泡极简短句、同义去重、36h 防连环追发、跨人防串线防火墙；仅在「本人手动接管」「涉及线下邀约/见面/确认关系」「对方明确拒绝或持续冷淡（0 调用止损）」三种底线介入。

### 5. 确认模式 / 自动模式严格分离
- **确认模式（默认）**：后台只同步消息、不调用模型；本人在控制台点「生成建议」才生成草稿，再点「确认发送」才发出。引擎层设有硬闸门，任何入口（面板、MCP、定时器）在未经本人确认时都只能出草稿，绕不过去。
- **自动模式**：需显式开启，开启后到点自主发送、不再向本人询问。
- **与同类项目的差异**：本项目的「读取对话 → 分析 → 草稿 → 本人确认」思路与 [狗头军师](https://github.com/shengjidaguai-china/goutoujunshi) / [狗头军师 Chat](https://github.com/shengjidaguai-china/goutoujunshi-chat) 同源；Twin 的增量在于确定性量化情感遥测（RI / LSS / CWI / IB / 五维雷达）、10 本书本地 BGE 向量 RAG、多供应商故障转移路由，以及可供外部 Agent 实时巡检与热整改的原生 MCP 桥接。

### 6. Personal Social OS 双核工作台（v2 新增）
围绕「个人社交操作系统」新增 **参谋室** 与 **星盘与棱镜** 两大主工作区（与微信聊天引擎共享同一本地 SQLite，无 LLM 时亦可离线确定性运行）：
- **每日 1 分钟社交晨报 + AI 参谋对话口**：聚合待拍板提醒、待落库投喂、到期开环与静默 14 天+ 联系人；支持点名提问与多轮追问，出站前自动经隐私脱敏与 `<untrusted_data>` 隔离。
- **万能投喂箱（Drop Box）**：随手粘贴抖音 / 小红书 / B站 / QQ / 微信链接或线下备忘（`Ctrl+Enter` 快捷提交），自动识别平台、提取事实偏好、解析中文相对日期（明天 / 下周四 / M月D日）生成开环，并自动捕捉「防漏嘴」关系线索一键落库。
- **私人社交弹药库（Ammo Library）**：按联系人兴趣/开环/关系氛围推荐 Top-3 未使用素材与贴合口吻的附言，支持关键词检索、平台筛选、一键复制与已用去重。
- **同心圆社交星盘 & 1-hop 防漏嘴隔离墙**：按恋爱/朋友/工作/家人 4 象限分扇区、按热度与近度分同心环（纯原生 SVG 零依赖）；开启「防漏嘴红线」后，不仅在星盘与聊天工作台高亮警示，更会在微信草稿生成与确认发送前由硬闸门自动拦截隔离对象与禁忌话题。
- **风格棱镜（Tone Mirror）**：对比你对单个联系人 vs 对方 vs 全局的语气指纹，一键生成「克制 / 调侃 / 温暖」三档草稿；你在聊天工作台微调草稿后发送，系统会自动记录改写偏好并反向注入后续回复提示词。
- **四象限社交能量账本**：可视化呈现「双向滋养 / 对方偏热 / 单向消耗 / 低频观察」投入产出散点，自动检出焦虑性长回复、连续追问未回等盲点。

---

## 快速开始（一分钟上手）

### 环境要求
- Windows 10 / 11 + **PC 微信 4.x**（已登录）
- Python 3.11+

### 1. 克隆并一键初始化
```powershell
git clone https://github.com/zs936073909/twin-social-agent.git
cd twin-social-agent
.\setup.bat
```
> `setup.bat` 会自动创建 `.venv`、安装 `requirements.txt` 并下载纯 NumPy 版 `BAAI/bge-small-zh-v1.5`（~95MB，无需显卡与 PyTorch）。

### 2. 启动独立桌面控制台（方案 A）
双击 **`start.bat`**（自动弹出独立桌面窗口 `http://127.0.0.1:8765`，默认开启「关窗即退」）：
1. **① 模型与中转站**：添加至少 1 个模型/中转站并通过真连通检测；
2. **② 我的人格与事实库**：填写你的真实城市、职业、性格底色与兴趣（自动提取你的真实微信语言指纹）；
3. **③ 真实照片与即时生图**：逐张标注上传你的日常美食/风景照，或保存按需即时生图偏好；
4. **④ 参谋室 / 星盘与棱镜 / 多线聊天工作台**：准入达标后默认进入 **参谋室**（每日晨报 + 万能投喂箱 + 弹药库 + AI 参谋），也可切换至 **多线聊天工作台** 点击「+ 添加微信好友」从近 30 天热聊中选择对象即可开始！

### 3. 方案 B 接入（纯原生零-API Agent MCP）
在 Claude Desktop / Cursor / Codex / Antigravity 的 MCP 配置中加入（或在方案 A「⚡ Agent MCP」页一键复制）：
```json
{
  "mcpServers": {
    "wechat-twin": {
      "command": "<your-repo-path>\\.venv\\Scripts\\python.exe",
      "args": ["-m", "twin", "mcp"],
      "cwd": "<your-repo-path>"
    }
  }
}
```
同时可将 [skills/wechat-twin-coach/SKILL.md](skills/wechat-twin-coach/SKILL.md) 载入 Agent Skills，直接用自然对话指挥或实时热整改方案 A。

### 4. 运行离线零密钥冒烟测试
```powershell
.\.venv\Scripts\python.exe -m tests.test_release_smoke
```

---

## 伦理、隐私与开源声明

- **本地隐私优先**：所有聊天记录、SQLite 数据库、密钥与个人照片均仅保存在你本机磁盘，`.gitignore` 已默认强隔离一切敏感数据，绝不上传任何第三方统计服务器。
- **正向情感伦理边界**：本项目明确反对并剔除了任何精神打压、冷暴力、情感虐待、虚假人设欺骗与强行骚扰；内置「明确拒绝立即 0 调用停机」「线下见面与关系确认交由本人拍板」硬锁，倡导真诚、松弛、边界清晰、双向互惠的亲密关系沟通。
- **致谢开源生态**：微信底层能力基于 [wechatauto-replica](vendor/wechatauto_fork/LICENSE) 本地分支改进；本地语义向量基于 `BAAI/bge-small-zh-v1.5`；零构建界面采用 `Tailwind CSS`、`Alpine.js` 与 `bigger-picture`。

## 贡献与参与

欢迎提交 Issue 或 PR。新成员可以从带有 `good first issue` 标签的任务开始（见 [Issues](https://github.com/zs936073909/twin-social-agent/issues)），例如为确认模式补充离线冒烟测试、完善 Windows 高 DPI 适配或扩充书库策略段。
