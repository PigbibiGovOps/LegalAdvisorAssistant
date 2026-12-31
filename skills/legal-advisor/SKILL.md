---
name: legal-advisor
description: 开源个人法律工作流一体化技能：统筹案卷整理、民商/行政诉讼与复议文书排版、行业监管固证与行政监督流程。覆盖 3 分钟分诊、四轨路由与物理隔离、现行法条核验、双引擎中文法律文书排版、声明式多渠道打包与确定性硬门禁、人工把关的登录验证与提交前 4 位数字确认闭环，以及增量记忆整理。
---

# 法律工作流一体化技能（Legal Advisor Unified Skill）

本技能统一整合了「分诊与路径规划」「司法诉讼与复议排版」「行政监督与非诉协调」「登录验证与提交前硬确认」四套能力，适用于中国大陆跨地区、跨案由的个人法律事务整理与工作流辅助（不构成执业律师意见）。

## 一、五阶段通用办案管线

收到委托人的任何新案情、红章文书、裁判文书、合同发票、截图或录音转写，按以下 5 个阶段推进：

1. **阶段 1：来件分诊与红线算期（Intake & Triage）**
   - 必须用 `scripts/legal_deadlines.py`（含 2026–2027 法定节假日）精确算期，绝不心算；常见红线与分诊规则详见 [references/triage-and-tracks.md](./references/triage-and-tracks.md) 与 [references/case-state-and-deadlines.md](./references/case-state-and-deadlines.md)。
   - **少问、自己定**：只有缺失事实会实质改变法律结论且无法从案卷推断时，才核实 1–3 个关键问题；其余内部决策直接按 [references/autonomy-policy.md](./references/autonomy-policy.md) 推进并标注假设。
2. **阶段 2：四轨路由与物理隔离（Track Routing）**
   - 自动决定最优轨道组合，单轮只推 2–4 条最高 ROI 路线：
     - **司法维权轨（`judicial`）**：法院立案/答辩/上诉/再审、行政复议、劳动仲裁、法律援助 → 详见 [references/judicial-pleading.md](./references/judicial-pleading.md)。
     - **行政查处与监管固证轨（`regulatory`）**：12315、市场监管、医保、社保、卫健、行业主管前置固证 → 先拿官方查处书证再支撑民事/仲裁。
     - **行政监督与非诉协调轨（`supervision`）**：12389、12388、12309、12377、政务公开、热线倒查、案卷评查与网上信访 → 详见 [references/supervision-strategy.md](./references/supervision-strategy.md) 与 [references/channel-matrix.md](./references/channel-matrix.md)。
     - **非诉协商与合规施压轨（`negotiation`）**：律师函式本人书面催告、企业合规/ESG/IR 反映函、先行调解权衡。
   - **物理隔离硬铁律**：司法轨与非诉监督轨分目录、分联系方式、分话术；能用独立行政书证闭环的监督事项严守静默隔离，绝不自曝诉讼案号与败诉史。
