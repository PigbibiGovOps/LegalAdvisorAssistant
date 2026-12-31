# 案件状态、期限引擎与证据索引（Case State MVP）

> 目标：每案只维护一份结构化状态，不再靠翻聊天记录和散文台账；期限用代码算，证据用哈希管，下一步动作有人负责。

## 一、案件状态（`scripts/case_state.py`）

默认存放：`~/LegalCases/案件状态/<case_id>.json`（`LEGAL_CASE_STATE_DIR` 可覆盖，目录 700、文件 600）。

字段：

| 字段 | 含义 |
| :--- | :--- |
| `case_id` | 稳定案件标识（字母/数字/点/下划线/连字符，≤80） |
| `title` / `track` / `stage` | 标题、轨道（judicial/regulatory/supervision/negotiation/mixed）、阶段（intake/evidence/drafting/submitted/awaiting_reply/review/closed） |
| `identity_mode` | 默认披露模式：`real_name` 或 `anonymous`；单次提交可在 payload 覆盖 |
| `parties` / `case_refs` | 当事人角色、法院/信访/热线等案号或查询码 |
| `deadlines` | 名称、日期、自然日/工作日、来源、状态 |
| `events` | 时间、类型、摘要、来源（官方回执/送达/电话/邮件） |
| `evidence` | 证据 id、路径、SHA-256、大小、类型、标签 |
| `next_actions` | 动作、负责人（advisor/owner）、截止、状态 |

常用命令：

```bash
python3 scripts/case_state.py create --case-id case-2026-001 --title "某某案" --track judicial --identity-mode real_name
python3 scripts/case_state.py event --case-id case-2026-001 --type official_reply --summary "收到补正通知" --source court_online
python3 scripts/case_state.py deadline --case-id case-2026-001 --name "补正截止" --date 2026-12-20
python3 scripts/case_state.py deadline-rule --case-id case-2026-001 --rule petition_decide --start 2026-12-10
python3 scripts/case_state.py next --case-id case-2026-001 --action "起草补正说明" --owner advisor --due 2026-12-18
python3 scripts/case_state.py get --case-id case-2026-001
python3 scripts/case_state.py digest
```

原则：官方动作先写 `event`，再写 `next_action`；`next_action` 默认归顾问，只有需要委托人决策/签字的才写 `owner=owner`。

## 二、期限引擎（`scripts/legal_deadlines.py`）

- 时区固定 `Asia/Shanghai`（`LEGAL_TZ` 可覆盖）。
- 规则表内置：一审民事判决上诉一般 15 日、可上诉的一审民事裁定一般 10 日、行政复议 60 日、行政诉讼直接起诉 6 个月、信息公开 20 工作日（可延 20）、信访受理 15 日/办结 60 日/延期 30 日/复查 30 日/复核 30 日、劳动仲裁 1 年。
- 工作日默认跳过周末并叠加 `config/legal_calendar.json` 中已核验的 2026–2027 年国务院官方节假日与调休补班日；跨出已覆盖年份时代码会显式告警，绝不猜测。
- 用法：

```bash
python3 scripts/legal_deadlines.py --rule civil_appeal --start 2026-12-10
python3 scripts/legal_deadlines.py --start 2026-12-10 --days 20 --kind working
```

起日不计，`nominal` 是按日、月或年推算的末日，遇休假顺延到法定最后一天 `due`，`act_by` 是不晚于原末日的最后工作日。优先用 `case_state.py deadline-rule` 入卷。建议办理日 `act_by` 和法定末日 `due` 分开提醒，未办妥的在末日上午再提醒。文书指定的具体日期原样保留。机关答复按 `due` 跟进。自定义期限用 `--kind natural|working|months|years --days 数量 --who owner|organ`，行政复议程序内的三、五、七、十日按工作日算，加 `--reconsideration`，起诉期单独计算。诉讼文书期满前交邮不算过期，保留凭证。核实具体起点和中断、中止、特殊期限。
- 再审用 `civil_retrial` 或 `admin_retrial`，一般从生效日算。执行用 `execution_application`，从最后履行期限届满日算，未规定则从生效日算。答辩、劳动非终局裁决起诉、诉前保全后起诉分别用 `defence`、`labor_award_suit`、`preservation_to_suit`，从收到副本、收到裁决、采取措施之日算。
- `state_compensation` 不含限制人身自由期间，合并请求另核。职工工伤认定 `work_injury` 从事故或职业病诊断鉴定日算。普通时效 `general_limitation` 从知道或应知受损及义务人算。
- `failure_to_act` 从机关收到申请日算，先取 `organ_performance` 届满日再算六个月，紧急或另有期限另核。复议决定用 `reconsideration_decision` 或 `reconsideration_simplified`，批准延期从原届满日用 `reconsideration_extension`。市场投诉用 `market_complaint_accept`。信访申请与机关答复分开，答复用 `petition_review_reply` 或 `petition_recheck_reply`。

### 金额计算

