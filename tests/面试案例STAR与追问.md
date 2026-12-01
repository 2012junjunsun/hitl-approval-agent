# 面试案例：从 hitl-approval-agent 讲出工程判断力

> 用途：面试前 30 分钟速览 + 现场口述脚本。
> **代码来源**：所有代码块逐字来自本仓库磁盘上的实际文件（`src/hitl_approval/*.py`、`evals/*.py`、`tests/test_graph.py`），未改一个字符；定位用功能名或代码内容描述，不用行号索引。
> **讲法**：每个故事按 STAR 四句口述（90 秒），代码锚点只在被追问时展开，不必背。

---

## 0. 项目一句话定位（先背这句）

> 我做了一个 **LangGraph 人工审批网关**：模型起草发邮件这类敏感操作，必须先经人工批准才允许真正执行；并且把「谁批的、按什么风险批的、有没有超时」做成了可追溯、可回归验证的闭环。整套测试用假模型，**0 API 费用、完全可复现**。

三个数字锚点（被问"结果如何"时直接报）：
- **15 个 pytest 全部通过**（2.16 秒）
- **16 条 golden case，100% 通过**
- **Langfuse Cloud 真实 experiment 16 items，两个分数均 1.000**

---

## 1. 故事一：动态风险分级（把"一刀切"改成"按数据分类"）

### STAR 口述

- **S（情境）**：项目最初的风险分级是 `RISK_BY_TOOL = {"send_email": "high"}`，所有邮件一律高风险。
- **T（任务）**：面试官式追问是"你说按风险分流审批人，怎么分？"——静态字典答不上来，因为发同事的日程变更和给外部域名的付款通知风险完全不同。
- **A（行动）**：我把静态字典换成纯函数 `assess_risk()`，按**工具名 + 收件域名 + 正文敏感词**三因素计算 low/medium/high：未知工具保守给 medium，外部域名或含敏感词给 high，内域且无敏感词才给 low。
- **R（结果）**：新增 `test_assess_risk_by_domain_and_keywords` 与 GS-011/GS-015 覆盖，16 条评测集全过。

### 代码锚点（逐字来自 `graph.py`）

```python
def assess_risk(tool_name: str, args: dict) -> str:
    """按工具名 + 参数动态计算风险等级；纯函数、可离线单测。"""
    if tool_name not in TOOL_RISK_BASE:
        return "medium"
    base = TOOL_RISK_BASE[tool_name]
    if tool_name == "send_email":
        to = str(args.get("to", ""))
        domain = to.rsplit("@", 1)[-1].lower() if "@" in to else ""
        body = str(args.get("body", "")) + " " + str(args.get("subject", ""))
        if domain not in INTERNAL_DOMAINS or any(k in body for k in SENSITIVE_KEYWORDS):
            return "high"
        return "low"
    return base
```

逐行解析：

- `def assess_risk(tool_name: str, args: dict) -> str:` —— 定义函数；`: str`/`: dict` 与 `-> str` 是**类型注解**（type hint，写给人看的提示，Python 运行时不强制）。
- `"""按工具名 + 参数动态计算..."""` —— 文档字符串，点明"纯函数"这个关键性质。
- `if tool_name not in TOOL_RISK_BASE:` —— **未知工具保守给 medium**，这是 fail-safe 思想：宁可多审一次，不可假装低风险。
- `return "medium"` —— 提前返回，避免后续嵌套。
- `base = TOOL_RISK_BASE[tool_name]` —— 取工具基线风险（send_email 基线是 high）。
- `if tool_name == "send_email":` —— 只有邮件工具需要按参数细化。
- `to = str(args.get("to", ""))` —— `dict.get(key, default)` 取值，键不存在时返回 `""` 而不是抛 `KeyError`；`str()` 强制转字符串，防止参数类型异常。
- `domain = to.rsplit("@", 1)[-1].lower() if "@" in to else ""` —— 三层：
  - `rsplit("@", 1)` 从右侧最多切一次，`[-1]` 取最后一段即域名（避免收件人显示名里含 `@` 的误切）。
  - `.lower()` 统一小写，避免 `Alice@Company.com` 绕过白名单。
  - `if "@" in to else ""` 是三元表达式，没有 `@` 时域名为空字符串，后面会因不在白名单而判 high。