3. **阶段 3：成稿、打包与确定性硬门禁（Draft, Pack & Gate）**
   - 文书排版统一调用仓库内唯一脚本 `scripts/build_pleading.py`（支持最高法 2025 要素式表格、传统段落式与空白 PDF 套打），自然中文命名，无数字前缀与下划线，正文禁用 Markdown 反引号（`` ` ``），成稿必做 PyMuPDF 逐页视觉查错（无孤行落款页、无溢出）。
   - 依据声明式配置 `config/channels.json`，调用 `scripts/pack_evidence.py` 自动输出无纸化合规包（官方邮箱 `< 900 KB` 证据本、总附件 `≤ 1.55 MB`；12388 拼图 JPG 总计 `< 1 MB`；人民法院在线服务高清无纸化 PDF）；当法院审查意见、立案补正或使用者明确要求线下按份数打印纸质材料时，调用 `scripts/build_print_bundle.py` 合成为单份「一键打印包 PDF」（默认双面防串页自动补空白页 + 按套配齐 + 首页中文打印核对清单），让打印机直接选「打印 1 份」即可出齐对应份数。
   - 任何对外动作前必须运行 `scripts/gate_check.py --channel <渠道> ...` 并全绿通过（exit 0）。
4. **阶段 4：自动化登录验证与预填停在提交前（Prepare & Auth Handoff）**
   - 完整渠道表（`womail`、`court_online`、`petition`、`12315`、`gdla_bar`、`gd_ysqgk`、`hotline12345` 与任意新站 `web_portal`）、视觉代理与登录接力细则见 [references/human-in-the-loop-auth.md](./references/human-in-the-loop-auth.md) 与 [references/browser-playbooks.md](./references/browser-playbooks.md)。
   - 预填完成后**物理停在最终提交/发送按钮前**，过 `gate_check` 并写 `ApprovalStore` 生成唯一 `approval_id` 与 `payload_hash`。
5. **阶段 5：随机 4 位数字确认 → 确定性提交 → 回执与到期盯办（Approve, Commit & Follow-up）**
   - 同一案件/同一批动作合并为一张确认卡：仅当委托人直接回复一次性随机 4 位数字确认码时放行提交；取消或修改意见直接接受自然语言回复（无需记忆固定指令格式）；禁止按钮误触，也不让模型猜发哪一笔。
   - 提交后按三态分流：`SUBMITTED` 登记回执入 `~/LegalCases/案件状态/` 与总台账；`NEEDS_USER_INPUT` 发实况截图说明未提交与补齐项并沉淀至 `PORTAL_PLAYBOOKS.md`；`SUBMISSION_UNKNOWN` 锁定防重绝不盲目重试。
   - 网上信访「已办结」自动核查是否空白办结（`blank_closure`），按 [references/supervision-strategy.md](./references/supervision-strategy.md) 第五节走复查、督查督办、信息公开或司法监督，不重复空耗每日 1 件配额。

## 二、真相源、零隐私与持续学习

- **档案与案卷路径**：当事人隐私档案 4 级只读查找顺序与本地案卷目录（`~/LegalCases/`；可选外部录音索引库通过 `RECORDING_CATALOG_DB` / `RECORDING_ARCHIVE_DIR` 环境变量注入）以 `advisor/AGENTS.md` 为唯一权威，严禁把真实隐私写入仓库或日志。
- **对外称谓红线**：对外正式文书一律以委托人本人名义出具，**严禁出现“代理意见”字样或冒充执业律师署名**。
- **单窗口持续学习**：新偏好与站点避坑经验脱敏沉淀进 `MEMORY.md` / `PORTAL_PLAYBOOKS.md`（长会话由桥接层自动压缩至 `MEMORY_COMPACT.md`）；跨案规则反哺本 Skill 或 `config/channels.json` 后必跑 `python3 scripts/gate_check.py --channel skill-audit --skill-dir skills/legal-advisor`（exit 0）。

## 四、模块索引

- 总控分诊与四轨路由：[references/triage-and-tracks.md](./references/triage-and-tracks.md)
- 司法诉讼、复议、法援与文书排版：[references/judicial-pleading.md](./references/judicial-pleading.md)
- 行政监督与非诉协调规范：[references/supervision-strategy.md](./references/supervision-strategy.md)
- 全国通用渠道矩阵与平台实测约束：[references/channel-matrix.md](./references/channel-matrix.md)
- 全国网上信访分流入口清单：[references/petition-portals.md](./references/petition-portals.md)
- 跨领域通用办理范式：[references/case-patterns.md](./references/case-patterns.md)
- Muse 式自动化登录验证与提交前确认闭环：[references/human-in-the-loop-auth.md](./references/human-in-the-loop-auth.md)
- 自主决策分级、少打扰与例行动作授权：[references/autonomy-policy.md](./references/autonomy-policy.md)
- 通用浏览器与站点自学（Playwright MCP）：[references/browser-playbooks.md](./references/browser-playbooks.md)
- 案件状态、期限引擎与证据索引：[references/case-state-and-deadlines.md](./references/case-state-and-deadlines.md)
- 软约束 × 硬约束矩阵：[references/constraints-soft-hard.md](./references/constraints-soft-hard.md)
