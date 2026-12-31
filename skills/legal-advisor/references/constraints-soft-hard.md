# 法律顾问 Agent 的软约束 × 硬约束

> 原则：**软约束负责判断、话术和优先级；硬约束负责不可绕过的边界。** 重要红线不能只写在提示词里；每条红线至少要有一层代码/配置/权限兜底。只有软约束的，明确标为 `GAP`，不得宣称“已强制”。

## 一、双层定义

| 层 | 载体 | 特点 | 失效方式 |
| :--- | :--- | :--- | :--- |
| **软约束** | `advisor/AGENTS.md`、`SOUL.md`、`SKILL.md`、references | 指导判断、取舍、语气、升级路径 | 模型忽略/上下文丢失/提示注入 |
| **硬约束** | `ApprovalStore`、`gate_check`、`autonomy_policy`、`captcha_solver`、`legal_deadlines`、`case_state`、`config/*`、GitHub/GCloud 权限 | 代码/配置直接拒绝或锁定 | 需要改代码/配置才能绕过 |

## 二、约束矩阵

| 约束 | 软约束（提示词/技能） | 硬约束（代码/配置） | 状态 |
| :--- | :--- | :--- | :--- |
| 正式提交/发送前必须确认 | 黄灯 C 级；随机 4 位码文字确认；批量合并 | `ApprovalStore` `flock` + `COMMITTING` 状态机 + 全量 `payload_hash`（含 `body_file`/`prefill_spec_json`）+ `gate_check` | ✅ 双层 |
| B 级例行外部动作（开源版默认关闭） | 开源默认全部走 C 级人工确认；仅自托管用户显式开启本地 `autonomy.json` 后生效，一档司法/复议/撤诉永不自动 | `config/autonomy.example.json` 默认 `enabled: false`、`max_per_day: 0`；`autonomy_policy.py` 全文一档词与涉法涉诉硬拦截 | ✅ 双层 |
| 网页自愈定位与语义表单规划 | 网站改版优先 L0→L1→L2 自愈与可执行 playbook，不靠写死单一选择器；绝不自愈点击高危提交/缴费按钮 | `ai_page_helper.py` (`smart_locate` + 失效率自动淘汰 + `plan_semantic_prefill_spec`) + `portal_playbooks.py` (`get_runtime_hints`) + `is_high_risk_button` 硬拦截 + `browser_submit_guard.js` | ✅ 双层 |
| 跨系统独立解耦 | 本系统独立运行，不反向修改其他业务仓库状态；外部线索与录音索引均为可选只读输入 | `lead_12315_router.py` 默认本地 `reported_leads.json` 去重（`TRAVEL_LEAD_WRITEBACK` 默认关闭）；`RECORDING_CATALOG_DB`/`RECORDING_ARCHIVE_DIR` 环境变量可选注入 | ✅ 双层 |
| 新主张/和解/撤诉/资金 | 红灯/黄灯；必须请示 | 正式提交走 ApprovalStore；全文一档词硬拦；`modal_resolver.py` 硬禁自动点缴费/撤诉/放弃/删除及通用浏览器裸点签收按钮 | ⚠️ 部分（语义判断仍靠软约束） |
| 法院电子送达代签收与必处理闭环 | 仅允许走 `sign-court-delivery` 受控闭环代签收；签收后必做归档算期与下一步推进，拿不定主意或下载异常必立即问委托人 | `CourtOnlineAdapter.sign_and_intake_deliveries` + `court_service.plan_post_sign_action` / `persist_post_sign_obligation`（原子绑定 `0444` 归档、`legal_deadlines` 算期、`followup_store` 必办义务与异常即时请示）；`browser_submit_guard.js` / `modal_resolver.py` 继续硬拦通用浏览器无归档裸点签收 | ✅ 双层 |
| 验证码与弹窗容错 | 默认全部交由使用者在 Telegram 人工回码与确认；仅在配置显式启用时对本人账号开启辅助；人脸/扫码始终转本人 | `config/channels.json` 默认 `captcha_solver.enabled: false`、`slider_solver.enabled: false`；`modal_resolver.py` 硬拦高风险按钮 | ✅ 双层 |
| 浏览器通用操作 | 只读/预填/取证；不得点最终提交 | `agy` `permissions.allow` 仅放行 21 工具 + `permissions.deny` 硬禁 `browser_evaluate`/`browser_run_code` 等 9 个高危工具 + `browser_submit_guard.js` | ✅ 双层 |
| 部署重启与防重复提交 | 重启不掐断提交；中断后明确告知状态 | `wait_bridge_idle.py` 优雅排空 + `NEEDS_USER_INPUT`/`SUBMISSION_UNKNOWN` 分流 + 重启状态核查 | ✅ 双层 |
| PII/凭据 | 不写入仓库/日志/聊天 | `gate_check skill-audit`、Gitleaks、`.gitignore`、`bot.env` 600、GitHub Secret | ✅ 双层 |
| 密码/短信验证码 | 不索要、不落盘；默认零拦截，短信由本人转发或在聊天回码；仅显式配置受保护中继且启用开关时使用短租约 | 受保护 env、`sms_relay.py`（`silent_intercept: false` 默认关闭，租约 `finally` 释放）、`auth_challenge` 即时抹除 | ✅ 双层 |
| 证据原件删除 | 红灯，绝不自动删 | `evidence_guard.py`：原件 0444 + 删除必须 `claim_for_commit`（APPROVED + 非空路径/SHA 匹配 + 核销防重放），默认移入回收站；本机其他进程/Python 仍可绕过 | ⚠️ 部分硬约束 |
| 期限计算 | 必须用代码算，不心算 | `legal_deadlines.py` + `config/legal_calendar.json`（含 2026–2027 国务院官方节假日，跨出已覆盖年份显式告警） | ✅ 双层 |
| 案件状态与下一步 | 每案建档、事件留痕 | `case_state.py` 结构化状态 + `deadline_watch` 读取 | ✅ 双层 |
| 证据索引/去重 | 先哈希再使用 | `evidence_index.py` SHA-256/去重/索引 | ✅ 双层 |
| 匿名/实名披露模式 | 同一账号，按 action 选择 anonymous/real_name；匿名不带举报人 PII，但 12345 可保留负责人电话线索 | `ApprovalStore.identity_mode` + `gate_check --identity-mode anonymous` 拒绝手机号/身份证/邮箱（`hotline12345` 豁免，保留线索）；`case_state` 记录默认模式 | ✅ 双层（同一账号，不拆身份；12345 历史/线索不改动） |
| 最小权限 | 只申请必要权限 | GitHub Secret 仓库级、GCloud key 限制 `generativelanguage.googleapis.com`、MCP 单工具族 | ✅ 双层 |

## 三、当前明确的 GAP（需持续关注）

1. **证据原件删除**：已加 `evidence_guard.py`（0444 保护 + APPROVED/SHA 匹配 + 默认移入 `~/LegalCases/_证据回收站`，`--purge` 才永久删除）；OS 级 `rm` 已在 `agy` `permissions.deny` 拦截，但本机其他终端仍可直接操作，只读挂载未做。
2. **语义级“新主张/新法律立场”**：B 级靠固定模板硬锁，C 级由编号人工确认把关。
3. **跨系统解耦边界**：`LegalAdvisorAssistant` 与外部线索监控、录音归档等辅助仓库均保持独立解耦，默认不反向写外部仓库（`TRAVEL_LEAD_WRITEBACK` 默认关闭），外部线索与录音索引仅作为可选只读输入。

## 四、执行规则

- 新增任何“必须/绝不”规则时，同时写：**软约束写在哪个文件、硬约束落在哪个代码/配置、失败时怎么拒绝**。
- 只有软约束的规则，必须在矩阵里标 `GAP`，并在下一次迭代补硬约束；不得用“技能里写了”当成“已经强制”。
- 硬约束失败必须 fail closed：拒绝发送/提交/删除，并给出可执行的人工接管路径。