- `body = str(args.get("body", "")) + " " + str(args.get("subject", ""))` —— 把正文和主题拼起来一起查敏感词，防止敏感词藏在主题里。
- `if domain not in INTERNAL_DOMAINS or any(k in body for k in SENSITIVE_KEYWORDS):` —— `any()` 是"任意一个为真就为真"，里面是**生成器表达式**（惰性序列）。`or` 两边任一命中即高风险。
- `return "high"` —— 命中即返回。
- `return "low"` —— 内域 + 无敏感词才低风险。
- `return base` —— 非邮件工具走基线。

**块级总结**：整体作用是把"风险"从一个写死的标签变成可解释、可测试的函数。全局角色是审批门的数据来源。关键要点是**保守默认 + 双因素判定 + 纯函数可单测**。

### 高频追问

**Q：为什么用 `rsplit("@", 1)` 而不用 `split("@")`？**
A：收件人可能写成 `"张三 <zhangsan@company.com>"`，`split("@")` 会切出多段；`rsplit("@", 1)` 从右切一次，稳定拿到真正的域名部分。

**Q：这个规则能被绕过吗？**
A：能——比如把敏感词拆开写、或用合法域名下的可疑账号。所以生产系统里这只是第一层，还要配内容审核模型和额度上限。我在 README 的"已知限制"里写明了这一点，避免过度承诺。

**Q：为什么不直接交给 LLM 判断风险？**
A：LLM 判断不稳定、有费用、不可复现。规则引擎先做确定性判断，LLM 只作为补充层，这是分层防御的常规做法。

---

## 2. 故事二：审批权限的 fail-safe

### STAR 口述

- **S**：原来的 `reviewer` 只是个字符串 `"human"`，任何人都可批准高风险操作，没有"谁能批什么"的概念。
- **T**：合规场景要求高风险工具必须由更高权限角色批准。
- **A**：在 `models.py` 加 `ROLE_CLEARANCE` 权限表和 `can_approve()` 判定；审批门里对 approve/edit 做校验，权限不足自动降级为 reject。
- **R**：`test_permission_denied_for_high_risk` / `test_admin_can_approve_high_risk` 双向验证，证明不是一刀切。

### 代码锚点（逐字来自 `models.py`）

```python
ROLE_CLEARANCE: dict[str, frozenset[str]] = {
    "viewer": frozenset(),
    "reviewer": frozenset({"low", "medium"}),
    "admin": frozenset({"low", "medium", "high"}),
}


def can_approve(role: str, risk: str) -> bool:
    """角色是否有权批准该风险等级；未知角色/未知风险一律拒绝（最小权限原则）。"""
    return risk in ROLE_CLEARANCE.get(role, frozenset())
```

逐行解析：

- `ROLE_CLEARANCE: dict[str, frozenset[str]] = {` —— 用字典把"角色 → 可批风险集合"收成一张表；`frozenset` 是**不可变集合**，防止运行时被意外修改（权限表不该被调用方改）。
- `"viewer": frozenset(),` —— viewer 空集合，什么都不能批。
- `"reviewer": frozenset({"low", "medium"}),` —— 普通审批人只能批低/中风险。
- `"admin": frozenset({"low", "medium", "high"}),` —— 管理员全权限。
- `}` —— 闭合字典。
- `def can_approve(role: str, risk: str) -> bool:` —— 判定函数。
- `"""角色是否有权批准..."""` —— 文档字符串点明"最小权限原则"。
- `return risk in ROLE_CLEARANCE.get(role, frozenset())` —— 三层：
  - `ROLE_CLEARANCE.get(role, frozenset())`：角色不存在时返回空集合（不是 `None`），于是 `risk in 空集合` 恒为 `False`，**未知角色一律拒绝**。
  - `in` 是集合成员判断，O(1) 平均复杂度。
  - 整体返回布尔值。

