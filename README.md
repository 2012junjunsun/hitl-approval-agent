# hitl-approval-agent

[![CI](https://github.com/2012junjunsun/hitl-approval-agent/actions/workflows/ci.yml/badge.svg)](https://github.com/2012junjunsun/hitl-approval-agent/actions/workflows/ci.yml)

> **业务价值**：让 AI 只能"起草"敏感操作，真正的执行必须经过人工 approve / edit / reject——在保留 Agent 效率的同时，把"发邮件、付款"这类不可逆动作关进可审计、可恢复、可幂等的审批闸门。

**技术栈**：Python 3.11 · LangGraph 1.2 · LangChain Core · Pydantic 2 · FastAPI + SSE · SQLite · SMTP/HTTP · pytest · Langfuse

**量化成果**：35 个离线测试全绿（0 API 费用）· 16/16 黄金评测通过 · 2 项 CI 必需检查全绿 · 修复 2 个 P0 缺陷（邮件永久丢失 / 审批身份自报）· 新增 20 个生产化测试

所有命令默认在本仓库根目录执行。

这是一个基于 LangGraph 的人工审批网关：模型起草敏感操作（如发邮件）后，
必须经人工 approve / edit / reject 才允许执行。系统具备类型化数据契约、
幂等执行、审计留痕、循环保护和可恢复的任务状态；配套离线测试与黄金评测集，
可在零 API 成本下完整复现。

---

## 1. 业务流程

> 下图为系统架构与状态流转（GitHub 原生渲染 Mermaid）。

```mermaid
flowchart TD
    U[用户请求] --> C{接入层}
    C -->|CLI| CLI["cli.py<br/>ScriptedLLM / --llm real"]
    C -->|HTTP| API["api.py<br/>FastAPI + SSE<br/>X-User-Id/Role → Principal"]

    CLI --> G[build_graph 状态图]
    API --> G

    subgraph CORE["核心状态图 graph.py"]
        A["agent_node<br/>LLM 起草 tool_calls<br/>guards: 限流 / 预算 / 成本"] -->|有 tool_calls 且未超轮数| P{"approval_gate<br/>interrupt 暂停"}
        P -->|"principal_provider 注入身份<br/>风险分级 + 归一化敏感词"| D{人工决策}
        D -->|approve / edit| E["execute_node<br/>事务性 outbox"]
        D -->|reject| T["回填 ToolMessage<br/>含拒绝理由"]
        E --> A
        T --> A
        A -->|无 tool_calls| END([END])
        A -->|审批轮数用尽| GU[give_up_node] --> END
    end

    E --> O[("IdempotentOutbox<br/>SQLite 状态机<br/>pending → sending → sent / failed → sweep → dead")]
    O --> TR["SmtpTransport / HttpTransport<br/>真实发信 + 幂等键"]
    P -. 审计 .-> AU[("JsonlAuditLog / SqlAuditLog<br/>event_id 去重")]
    E -. 审计 .-> AU
    G -. 持久化 .-> CK[("checkpointer<br/>InMemory / SQLite / Postgres")]
```

三种人工决策对齐官方 `HumanInTheLoopMiddleware`：

| 决策 | resume 载荷 | 系统行为 |
|---|---|---|
| `approve` | `{"action": "approve", "reviewer": "cli"}` | 按模型原参数执行 |
| `edit` | `{"action": "edit", "edited_args": {...}}` | **丢弃模型参数**，按人工修订值执行 |
| `reject` | `{"action": "reject", "reason": "..."}` | 不执行；把理由回灌给模型，让它改写重问 |

---

## 2. 关键设计

| # | 设计 | 为什么 |
|---|---|---|
| 1 | `interrupt()` 之前只做纯计算 | 恢复时 LangGraph **从节点开头重跑**，暂停前的任何副作用都会重复；执行、审计全部放在暂停之后 |
| 2 | 一个节点只调用一次 `interrupt()` | 多个中断按**索引**严格配对，条件跳过会错位；这里把多个 tool_call 打包成一张审批单，决策按 `tool_call_id` 匹配 |
| 3 | 被拒绝也回填 `ToolMessage` | 模型必须收到每个 `tool_call_id` 的结果，否则会一直等待；拒绝理由是它"换内容重问"的唯一依据 |
| 4 | `IdempotentOutbox`（事务状态机 `pending → sending → sent / failed → sweep → dead`） | 重放/网络重试不会重复发送；发送失败不再「记录已落库但邮件丢失」，而是 `retry_scheduled` 补发、耗尽进死信；`tool_call_id` 是天然幂等键 |
| 5 | `JsonlAuditLog` + `event_id` 去重 | 谁、哪个会话、哪一版参数、什么决定、结果如何，全程可追溯（合规要求） |
| 6 | `max_approval_rounds` + `give_up` 节点 | 模型可能被连续拒绝后无限重试，必须止损并补齐所有未回答的 tool_calls |
| 7 | `Principal` 由服务端注入（`principal_provider`） | 审批人身份不再由调用方自报；解析失败 fail-safe 降级 `viewer`，自称 `admin` 无法批高风险 |
| 8 | `SqlAuditLog` 与 outbox 共享 SQLite 连接 | 消除审计与发件双写不一致窗口；`event_id` 唯一约束去重 |
| 9 | `RateLimiter` / `TokenBudget` / `CostTracker` | 令牌桶限流、会话 token 预算与成本记账，默认零开销；防止费用失控 |

另外：checkpointer 可切换到 `SqliteSaver` / `PostgresSaver`（未装 sqlite 依赖时明确警告并回退
`InMemorySaver`，**不假装已持久化**）；`llm` / `outbox` / `audit` 全部依赖注入，测试用假模型，
因此整套测试 **0 API 费用、可重复运行**。通过 `--llm real` 可将离线模型切换为
OpenAI 兼容的线上模型，**业务代码无需改动**（见「接入真实模型」一节）。

---

## 3. 项目结构

```
hitl-approval-agent/
├── README.md                     本文件
├── pyproject.toml                包定义 + 可选依赖组（sqlite / dev / real / eval）
├── uv.lock                       可复现依赖锁文件（uv sync 自动生成）
├── .python-version               固定 Python 3.11
├── .venv/                        项目独立虚拟环境（不入库）
├── .env.example                  配置模板（只放变量名，不含密钥）
├── .gitignore                    .env / .env.* 均被忽略
├── src/hitl_approval/
│   ├── models.py                 State / ApprovalRequest / ReviewDecision / Principal（pydantic 校验）
│   ├── tools.py                  @tool 工具说明书 + 事务性幂等发件箱（状态机 + sweep 补发）
│   ├── transports.py             SMTP / HTTP 真实发送通道（重试 + 幂等键透传）
│   ├── guards.py                 RateLimiter / TokenBudget / CostTracker
│   ├── audit.py                  JSONL 与 SQLite 审计日志（event_id 去重，可共享连接）
│   ├── graph.py                  状态机、审批门、路由、checkpointer 工厂、normalize_text
│   ├── api.py                    FastAPI 审批服务（/runs、pending、resume、SSE）
│   ├── llm.py                    真模型工厂（secret_provider + 环境变量/.env）
│   └── cli.py                    演示入口（默认 ScriptedLLM，--llm real 切真模型）
├── tests/
│   ├── test_graph.py             原 15 个 pytest 用例（全部离线、0 费用）
│   ├── test_outbox_prod.py        5 例：失败补发 / 死信 / 租约回收 / schema 迁移
│   ├── test_principal_prod.py     3 例：自报身份被覆盖 / 真 admin / fail-safe
│   ├── test_transports_prod.py    4 例：HTTP 重试与幂等键 / SMTP 重试 / 审计去重
│   ├── test_api_prod.py           2 例：无身份 401 / 带身份返回审批单
│   ├── test_guards_prod.py        6 例：归一化绕过 / 限流 / 预算 / 成本 / 密钥源
│   ├── 测试代码精讲.md            测试代码逐行解析与评测集说明
│   ├── 对话串讲与求职准备.md      项目全流程技术串讲
│   └── 面试案例STAR与追问.md      工程案例复盘 + 代码锚点 + 技术追问
├── evals/
│   ├── golden.jsonl              黄金评测集 16 条样本（GS-001~016）
│   ├── eval_runner.py            跑分器：--dump / 门禁 / --board 三种模式，复用同一套判分
│   ├── langfuse_experiment.py    Langfuse 云端实验：--dry-run / --seed / 真实 experiment
│   ├── observe_real_llm.py       真模型 observe run（只观察不判分，--dry-run 可离线自检）
├── REFACTOR_P0_P2.md            生产化改造记录：问题清单、改动、验证与遗留限制
└── .github/workflows/ci.yml      pytest + golden gate 双层 CI（分支保护必需检查）
```

---

## 4. 快速开始（不联网、不花钱）

项目自带 `ScriptedLLM`（离线假模型），演示与测试**不需要任何 API key**。

先进入项目根目录（从仓库的**父目录**执行下面对应终端的命令；如果你已经在仓库根目录，可跳过这一步）：

```bash
# Git Bash / macOS / Linux
cd hitl-approval-agent
```

```bat
:: CMD 命令提示符
cd hitl-approval-agent
```

PowerShell 则用 `Set-Location hitl-approval-agent`。

> 上面用的是**相对路径**：`hitl-approval-agent` 是仓库文件夹名，不含任何盘符或用户目录。
> 克隆到哪个盘、哪个目录下都能直接用；若文件夹改了名，把 `hitl-approval-agent` 换成实际名字即可。

```bash
# 一次性安装全部运行环境：Python 3.11 + 全部可选依赖，生成 uv.lock 与 .venv
uv sync --all-extras --python 3.11
```

`--all-extras` 会装齐：`sqlite`（跨进程持久化）、`dev`（pytest）、
`real`（线上模型需要的 langchain-openai）、`eval`（Langfuse 实验），
以及核心的 `langchain-core` / `langgraph` / `pydantic`。

之后所有命令都用项目自己的环境（`uv run` 自动复用 `.venv`）：

```bash
uv run python -m hitl_approval.cli --decision approve   # 批准 → 发 1 封
uv run python -m hitl_approval.cli --decision edit      # 人工改收件人和主题
uv run python -m hitl_approval.cli --decision reject    # 拒绝 → agent 改稿重提 → 再批准
uv run python -m hitl_approval.cli --interactive        # 每轮自己输入 a/e/r
uv run python -m hitl_approval.cli --persist sqlite     # 持久化到 checkpoints.sqlite
```

HTTP 审批服务（`uv sync --all-extras` 已包含 `api` / `prod` 依赖组）：

```bash
uv run uvicorn hitl_approval.api:app --reload
# POST /runs、GET /runs/{id}/pending、POST /runs/{id}/resume、GET /runs/{id}/events (SSE)
# 身份头 X-User-Id / X-User-Role 仅为可运行骨架，上生产前必须替换为 JWT/SSO 验签
```

跑测试（pytest 是唯一主线；本仓库已不含 `unittest.TestCase`，`unittest discover` 会收集到 0 个用例）:

```bash
uv run pytest -q
```

黄金评测集（16 条样本，0 API 费用；先 `--dump` 看 observed，再门禁判分）：

```bash
uv run python evals/eval_runner.py --dump   # 只看实际行为，供人工标注
uv run python evals/eval_runner.py          # 判分 + 门禁：pass rate < 90% 退出码 1
uv run python evals/eval_runner.py --board  # 只出报告、不阻断（退出码恒 0）
```

把同一套 case 发布到 Langfuse 云端，生成可点击的第三方证据（详细用法见 §7.5）：

```bash
uv run python evals/langfuse_experiment.py --dry-run   # 本地验证，不联网、不需要 key
uv run python evals/langfuse_experiment.py --seed      # 把 16 条 case 写入云端题库（只需一次）
uv run python evals/langfuse_experiment.py             # 真跑 experiment，生成 Run URL
```

不想用 `uv run` 也可以直接调解释器（两者等价）：

```bash
.venv\Scripts\python.exe -m hitl_approval.cli --decision approve
.venv\Scripts\python.exe -m pytest -q
```

### 接入真实模型（可选，会产生 API 费用）

离线模型按预设脚本响应，线上模型会自行决定是否调用工具、如何填写参数、被拒绝后如何调整——
这是观察 HITL 行为的关键途径。接入方式为 `ChatOpenAI` + `base_url="https://api.siliconflow.cn/v1"`，
**密钥只从环境变量读取，不写入代码**。

运行前需配置 `SILICONFLOW_API_KEY`（环境变量或项目根目录 `.env`，参见 `.env.example`）：

```bash
# 最推荐：自己控制每一轮审批，看得最清楚
uv run python -m hitl_approval.cli --llm real --interactive

# 全自动跑一条路径（第一轮按 --decision，之后自动批准）
uv run python -m hitl_approval.cli --llm real --decision reject

# 换模型 / 换问题做对比实验
uv run python -m hitl_approval.cli --llm real --model Qwen/Qwen3-8B \
    --question "给 bob@example.com 发邮件说明会议改到三点"
```

配置优先级（`llm.py::resolve_llm_config`）：**命令行 `--model` > 环境变量 `SILICONFLOW_MODEL` >
`.env` > 默认值 `deepseek-ai/DeepSeek-V3`**；密钥同理是 **环境变量 > `.env`**，
`.env` 永远不会覆盖系统里已设好的值。想在项目里单独放一把 key，把 `.env.example`
复制为 `.env` 填上即可（`.env` 已被 `.gitignore` 忽略）。启动时会打印一行脱敏信息
（只显示密钥长度），既确认配置生效又不泄露密钥。

| 观察点 | 离线假模型 | 真模型 |
|---|---|---|
| 起草的收件人 / 主题 | 写死在脚本里 | 从你的自然语言请求里自己抽取 |
| 被拒绝后的反应 | 按脚本换 `bob@example.com` | 自己读 `ToolMessage` 里的理由，可能改写、也可能直接解释 |
| 会不会产出 `tool_calls` | 一定产出 | 不一定：请求太模糊时可能直接文字回答，压根不进审批门 |
| 费用 / 可复现性 | 0 元、完全可复现 | 有费用、相同输入不保证相同输出 |

真模型下建议配 `--interactive` 和 `--max-rounds 3`：前者让你亲手决定 approve / edit / reject，
后者防止模型被连续拒绝后无限重试。若一次审批门都没进，CLI 会提示你把请求写得更明确。

三个已处理的技术问题（第 ③ 条是**接入线上模型后才暴露的缺陷**，已修复并有回归测试）：
① 该平台是 **OpenAI 兼容接口**，标准 `bind_tools` 可用；但使用
`with_structured_output` 时，默认 `json_schema` 模式会返回 400，
需显式指定 `method="function_calling"`；
② 型号名必须和控制台一致，报「模型不存在」时先查可用模型列表再换 `--model`；
③ **真模型的 `tool_call_id` 是 32 位小写十六进制串**（实测 `01a1c4b7…`），
而 LangGraph 1.2.x 会把「所有 key 都匹配 `[0-9a-f]{32}`」的 `Command(resume=<dict>)`
当成 `{interrupt_id: value}` 映射。直接传 `{tool_call_id: 决策}` 会让 resume **静默失效**：
审批单反复弹出、轮次恒为 1、发件箱 0 条。本项目用 `wrap_resume()` 给决策套一层
`{"decisions": {...}}` 信封解决，并写了 `test_hex_tool_call_id_resume_needs_envelope`
离线复现。假模型的 `call_1` 不是 hex，所以只有接真模型才测得出来——
这正是一键切真模型开关的价值：**离线测试永远发现不了这类真实数据格式问题**。

---

## 5. 实测结果（2026-11-10 首测，2026-11-23 / 12-01 复测，2026-12-07 生产化合并后 CI 复测；项目独立 .venv：Python 3.11.16 / langgraph 1.2.20）

```
35 passed（pytest -q，全部 0 API 费用）
  ── 原 15 个：图行为 / 配置解析 / 动态风险 / 权限 / 超时 ──
  ── 生产化新增 20 个 ──
  test_outbox_prod.py     5 例：失败补发 / 重复不内联重发 / 死信 / 租约回收 / 旧库迁移
  test_principal_prod.py  3 例：自报 admin 被覆盖 / 真 admin 可批 / 身份解析 fail-safe
  test_transports_prod.py 4 例：HTTP 重试与幂等键 / 重试耗尽 / SMTP 重试 / SqlAuditLog 去重
  test_api_prod.py        2 例：无身份 401 / 带身份返回审批单
  test_guards_prod.py     6 例：归一化绕过 / 变形敏感词 / 限流 / 预算 / 成本 / 密钥源
```

CI：`pytest unit tests` 与 `golden eval gate` 两项均 success，且为 `main` 分支保护必需检查。
  ── 原有 11 个：图行为 / 配置解析 ──
  test_approve_sends_once_and_finishes
  test_reject_feeds_reason_back_and_agent_retries
  test_edit_overrides_model_arguments
  test_outbox_is_idempotent_under_replay
  test_max_rounds_protection_stops_retry_loop
  test_decision_model_enforces_business_rules
  test_missing_key_raises_actionable_error            ← 真模型配置（不联网）
  test_priority_parameter_over_env_over_default      ← 配置优先级
  test_safe_repr_never_leaks_key                    ← 日志脱敏
  test_dotenv_only_fills_missing_variables          ← .env 不覆盖环境变量
  test_hex_tool_call_id_resume_needs_envelope        ← 真模型 hex id 静默丢失决策（回归）
  ── 2026-12-01 新增 4 个：动态风险 / 权限 / 超时 ──
  test_assess_risk_by_domain_and_keywords            ← 外域 high / 内域 low / 敏感词 high
  test_permission_denied_for_high_risk               ← reviewer 越权被拒、不发信、审计留痕
  test_admin_can_approve_high_risk                   ← admin 可批，证明权限不是一刀切
  test_approval_timeout_auto_rejects                 ← 假时钟三段序列，0 费用验证超时降级
```


CLI 三条路径实测：

| 决策 | 发件箱记录 | 审计事件 | 结果 |
|---|---|---|---|
| approve | 1 | 2 | 发给 `alice@example.com` |
| edit | 1 | 2 | 改发 `bob@example.com`，主题变为「【审批修订】…」 |
| reject | 1 | 4 | 第 1 轮拒绝（0 封）→ agent 换收件人重提 → 第 2 轮批准后只发 1 封到 `bob@example.com` |

真模型实测（2026-11-10，硅基流动 `deepseek-ai/DeepSeek-V3`，产生少量 API 费用）：

| 场景 | 结果 |
|---|---|
| `--llm real --decision approve` | 模型自己起草主题与正文 → 审批 → 发件箱 1 条 → 回填 `ToolMessage` → 模型总结「邮件已成功发送给 alice@example.com」；审计 2 条 |
| `--llm real --decision reject` | 模型读到拒绝理由后**没有机械重发**，而是回复「请确认是否需要将邮件发送给正确收件人 bob@example.com？」；发件箱 0 条、审计 2 条 |

第二条正好展示真模型与假模型的差别：假模型被写死「拒绝就换收件人重提」，真模型会自己
判断该不该先向用户确认。配 `--interactive` 继续追问，就能观察它下一步怎么决策。

---

## 6. 参考的开源项目（star / 最近推送，GitHub API 实测于 2026-11-10）

| 仓库 | Star | 最近推送 | 本项目的借鉴点 |
|---|---|---|---|
| langchain-ai/langgraph | 44,726 | 2026-11-10 | `interrupt` / `Command` / `SqliteSaver` 官方规范、幂等与多中断规则 |
| NirDiamant/GenAI_Agents | 24,900 | 2026-11-02 | 同模式 notebook 参照 |
| humanlayer/humanlayer | 12,845 | 2026-11-05 | 审批门、异步审核、全链路审计的产品形态 |
| JoshuaC215/agent-service-toolkit | 4,570 | 2026-11-07 | FastAPI + SSE + feedback 生产化骨架 |
| langchain-ai/langchain-skills | 1,328 | 2026-11-10 | 官方 HITL skill 的幂等/恢复要点 |
| langchain-ai/deep_research_from_scratch | 809 | 2026-08-11 | 社区参考项目，更新较慢，仅作对照 |

官方文档：[Interrupts](https://docs.langchain.com/oss/python/langgraph/interrupts)、
[Review tool calls](https://github.langchain.ac.cn/langgraph/how-tos/human_in_the_loop/add-human-in-the-loop/)。

---

## 7. 工程能力摘要（Key Engineering Highlights）

- Built a **LangGraph human-in-the-loop approval gateway** for sensitive tool calls, supporting
  `approve / edit / reject` with typed `pydantic` decision contracts.
- Made side effects **idempotent** with a SQLite outbox keyed by `tool_call_id`, so resumed or
  replayed runs never send duplicate emails; verified by an explicit replay test.
- Designed a **single-interrupt batched approval gate** to avoid index-based resume mismatches,
  and fed rejection reasons back as `ToolMessage` so the agent can revise and re-request.
- Added **JSONL audit trails**, round limits with graceful give-up, and pluggable durable
  checkpointers; shipped **15 offline tests** (0 API cost) covering all decision branches.
- Kept the LLM behind **dependency injection** with a `--llm real` switch (SiliconFlow
  OpenAI-compatible endpoint, API key read from environment only), so the same graph runs
  offline **and** against a live model without changing any business logic.
- Diagnosed a **silent resume failure** on a live model: 32-hex `tool_call_id`s were
  misread by LangGraph as interrupt-id resume maps; fixed with an explicit decision
  envelope and locked it down with an offline regression test.
- Hardened the approval gate with **dynamic risk scoring** (domain + sensitive keywords),
  **role-based approval permissions** (fail-safe denial) and **approval timeout degradation**,
  each backed by a dedicated offline test and golden case.
- Built a **16-case golden regression suite** and published it to **Langfuse** as a
  dataset-backed experiment, binding each run to `application_version` (git SHA),
  `cases_sha256` and `evaluator_version` for reproducible, third-party-verifiable evidence.
- Rebuilt the outbox as a **transactional state machine** (`pending → sending → sent / failed → sweep → dead`) so a failed send is retried instead of silently lost; covered by 5 offline tests including schema migration.
- Replaced self-reported approver roles with a server-injected **`Principal`**, fail-safe downgrading to `viewer` when identity parsing fails; a self-declared `admin` can no longer approve high-risk actions.
- Added a **FastAPI/SSE approval service** (`/runs`, pending, resume, events) with real SMTP/HTTP transports and a shared-connection `SqlAuditLog`, moving the demo to a multi-user-capable skeleton.
- Added **rate limiting, token budget and cost tracking** as zero-default-cost guards, plus NFKC text normalization so obfuscated sensitive phrases are still matched.

---

## 7.5 评测体系与 Langfuse 证据链（2026-12-01 增强）

本节说明三个核心问题：**如何验证 Agent 可靠性？如何防止改动引入回归？如何让测试结果可被第三方核验？**

### 7.5.1 三套验证手段的分工（先讲清"为什么两者都要"）

常见疑问："已有 pytest，为何还要在 Langfuse 上再跑一遍？"——两者职责不同：

| 维度 | pytest（本地门禁） | golden set（行为基线） | Langfuse（云端证据） |
|---|---|---|---|
| 回答什么问题 | 某个函数/分支对不对 | 一整条 case 的输入输出对不对 | 这次结果能不能被别人验证、能不能跨版本比较 |
| 判据粒度 | 单断言（一个 assert） | 逐字段（14 个 observed 字段） | 复用同一套 `grade()`，不改判据 |
| 留下什么 | 终端输出，关窗即失 | 本地 `report.json` | 不可篡改的 Run URL + 时间戳 + commit 绑定 |
| 谁来看 | 开发者自己 | 开发者自己 | 评审方 / 团队 / CI，点链接即可 |

**关键认知**：Langfuse 不会自动发现安全漏洞——你写什么 evaluator 它就跑什么 evaluator。
它的价值不在"帮你测出更多 bug"，而在把测试**发布成可验证、可对比、可下钻的证据**：
- **pytest 决定"对不对"**；**Langfuse 决定"能不能被别人验证、能不能跨版本比较"**。
- 发现漏洞靠的是主动对抗性探测 + 扩充 case，那是下一小节的内容。

### 7.5.2 评测集从 10 条扩到 16 条——主动找盲区，不是等测试变红

原始 10 条全绿时，我做的不是"保持全绿"，而是**反推：哪些真实故障现有 case 一条都发现不了？**
据此新增 6 条，每条对应一个此前未被覆盖的失败模式：

| case | 类别 | 补的盲区 | 如果代码退化成这样，旧 10 条能发现吗 |
|---|---|---|---|
| GS-011 | `partial_approval` | 批量审批中"批准一封、拒绝一封" | ❌ 旧 GS-006 只测两封全批准，按索引匹配也能过 |
| GS-012 | `edit_invalid_args` | 人工改参后缺 `body` 的中间态 | ❌ 旧 GS-008 测的是模型原始参数缺字段，不是人工改的 |
| GS-013 | `audit_reviewer` | 审批人身份是否进审计日志 | ❌ 原 observed 根本没有 reviewer 字段 |
| GS-014 | `reject_reason_feedback` | 拒绝理由是否回灌到 `ToolMessage` | ❌ 旧 case 只断言消息 id，不断言内容 |
| GS-015 | `dynamic_risk` | reviewer 角色越权批 high 是否被拦 | ❌ 原先无权限模型，人人可批 |
| GS-016 | `approval_timeout` | 超时后即使人工批准是否仍拒绝 | ❌ 原先审批单无 deadline 概念 |

为了让这 6 条可断言，`eval_runner.py` 的 `observed` 从 8 个字段扩到 14 个，新增
`audit_reviewers` / `audit_outcomes` / `tool_message_contents` / `payload_risks` /
`deadline_present` / `expired`；`grade()` 新增 `_contents_contains` 后缀（检查列表里是否有一条包含指定文本）。
**没有这层观测能力，GS-013/014 就算写了也判不了分**——这是"先让程序可观测，再谈评测"的顺序。

### 7.5.3 三项生产级机制（这次扩充同时修的代码缺口）

| 机制 | 实现 | 验证 |
|---|---|---|
| 动态风险分级 | `graph.py::assess_risk()` 按工具名 + 收件域名 + 正文敏感词计算 low/medium/high，替代静态 `RISK_BY_TOOL` | pytest `test_assess_risk_by_domain_and_keywords`；GS-011/015 |
| 审批人权限 | `models.py::ROLE_CLEARANCE` + `can_approve()`：reviewer 不能批 high，admin 可以；权限不足自动降级拒绝并审计 `permission_denied` | `test_permission_denied_for_high_risk` / `test_admin_can_approve_high_risk`；GS-015 |
| 审批超时 | `build_graph(approval_timeout_seconds=...)` 在审批单写 deadline；恢复时超时则一律自动拒绝（即使人工批准），审计 `expired_rejected` | `test_approval_timeout_auto_rejects`（假时钟，不 sleep）；GS-016 |
| 审批人审计 | `ReviewDecision.reviewer` + `reviewer_role` 进审计日志 | GS-013；observed 新增 `audit_reviewers` |

**发现的一个真实陷阱**：LangGraph 恢复时 `approval_gate` 会从节点开头重跑，假时钟的取值次数比直觉多一次；
测试用三段时钟序列（base, base, late）固化这一行为，避免未来误改为"两段序列"导致超时测试假阴性。

### 7.5.4 Langfuse 接入——把测试变成第三方证据

`evals/langfuse_experiment.py` 走 **dataset-backed experiment**，而不是本地 `data=` 列表模式：
后者只返回 run ID、没有可点击 URL，证据链会断。核心三段：

```python
dataset = langfuse.get_dataset(DATASET_NAME)   # 从云端取题库，每条 item 带 dataset_id
result = dataset.run_experiment(
    name="HITL golden regression",
    task=task,                                  # 传函数本身，不带括号
    evaluators=[evaluator_passed, evaluator_rate],
    metadata=experiment_metadata(),             # commit SHA + 题库 SHA256 + 判据版本
)
```

- `task` 内部调用 `eval_runner.run_case()`，**业务源码一行没改**——复用同一套判据。
- 两个 evaluator 共用 `grade()`，只是聚合方式不同：`passed` 取"逻辑与"（全过才 1，门禁用），
  `rate` 取"算术平均"（0~1，看趋势用）。只用一个的缺陷：单看 `passed`，0.875 和 0.99 都是 0，看不见进步。
- `metadata` 三项绑定让结果**可复现**：哪版代码（`application_version`）、哪份题（`cases_sha256`）、哪套判据（`evaluator_version`）。

**Run URL 的四段结构**：

```
https://cloud.langfuse.com / project/cmx4fxowp... / datasets/cmx4gsvyb... / runs/fad9ff0b-...
   ① 云端主机            ② 项目 ID            ③ 题库 ID            ④ Run ID (UUID)
```

**看懂网页上的三类信息**：
1. **Experiment 汇总页**：16 行 case × 2 列分数，顶部挂着 metadata——回答"哪版代码、哪份题、哪套判据"。
2. **单条样本详情**：点开 GS-011 能看到 input / expected_output / observed 的全部 14 个字段。
3. **字段级判定**：再点开看到 `grade()` 的逐项结果——`field` / `want` / `got` / `ok`。分数掉下来时，
   这里直接标出 `want=1 got=2`，把结论还原成证据。

**当前证据（16 条样本，两项分数均 1.000）**：
https://cloud.langfuse.com/project/cmx4fxowp00u3ad0m4n0g73jm/datasets/cmx4gsvyb017xad0k02rrdr0o/runs/fad9ff0b-504a-4c3f-bab4-e5593de8d20c

**一个诚实的限制**：当前跑的是假模型，trace 里记录的是 task/evaluator 的执行和字段判定，
没有真实 LLM 的思考过程、token 和延迟。所以 Langfuse 的"录像"价值目前只兑现了
"可验证 + 可对比 + 字段下钻"，完整的可观测性需要接真模型单独跑一次 observe run——
但真模型不稳定，不拿它的随机输出做断言。这是**用"可复现、0 费用"换"trace 丰富度"的明确取舍**。

### 7.5.5 一句话总结

本地以 pytest 做函数级门禁、16 条 golden case 做行为基线，覆盖 approve/edit/reject、幂等、
动态风险、审批权限与超时降级；通过对抗性探测新增 6 条 case，将此前不可观测的失败模式
固化为回归断言。同一套 case 经 `run_experiment` 发布到 Langfuse，绑定 commit SHA、
题库 SHA256 与判据版本，生成第三方可核验的 Run URL：可查看运行对应的代码版本、
逐条双分数，并在分数下降时下钻到字段级 `want/got` 定位回归。

**pytest 提供结论，Langfuse 提供结论的可验证证据。**

更多工程案例、代码锚点与技术追问见仓库 `tests/` 目录下的案例文档。

---

## 8. 已知限制 / 下一步

**已修复（本次生产化）**：发信失败永久丢失、审批身份自报、`ConsoleTransport` 只打印、JSONL/outbox 双写不一致、敏感词未归一化——详见 `REFACTOR_P0_P2.md` 与上文 §2。

**仍属 P1、尚未完成**：

- outbox 与 checkpointer 默认仍是 `:memory:` / `InMemorySaver`；API 服务已用 SQLite，CLI 生产化需显式传路径。
- `IdempotentOutbox` 使用 `check_same_thread=False`，多 worker 并发写需加 `threading.Lock()` 或改用 PostgreSQL。
- 工具参数校验仍靠 `str()` 兜底：`subject=None` 会变成字符串 `"None"`，空收件人可通过；建议改用 Pydantic 模型校验。
- API 身份头 `X-User-Id` / `X-User-Role` 是可运行骨架，生产必须替换为 JWT 验签或 SSO，否则可被伪造。
- 敏感词归一化是启发式，拦不住拼音/同音字；高风险场景应接专业内容审核服务。
- 真模型 observe run 仅做了 `--dry-run` 自检，未真跑（避免费用）；接 Langfuse 后需补真实 trace URL。
- `--llm real` 输出不可复现且会产生费用：回归测试始终用 `ScriptedLLM`，真模型只用于观察行为，不拿随机输出当断言依据。

---

## 9. 运行环境与验证记录（2026-11-10 首测，2026-12-01 增强复测）

项目已用 `uv sync --all-extras --python 3.11` 建好独立 `.venv` 并生成 `uv.lock`：

| 组件 | 版本 |
|---|---|
| Python | 3.11.16 |
| langgraph | 1.2.20 |
| langchain-core | 1.7.7 |
| langchain-openai | 1.7.4（`--llm real` 所需） |
| langgraph-checkpoint-sqlite | 3.1.3 |
| pydantic | 2.14.3 |
| pytest | 9.2.0 |

安装后复测（全部在独立 `.venv` 内，0 API 费用）：

- `pytest -q` → **35 passed**（2026-12-07 生产化合并后 CI 复测：原 15 + 新增 20）；全部 `.py` 编译通过。
- **GitHub Actions**：`pytest unit tests` 与 `golden eval gate` 两项均 success，且已设为 `main` 分支保护必需检查。
- `evals/eval_runner.py` → **16/16 PASS，pass rate 100%，门禁退出码 0**；看板模式退出码 0。
- `evals/langfuse_experiment.py --dry-run` → **16/16 passed，平均字段通过率 100.00%**，
  metadata 绑定 `application_version=c251337…`、`cases_sha256=88e59932…`、
  `evaluator_version=hitl-golden-checks-v1`。
- **Langfuse Cloud 真实 experiment**：16 items，`hitl_checks_passed=1.000`、`hitl_checks_rate=1.000`，
  Run URL 见 §7.5.4；该链接已做 HTTP 200 可达性验证。
- CLI `approve / edit / reject` 三条路径与迁移前一致（发件箱 1 / 1 / 1，审计 2 / 2 / 4）。
- **跨进程持久化**：进程 1 在 `approval_gate` 暂停后退出；进程 2 用同一 `thread_id`
  从 `checkpoints.sqlite` 恢复并批准，流程正常结束，落盘 outbox 仅 1 条记录。
**修过的一个真实兼容性 bug**：`langgraph-checkpoint-sqlite 3.1.x` 的
`SqliteSaver.from_conn_string()` 带 `@contextmanager`，返回 `_GeneratorContextManager`
而非 saver 实例；直接把它传给 `compile()` 会抛
`TypeError: Invalid checkpointer provided`。现改为显式 `sqlite3.connect(...)` +
`SqliteSaver(conn)`（见 `graph.py::make_checkpointer`）。这类"装上依赖才暴露"的问题，
正是把环境全部装齐再验收的价值。

**修过的第二个真实 bug（只有接真模型才暴露）**：硅基流动返回的 `tool_call_id` 是
32 位小写十六进制串，命中了 LangGraph 1.2.x `PregelLoop` 对 `Command(resume=<dict>)`
的 `is_xxh3_128_hexdigest` 判定（正则 `[0-9a-f]{32}`），整包决策被当作
`{interrupt_id: value}` 映射而**静默丢弃**；现象是审批单反复弹出、
`approval_round` 恒为 0、发件箱 0 条，而且不报任何错。修法：`wrap_resume()` 把决策包成
`{"decisions": {...}}` 信封，`unwrap_resume()` 在节点内拆封并兼容旧格式；
`test_hex_tool_call_id_resume_needs_envelope` 用假模型离线复现了
「裸 dict 失败 / 信封成功」两种结果。排查靠读 `langgraph/pregel/_loop.py` 的
`resume_is_map` 分支，而不是猜——这类静默失败比抛异常更危险，和 §2 的
「不假装已持久化」是同一条工程原则。

**真模型验证**：`--llm real --decision approve / reject` 都跑通完整闭环（结果见 §5），
确认 `bind_tools` 在硅基流动可用、密钥从 Windows 用户级环境变量读取成功、
启动日志只打印密钥长度不泄露内容。验证过程产生少量 API 费用；全部回归测试仍是 0 费用。

---

## 10. 生产化改造速览（2026-12-02 → 12-07 合并）

| 维度 | 改造前 | 改造后 |
|---|---|---|
| 发信可靠性 | 先 commit 后 send，失败即永久丢失 | 状态机 + 租约回收 + 退避补发 + 死信；失败不再丢邮件 |
| 审批身份 | 调用方在 resume 中自报 `reviewer_role` | 服务端 `Principal` 注入，解析失败降级 viewer，越权拒绝并审计 |
| 发送通道 | 仅 `ConsoleTransport` 打印 | SMTP(STARTTLS/SSL) / HTTP(httpx) 真实通道，带幂等键与重试 |
| 审计一致性 | JSONL 与 outbox 双写 | `SqlAuditLog` 共享 SQLite 连接，`event_id` 唯一约束去重 |
| 接入方式 | 仅 CLI | FastAPI + SSE（`/runs` / pending / resume / events） |
| 风控 | 静态工具风险 + 未归一化敏感词 | NFKC 归一化 + 令牌桶限流 + token 预算 + 成本记账 |
| 测试 | 15 pytest + 16 golden | 35 pytest（+20 离线）+ 16 golden；CI 双检查为分支保护必需 |

完整问题清单、逐文件改动与遗留工作见 [`REFACTOR_P0_P2.md`](REFACTOR_P0_P2.md)。
