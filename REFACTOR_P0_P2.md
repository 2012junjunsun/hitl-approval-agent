# 生产化改造说明：P0 + P2（2026-12-02）

> 本文件记录本次改造的背景、内容、验证结果与 Push 建议。
> 分支：`refactor/prod-p0-p2`（基于 `main`，未合并、未推送）。
> 目标：把演示级 HITL 审批网关升级到可在真实环境运行，同时保持原有 15 个测试与 16 条 golden case 全绿。

---

## 1. 为什么改（问题清单）

审查发现两类必须修复的问题，以及一批真实环境所需能力：

| 级别 | 问题 | 后果 |
|---|---|---|
| 🔴 P0-① | 幂等发件箱 `send_once` 先 `commit` 后 `send`；发送失败时记录已落库 | 重试被判 `duplicate_skipped`，邮件**永久丢失**（已用项目真实代码复现） |
| 🔴 P0-② | `reviewer_role` 由调用方在 resume 里自报 | 调用方填 `admin` 即可批准高风险工具，权限形同虚设 |
| 🟡 P2-① | 只有 `ConsoleTransport`（仅打印） | 真实环境不发信 |
| 🟡 P2-② | 审计用独立 JSONL，与发件箱双写 | 崩溃在两次写入之间会留下不一致窗口 |
| 🟡 P2-③ | 只有 CLI，无 HTTP 接口 | 无法被前端/多用户调用 |
| 🟡 P2-④ | 无模型限流/预算，敏感词未归一化 | 费用失控风险；`请付 款` / `ＰＡＹＭＥＮＴ` 可绕过风控 |
| 🟡 P2-⑤ | 密钥只从环境变量读 | 无法对接密钥管理服务与轮换 |
| 🟡 P2-⑥ | Langfuse 只跑假模型 | 无真实 LLM 的 token / 延迟 trace |

---

## 2. 改了什么（按文件）

### 核心代码

| 文件 | 改动 |
|---|---|
| `src/hitl_approval/tools.py` | 重写 `IdempotentOutbox` 为**状态机**：`pending → sending → sent / failed → (sweep 补发) → dead`；新增 `status / attempts / next_attempt_at / lease_until / sent_at` 列与 `_migrate_schema()`（兼容旧库）；新增 `sweep_due()`（租约回收 + 退避补发）、`stats()`；`send_once` 失败返回 `retry_scheduled` / `dead_letter` 而非吞异常。原有三态语义（sent / duplicate_skipped / invalid_args）保持不变。 |
| `src/hitl_approval/models.py` | 新增 `Principal`（user_id / role / source），用于可信身份。 |
| `src/hitl_approval/graph.py` | `build_graph` 新增 `principal_provider`（P0-②）、`rate_limiter / token_budget / cost_tracker`（P2-④）；审批门用 `Principal` 覆盖调用方自报的 reviewer/role，provider 返回 None 时 fail-safe 降级 viewer；`agent_node` 可选接入护栏；新增 `normalize_text()`（NFKC + 去空白标点 + 小写），敏感词匹配走归一化文本。 |
| `src/hitl_approval/audit.py` | 新增 `SqlAuditLog`，接口与 `JsonlAuditLog` 一致（`record` / `read_all` / `close`），支持传入共享 SQLite 连接消除双写不一致；用 `event_id` 唯一约束去重。 |
| `src/hitl_approval/llm.py` | `resolve_llm_config` 新增可选 `secret_provider`，优先于环境变量，便于对接 Vault / Secrets Manager 与密钥轮换。 |

### 新增文件

| 文件 | 作用 |
|---|---|
| `src/hitl_approval/transports.py` | `SmtpTransport`（标准库 smtplib + STARTTLS/SSL，指数退避）与 `HttpTransport`（httpx，带幂等键透传与重试）。 |
| `src/hitl_approval/guards.py` | `RateLimiter`（令牌桶）、`TokenBudget`（会话 token 预算）、`CostTracker`（token/费用记账）。 |
| `src/hitl_approval/api.py` | FastAPI 审批服务：`POST /runs`、`GET /runs/{id}/pending`、`POST /runs/{id}/resume`、`GET /runs/{id}/events`（SSE）。身份从请求头解析并注入图（生产替换为 JWT/SSO 验签）。 |
| `evals/observe_real_llm.py` | 真模型 observe run：只观察不判分，记录 token / 延迟 / 行为，`--dry-run` 可离线自检。 |