**块级总结**：用不可变集合表达权限，未知角色 fail-safe 拒绝。这是"默认拒绝"（default deny）原则的落地。

### 审批门里的降级逻辑（逐字来自 `graph.py`）

```python
            elif enforce_permissions and decision.action in ("approve", "edit") \
                    and not can_approve(decision.reviewer_role, req.risk):
                # 权限不足同样降级为拒绝（fail-safe），并留下可审计的理由
                decision = ReviewDecision(
                    action="reject",
                    reason=f"角色 {decision.reviewer_role} 无权批准 {req.risk} 风险工具",
                    reviewer=decision.reviewer, reviewer_role=decision.reviewer_role,
                )
                outcome = "permission_denied"
```

逐行解析：

- `elif enforce_permissions and decision.action in ("approve", "edit")` —— 只对"批准/编辑"校验，拒绝动作本身无需权限；`enforce_permissions` 是可关闭的开关，便于灰度。
- `and not can_approve(decision.reviewer_role, req.risk):` —— 权限不足时进入分支。
- `decision = ReviewDecision(...)` —— **关键设计：不是抛异常中断整个图，而是把决策改写成 reject**，让流程正常走完并回填 `ToolMessage`，模型能收到明确理由。
- `action="reject",` —— 动作改为拒绝。
- `reason=f"角色 {decision.reviewer_role} 无权批准 {req.risk} 风险工具",` —— f-string 生成可审计的理由，会进 ToolMessage 和审计日志。
- `reviewer=decision.reviewer, reviewer_role=decision.reviewer_role,` —— 保留原审批人身份，责任链不断。
- `outcome = "permission_denied"` —— 独立的审计 outcome，便于事后统计。

**块级总结**：权限不足时"降级为拒绝 + 留痕"，而不是崩溃或静默放行。这是生产系统该有的失败方式。

### 高频追问

**Q：为什么不直接抛异常？**
A：抛异常会让图异常终止，模型收不到 tool result，可能卡住。降级为 reject 让流程走完、理由回灌、审计完整，是更可控的失败模式。

**Q：角色身份从哪来？谁能保证审批人不伪造角色？**
A：当前项目是演示版，角色由调用方传入。生产系统必须由认证上下文（如 JWT claim）注入，绝不能信任客户端自称的角色——我在 README 里把这点列为已知限制。

**Q：`frozenset` 相比 `set` 的好处？**
A：不可哈希 `set` 不能作为字典键或被并发修改；`frozenset` 不可变，适合做常量权限表，且可以被哈希、可安全共享。

---

## 3. 故事三：审批超时降级（含一个真实的 LangGraph 陷阱）

### STAR 口述

- **S**：`interrupt()` 挂起后，审批单可以无限期不处理，敏感操作一直悬着。
- **T**：需要 SLA——超时自动拒绝，且不能被"迟到的人工批准"绕过。
- **A**：在审批单 payload 写 `deadline`，恢复时比较当前时间；超时则无论人工传什么决策都强制 reject。用注入的 `now_fn` 假时钟做确定性测试。
- **R**：`test_approval_timeout_auto_rejects` 通过；**过程中发现 LangGraph 恢复时节点会从开头重跑，假时钟被多消费一次**——这是最有讲头的发现。

### 代码锚点（逐字来自 `graph.py`）

```python
        expired = bool(deadline and now_fn() > datetime.fromisoformat(deadline))
        decisions: dict[str, dict] = {}
        for req in requests:
            raw_decision = decisions_raw.get(req.tool_call_id) or {
                "action": "reject",
                "reason": "审批人未对该工具调用作出决定",
            }
            decision = ReviewDecision.model_validate(raw_decision)
            outcome = "decision_recorded"
            if expired:
                # 超时降级：一律拒绝，绝不因"迟到的人工批准"执行副作用
                decision = ReviewDecision(
                    action="reject", reason="审批已超时，自动拒绝",
                    reviewer=decision.reviewer, reviewer_role=decision.reviewer_role,
                )
                outcome = "expired_rejected"
```

逐行解析：