一律运行 `python3 scripts/legal_calc.py <命令> ... --json`，去掉 `--json` 看步骤。金额用元，利率填百分数。核对依据和假设，输入缺失先问，禁止自行估算。日期用 YYYY-MM-DD，区间均含起日、不含止日。

- `court-fee --type property --amount 120000`。类型还可选 labor、administrative、administrative-special（商标、专利、海事）、divorce（填分割财产总额）、personality（填赔偿额）。简易程序、调解结案或申请撤诉加 `--half`。用 `--jurisdiction 深圳` 指定地区，未核实当地标准时列全国区间。法院已通知实缴金额时优先传 `--notice-amount`，不再估算或减半。
- `preservation-fee`、`execution-fee`、`payment-order-fee` 用 `--amount`。仅前两种无财产金额时可省略。
- `interest --principal 10000 --from 2025-01-01 --to 2026-01-01 --rate 3.5`。浮动利率改用 `--lpr 1Y --multiple 1.5`（也可 5Y），默认 365 天，可用 `--day-basis 360`。合同成立日上限用 `private-lending-cap --date 2025-01-01`。缺官方 LPR 时停止。
- `delay-interest --principal 10000 --ordinary-interest 100 --from 2025-01-01 --to 2025-02-01 --payment 2025-01-15:5000`。本金不含一般利息，逐次追加还款，结果是未付加倍部分，核对停算期间、费用、一般利息及清偿顺序。
- `severance --from 2020-01-01 --to 2026-01-01 --wage 8000 --local-average 7000 --minimum-wage 2200`。给出月平均应得工资、当地上年职工月平均工资和最低工资。违法解除加 `--unlawful`。
- `double-wage --from 2025-01-01 --to 2026-01-01 --wage 8000`。从入职算至补签或离职，止日为首个不计日。正常工资已付时看差额，不足整月另填按实际工作日核定的 `--partial-wage`。
- 法条核对先查国家法律法规数据库，无同名结果再用浏览器查国家规章库。该库收录现行有效规章，仍应留意更新滞后和新旧版本。未核对的引用须查发布机关原文。

## 三、证据索引（`scripts/evidence_index.py`）

默认索引：`~/LegalCases/案件状态/证据索引/<case_id>.json`（`LEGAL_EVIDENCE_INDEX_DIR` 可覆盖）。

- 按 SHA-256 去重，不复制文件；记录原路径、大小、类型、复本标记。
- 支持 PDF/DOC/XLS/图片/音视频/压缩包/文本分类。
- 可选写入案件状态：

```bash
python3 scripts/evidence_index.py --case-id case-2026-001 --path 证据1.pdf --path 录音.m4a --record-case --protect
```

原则：原件只读；复本只做标记；索引里不写账号、验证码、Cookie；对外提交前仍走 `gate_check` 与打包。

## 四、标准工作循环

1. 来件 → `case_state create`（没有就建，有就追加事件）；
2. 证据 → `evidence_index --record-case`，先哈希/去重，再决定用哪份；
3. 期限由 `legal_deadlines` 计算。改期时替换同案原日期。取消开庭、未定新日期的延期或中止审理，停掉匹配的开庭和关联准备，只提醒一次。中止原因已消除、此前取消后恢复审理等历史说明不撤销新庭期。开庭、听证、询问、证据交换、庭前会议和调解等出席安排属于待办。未来安排未能提取且没有变动记录时，引用原句询问一次。庭前倒推先用来文中的庭期，否则用同案唯一待开庭日期，遇休息日建议提前办。同句多项要求按各自的时间拆分。只有月日时优先取文书年份，缺失时取签收年份。相对星期和月底优先按落款日理解，缺失时用签收日。随文送达的起诉状、上诉状副本按本件签收日和明示答辩期计算。退费和领取执行款不作缴费提醒。领取文书与同意电子送达为二选一时，只登记一项并说明选择。疑难来文可交模型复读，逐字核对原句、办理人和起算条件后才记期限。评价、广告和只涉及他人的抄件静默归档，保留明确要求委托人办理的部分。没有委托人事项的文书静默归档，调解书的履行和执行信息随卷保留。看不清原件或期限仍不明时，只问一次具体缺什么。
4. 下一步 → `case_state next`，顾问自己能做的写 `advisor`，需要委托人决策的写 `owner`；
5. 每日巡检 → `deadline_watch.py` 自动合并 `案件总台账.md` 与案件状态中的 `open` 期限，按红线阈值提醒；
6. 官方回执 → `case_state event` + 更新阶段/案号；
7. 结案/归档 → 更新 `stage=closed`，保留完整事件链，不删原件。

## 五、边界

- 状态文件是**私人案卷数据**，不进仓库、不进公开日志；测试只用临时目录。
- 期限引擎只做算术，不替人判断“起算日/送达日/中断中止”；起算点必须由顾问按证据确认，写入 `source`。
- 证据索引不是证据本身；对外提交仍以原件/打包件为准。
- 下一步动作可以自动生成，但涉及新主张/正式提交/资金/处分的，仍走 C 级随机 4 位数字确认。