### 测试与配置

| 文件 | 改动 |
|---|---|
| `tests/test_outbox_prod.py` | 新 5 例：失败补发、重复不内联重发、死信、租约回收、旧库 schema 迁移 |
| `tests/test_principal_prod.py` | 新 3 例：自报 admin 被覆盖、真 admin 可批、身份解析失败 fail-safe |
| `tests/test_transports_prod.py` | 新 4 例：HTTP 重试与幂等键、重试耗尽、SMTP 重试、SqlAuditLog 去重 |
| `tests/test_api_prod.py` | 新 2 例：无身份 401、带身份返回审批单 |
| `tests/test_guards_prod.py` | 新 6 例：归一化绕过、变形敏感词、限流、预算、成本、密钥源 |
| `pyproject.toml` | 新增 `api`（fastapi/uvicorn/httpx）与 `prod`（aiosmtplib）可选依赖组 |
| `uv.lock` | 同步更新（含 fastapi / uvicorn / langfuse 等新增依赖） |
| `.gitignore` | 忽略 `observe_audit.jsonl`、`outbox.sqlite` |

**原有测试文件（`tests/test_graph.py`、`evals/eval_runner.py`、`golden.jsonl`）一个字未改**——兼容性靠默认参数与保持旧语义实现。

---

## 3. 验证结果（2026-12-02）

```
uv run / .venv python -m pytest -q     → 35 passed（原 15 + 新 20）
evals/eval_runner.py                   → 16/16 PASS，pass rate 100%，[GATE] PASS
evals/observe_real_llm.py --dry-run    → 链路跑通，发出测试邮件，0 API 费用
```

P0-① 缺陷修复前后对比（用项目真实代码复现）：

```
修复前：第 1 次 SMTP 超时 → 记录已落库 → 重试 status=duplicate_skipped → 邮件永久丢失
修复后：第 1 次 SMTP 超时 → status=retry_scheduled、记录 failed → sweep_due 补发 → 最终 sent
```

---

## 4. Push / PR 建议

1. **不要直接 push 到 main**。推荐流程：
   ```bash
   git add -A
   git commit -m "feat: production hardening - transactional outbox, trusted principal, API and guards"
   git push -u origin refactor/prod-p0-p2
   ```
   然后在 GitHub 上开 Pull Request → CI（`pytest` + `golden gate`）跑绿 → 合并。

2. **PR 描述可直接引用本文件**，重点讲三点：
   - 修了"发送失败邮件永久丢失"和"审批人身份可自报"两个致命问题；
   - 补齐真实环境能力：真发送通道、审计落库、HTTP/SSE 接口、护栏、密钥源、可观测；
   - 原有 15 测试 + 16 golden case 全绿，新增 20 个离线测试。

3. **合并前注意**：分支保护里把 `pytest unit tests` 和 `golden eval gate` 两个 check 勾为必需（CI 里 job name 不是 workflow name `CI`）。

---

## 5. 已知限制 / 后续工作（本次未做，属 P1）

- **P1-①** outbox 与 checkpointer 默认仍是 `:memory:` / `InMemorySaver`；API 服务已用 sqlite，但 CLI 生产化需显式传路径。
- **P1-②** `IdempotentOutbox` 用 `check_same_thread=False`，多 worker 并发写需加 `threading.Lock()` 或换 PostgreSQL。
- **P1-③** 参数校验仍靠 `str()` 兜底，`subject=None` 变 `"None"`、空收件人可过检；建议用 Pydantic 模型校验工具参数。
- **API 身份头** `X-User-Id/Role` 是可运行骨架，**生产必须替换为 JWT 验签或 SSO**，否则头可被伪造。
- **真模型 observe** 未真跑（会产生费用），只做了 `--dry-run` 自检；正式环境接 Langfuse 后补 trace URL。
- **敏感词归一化**是启发式，拦不住拼音/同音字；高风险场景需接专业内容审核服务。

---

## 6. 一句话总结

本次把演示项目升级为生产骨架：**发信不再丢、审批不能冒充、能力可上 HTTP、成本与风险可控**，且完全向后兼容。