- `expired = bool(deadline and now_fn() > datetime.fromisoformat(deadline))` —— 三层：
  - `deadline and ...` 短路：没启用超时（deadline 为 None）时不会比较时间。
  - `datetime.fromisoformat(deadline)` 把 ISO 字符串解析回 datetime 对象。
  - `now_fn() > deadline` 判断是否超时；`bool()` 兜底为布尔值。
- `decisions: dict[str, dict] = {}` —— 收集最终决策。
- `for req in requests:` —— 逐条审批请求处理。
- `raw_decision = decisions_raw.get(req.tool_call_id) or {...}` —— 审批人没对的请求默认拒绝（不是默认批准），又一处 fail-safe。
- `decision = ReviewDecision.model_validate(raw_decision)` —— pydantic 校验，非法决策在此被挡。
- `outcome = "decision_recorded"` —— 默认 outcome。
- `if expired:` —— 超时分支。
- `decision = ReviewDecision(action="reject", reason="审批已超时，自动拒绝", ...)` —— **无论人工传了什么，都强制改写为拒绝**，杜绝迟到批准。
- `outcome = "expired_rejected"` —— 单独记审计，便于统计 SLA 违约。

**块级总结**：超时判定放在 interrupt 之后（恢复阶段），且强制覆盖人工决策，保证副作用不被迟到批准触发。

### 那个真实陷阱（代码锚点，逐字来自 `tests/test_graph.py`）

```python
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    late = base + timedelta(minutes=10)
    # LangGraph 恢复时 approval_gate 会从节点开头重跑：
    # 第1次取值=首次发起，第2次=重跑时重算 deadline，第3次=重跑后的超时判定。
    # 前两次都给 base（保证 deadline 仍是 base+60s），第3次给 late 才触发超时。
    times = iter([base, base, late])
    graph = build_graph(
        llm=FakeLLM([draft(), AIMessage(content="超时未执行。")]),
        outbox=outbox,
        audit=audit,
        approval_timeout_seconds=60,
        now_fn=lambda: next(times, late),
    )
```

逐行解析：

- `base = datetime(2026, 1, 1, tzinfo=timezone.utc)` —— 固定基准时间，`tzinfo=timezone.utc` 带时区，避免 naive/aware datetime 比较报错。
- `late = base + timedelta(minutes=10)` —— 比超时阈值（60 秒）晚 10 分钟。
- 三行注释 —— 记录**真实发现**：恢复时节点重跑，时钟取值次数比直觉多一次。
- `times = iter([base, base, late])` —— 把三个时间点做成**迭代器**，`iter()` 返回可逐个 `next()` 的对象。
- `graph = build_graph(...)` —— 注入假时钟。
- `now_fn=lambda: next(times, late)` —— `lambda` 是匿名函数；`next(times, late)` 每次调用取下一个时间点，取完返回 `late` 兜底。

**块级总结**：这段测试把"LangGraph 恢复重跑"这个隐蔽行为固化成三段时钟序列，避免未来误改成两段导致超时测试假阴性。**面试时讲这个故事，能体现你不是照着文档写代码，而是真的调试过框架行为。**

### 高频追问

**Q：恢复时节点重跑，那 interrupt 之前的副作用会怎样？**
A：会重复执行。这正是项目 README 第一条硬规则"interrupt 前只做纯计算"的原因——所有写库、发信、审计都放在 interrupt 之后。

**Q：超时用真实时间 sleep 来测不行吗？**
A：不行，测试会慢 60 秒且不稳定。注入 `now_fn` 假时钟是标准做法，确定性、零等待。

**Q：如果审批人正好在 deadline 那一刻提交呢？**
A：当前是 `>` 严格大于，边界时刻算未超时。生产系统建议明确定义为闭区间并写进 SLA 文档，避免歧义。

---

## 4. 故事四：真模型踩出来的静默失效 bug（最值钱的一条）

### STAR 口述

- **S**：接真模型（硅基流动 DeepSeek-V3）后，审批单反复弹出、发件箱 0 条，但**不报任何错**。
- **T**：定位为什么人工决策"消失了"。
- **A**：读 LangGraph 源码发现 `PregelLoop` 用 `is_xxh3_128_hexdigest` 判断 resume 字典是否为 interrupt-id 映射，正则是 `[0-9a-f]{32}`；真模型的 `tool_call_id` 恰好是 32 位十六进制串，决策被误判为映射而静默丢弃。解法是给决策套 `{"decisions": {...}}` 信封。
- **R**：写了 `test_hex_tool_call_id_resume_needs_envelope` 用假模型离线复现"裸 dict 失败 / 信封成功"，0 API 费用锁死回归。

### 代码锚点（逐字来自 `graph.py`）

```python
RESUME_ENVELOPE_KEY = "decisions"


def wrap_resume(decisions: dict[str, dict]) -> dict:
    """把 {tool_call_id: 决策} 包成 {'decisions': {...}} 再交给 Command(resume=...)。"""
    return {RESUME_ENVELOPE_KEY: decisions}


def unwrap_resume(raw: Any) -> dict[str, dict]:
    """从 interrupt 的返回值里取出决策；兼容未包信封的旧格式（教学版 / 离线测试）。"""
    if not isinstance(raw, dict):
        raise TypeError("resume 值必须是 {tool_call_id: 决策} 或 {'decisions': {...}} 的字典")
    if RESUME_ENVELOPE_KEY in raw and isinstance(raw[RESUME_ENVELOPE_KEY], dict):
        return raw[RESUME_ENVELOPE_KEY]
    return raw
```

逐行解析：

- `RESUME_ENVELOPE_KEY = "decisions"` —— 常量化键名，避免手写拼错。
- `def wrap_resume(decisions: dict[str, dict]) -> dict:` —— 包装函数。
- `return {RESUME_ENVELOPE_KEY: decisions}` —— 套一层信封，让顶层 key 不再是 hex digest，绕开框架误判。
- `def unwrap_resume(raw: Any) -> dict[str, dict]:` —— 拆封函数。
- `if not isinstance(raw, dict):` —— 类型检查；`isinstance` 认子类，比 `type(x) == dict` 更宽松。
- `raise TypeError(...)` —— 主动抛错，避免静默失败。
- `if RESUME_ENVELOPE_KEY in raw and isinstance(raw[RESUME_ENVELOPE_KEY], dict):` —— 两个条件：键存在且值是字典。
- `return raw[RESUME_ENVELOPE_KEY]` —— 拆出内部决策。
- `return raw` —— 兼容未包信封的旧格式。

**块级总结**：一层信封解决了框架把 hex id 误判为 resume map 的问题。关键要点是"读源码定位，而不是猜"。

### 高频追问

**Q：假模型的 id 是 `call_1`，为什么测不出来？**
A：`call_1` 不是 32 位 hex，不触发框架的误判分支。所以这条 bug 只有接真模型才暴露——这正是"一键切真模型开关"的价值。

**Q：为什么用离线测试就能锁死这个 bug？**
A：测试里手工构造一个 32 位 hex id（`01a1c4b7...`），用假模型跑，就能复现框架的判定逻辑，不需要真 API。

---

## 5. 故事五：幂等发件箱（副作用安全）

### STAR 口述

- **S**：LangGraph 恢复时会从节点开头重跑，网络重试也可能导致同一操作执行两次。
- **T**：保证"同一封邮件绝不发两遍"。
- **A**：用 SQLite 的 `INSERT OR IGNORE` + `tool_call_id` 作为主键实现幂等键，重复调用返回 `duplicate_skipped` 而不触发真实发送。
- **R**：`test_outbox_is_idempotent_under_replay` 验证两次调用只发送一次。

### 代码锚点（逐字来自 `tools.py`）

```python
    def send_once(self, key: str, args: dict) -> ExecutionResult:
        """同一个 key 无论调用多少次，真实发送最多一次。"""
        missing = [f for f in ("to", "body") if f not in args]
        if missing:
            return ExecutionResult("invalid_args", f"缺少参数: {', '.join(missing)}")

        payload = json.dumps(args, ensure_ascii=False, sort_keys=True)
        cursor = self._conn.execute(
            "INSERT OR IGNORE INTO outbox (idempotency_key, payload, created_at) "
            "VALUES (?, ?, ?)",
            (key, payload, datetime.now(timezone.utc).isoformat()),
        )
        self._conn.commit()

        if cursor.rowcount == 0:
            # 已经发过：不重复执行副作用，只把事实告诉模型
            return ExecutionResult("duplicate_skipped", "该 tool_call_id 已执行过，跳过重复发送")

        receipt = self._transport.send(
            str(args["to"]), str(args.get("subject", "")), str(args["body"])
        )
        self.transport_calls += 1
        return ExecutionResult("sent", receipt)
```

逐行解析（重点）：

- `missing = [f for f in ("to", "body") if f not in args]` —— **列表推导式**，找出缺失的必填字段。
- `payload = json.dumps(args, ensure_ascii=False, sort_keys=True)` —— `sort_keys=True` 让字典序列化后顺序稳定，避免同样参数因插入顺序不同而产生不同 payload。
- `"INSERT OR IGNORE INTO outbox ..."` —— SQLite 的幂等原语：主键冲突时忽略而不是报错。
- `cursor.rowcount == 0` —— 插入被忽略时 rowcount 为 0，说明这个 key 已经执行过。
- `return ExecutionResult("duplicate_skipped", ...)` —— 返回"跳过"状态，不触发发送。
- `receipt = self._transport.send(...)` —— 只有首次才真正调用发送通道。

**块级总结**：幂等键 + 数据库原子操作，是最小的副作用安全实现。关键点"先记录、再发送"，且把结果状态明确告诉模型。

### 高频追问

**Q：如果发送成功但 commit 失败呢？**
A：当前实现是 commit 在前、发送在后，所以不会出现这种顺序。反过来"记录成功但发送失败"会有漏发风险——生产系统需要 outbox 模式加后台重试补偿，README 里列为已知限制。

---

## 6. 故事六：评测集盲区补全（把"我发现的问题"变成资产）

### STAR 口述

- **S**：原有 10 条 golden case 看起来全绿，但我做代码审查时发现几个关键机制从未被验证。
- **T**：找出并补上评测盲区。
- **A**：逐条对照源码，补了 6 条 case：部分批准、edit 非法参数、审批人审计、拒绝理由回灌、动态风险权限、超时；同时给 `eval_runner.py` 的 `observed` 增加 6 个字段。
- **R**：评测集 10→16 条，全过；Langfuse 云端 experiment 16 items 双分数 1.000。

### 关键洞察（口述即可，无需代码）

| 盲区 | 为什么危险 | 补的 case |
|---|---|---|
| 批量审批全批准 | 若退化成按索引匹配，全绿也发现不了 | GS-011 一批准一拒绝 |
| edit 非法参数 | 人工改错参数也会造成事故 | GS-012 缺 body 被拦截 |
| 审计 reviewer 未断言 | 合规要求"谁批的"，却从没验证 | GS-013 |
| 风险分级未测 | 新写的函数没有回归保护 | GS-015 |
| 超时未测 | SLA 形同虚设 | GS-016 |

### 高频追问

**Q：怎么发现这些盲区的？**
A：拿 golden case 逐条对照源码分支——哪个分支没有对应 case，就是盲区。特别是"批量全批准"这类，看起来测了批处理，其实只覆盖了一种组合。

**Q：为什么全过还要补 case？**
A：全过只说明"现有 case 都通过"，不说明"所有重要行为都被覆盖"。评测集的价值在覆盖率，不在通过率。

---

## 7. 故事七：Langfuse 证据链（证明"我真的做过评测"）

### STAR 口述

- **S**：GitHub 上的 commit 只能证明写了代码，不能证明跑过评测。
- **T**：让面试官能点开链接看到真实实验记录和分数。
- **A**：用 `langfuse.get_dataset(name).run_experiment(...)` 而非 `data=` 本地列表模式——前者会生成可点击的 dataset run URL；把 commit hash、题库 SHA256、判据版本写进 metadata 绑定版本。
- **R**：公开链接 + README 证据索引，两个分数 1.000。

**可公开链接**（面试现场可直接打开）：
```
https://cloud.langfuse.com/project/cmx4fxowp00u3ad0m4n0g73jm/datasets/cmx4gsvyb017xad0k02rrdr0o/runs/fad9ff0b-504a-4c3f-bab4-e5593de8d20c
```

### 高频追问

**Q：SDK 4.18 踩过什么坑？**
A：`ExperimentResult` 没有 `experiment_url`，只有 `dataset_run_url` / `experiment_id`；且 `data=` 本地列表模式不生成 URL。我改用 `get_dataset(...).run_experiment(...)` 才拿到可点击链接。

**Q：密钥怎么管理？**
A：放环境变量，从 `.env` 加载，`.gitignore` 忽略；代码里只从环境读，不硬编码。Langfuse SDK 不自动读 `.env`，所以运行时显式 `source` 加载。

**Q：为什么用两个分数？**
A：`hitl_checks_passed` 是门禁硬开关（全过=1），`hitl_checks_rate` 是趋势软指标（能看出 0.875→0.9 的改善）。单看布尔值看不见进步。

---

## 8. 故事八：单中断批处理审批单（架构决策）

### STAR 口述

- **S**：官方 HITL 示例里每个 tool_call 调一次 `interrupt()`。
- **T**：多个中断按**索引**严格配对，条件跳过任何一步都会错位。
- **A**：改成"一个节点只调一次 interrupt"，把本轮所有 tool_call 打包成一张审批单，决策按 `tool_call_id` 匹配。
- **R**：GS-006 双工具批量、GS-011 部分批准都通过，证明按 id 匹配可靠。

### 高频追问

**Q：为什么多个 interrupt 会错位？**
A：恢复值按中断索引顺序消费。如果中间某个中断因条件分支没执行，索引就对不上，决策会被错配到别的调用上。

**Q：被拒绝的调用为什么要回填 ToolMessage？**
A：LangGraph 要求每个 tool_call 都有对应结果，否则模型会一直等待。而且拒绝理由是模型"改内容重问"的唯一依据——GS-014 验证了这个回灌。

---

## 9. 一页速查表（面试当天只看这页）

| 问什么 | 答什么（关键词） |
|---|---|
| 项目一句话 | LangGraph 人工审批网关，敏感操作先审批后执行 |
| 测试结果 | 15 pytest / 16 golden / 100% / Langfuse 1.000 |
| 三个硬规则 | interrupt 前纯计算 / 单节点单中断 / 每个 tool_call 都回填 |
| 三个新机制 | 动态风险分级 / 角色权限 fail-safe / 超时自动拒绝 |
| 最值钱的 bug | 32-hex tool_call_id 被误判为 resume map，信封解决 |
| 最深的发现 | LangGraph 恢复时节点重跑，假时钟要多取值一次 |
| 幂等怎么做 | SQLite INSERT OR IGNORE + tool_call_id 主键 |
| 为什么全绿还补 case | 通过率≠覆盖率，逐分支对照找盲区 |
| 为什么用假模型 | 0 费用、可复现；真模型只观察不拿来做断言 |

---

## 10. 简历英文 bullet（可直接粘贴）

- Built a **LangGraph human-in-the-loop approval gateway** for sensitive tool calls, with batched single-interrupt approval and idempotent SQLite outbox keyed by `tool_call_id`.
- Implemented **dynamic risk scoring** (tool name + recipient domain + sensitive keywords) and **role-based approval clearance** with fail-safe downgrade to rejection.
- Added **approval timeout** with deadline enforcement; diagnosed LangGraph's node-replay-on-resume behavior and locked it with a fake-clock regression test.
- Diagnosed a **silent resume failure** on a live model: 32-hex `tool_call_id`s were misread as interrupt-id maps; fixed with a decision envelope and an offline regression test.
- Shipped **15 offline tests and a 16-case golden suite (100% pass)**, with version-bound **Langfuse Cloud experiments** publishing two scores per case for verifiable evidence.
