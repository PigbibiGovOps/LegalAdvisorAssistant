# 平台功能矩阵与「动作级闭环」说明

覆盖 12309 中国检察网、网上信访、人民法院在线服务以及任意新/改版政务与商业站点（`web_portal`）。原则：**每个站点功能都登记为动作（action），动作 = 风险等级 + 视觉代理/预填 spec + 审批要求**；优先用 `plan-web-form` + 通用视觉代理 `web-agent`（`scripts/web_agent_runner.py` 视觉+DOM 闭环、原地问人续跑与 L0 自学习回放）免手写选择器适配新站，稳定后自动沉淀为 L0 轨迹或确定性 spec，统一走 `prepare-web → 随机 4 位码 → web-agent / prefill-submit` 闭环。

## 一、动作矩阵（`config/portal_capabilities.json`）

| 平台 | 动作 | 风险 | 审批 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| 12309 | `submit_supervision` 控告/申诉/检察监督 | C | 是 | 主材料包 + 540 字简介 |
| 12309 | `query_progress` 程序性信息/进度 | A | 否 | 只读 |
| 12309 | `supplement_material` 补充材料 | C | 是 | 补正/追加证据 |
| 12309 | `download_document` 文书下载 | A | 否 | 只读 |
| 信访 | `submit` 提交 | C | 是 | 每日 1 件配额 |
| 信访 | `query_progress` 查询进度/答复 | A | 否 | 查询码 + 图形码（默认人工回码，可选 opt-in OCR） |
| 信访 | `evaluate` 评价 | B | 否 | 满意/基本满意/不满意 |
| 信访 | `review` 复查申请 | C | 是 | 收到答复 30 日内 |
| 信访 | `recheck` 复核申请 | C | 是 | 收到复查答复 30 日内 |
| 信访 | `withdraw` 撤回 | D | 是 | **禁止自动化**（不可逆处分） |
| 法院 | `file_first_instance` 一审立案 | C | 是 | 起诉状+证据+身份 |
| 法院 | `file_appeal` 上诉 | C | 是 | 上诉状+一审裁判 |
| 法院 | `file_execution` 执行立案 | C | 是 | 执行申请书+生效证明 |
| 法院 | `file_preservation` 保全 | C | 是 | 保全申请+担保 |
| 法院 | `query_cases` 我的案件/进度 | A | 否 | 只读 |
| 法院 | `sign_delivery` 电子送达签收 | C | 是 | 签收后起算期限 |
| 法院 | `supplement_material` 补正/补充 | C | 是 | 按法官要求 |
| 法院 | `pay_fee` 交费 | D | 是 | **禁止自动化**（资金） |

## 二、怎么把一个动作做成闭环

1. **首选零硬编码路径（新站/改版站）**：先用 `advisor_ops.py plan-web-form` 自动语义扫描页面生成草案，或直接通过 `web_portal` + `agent_goal` 驱动 `web_agent_runner.py`（SoM 视觉+DOM 闭环，遇未知弹窗原地发图问人并自动续跑）；首次成功后自动蒸馏为 L0 轨迹，后续同站直接零 Token 回放（漂移时无缝切回 L2 视觉接管）。
2. **确定性 L0 模板路径（高频固定站点）**：可从 `docs/spec-templates/<action>.example.json` 复制并填实 `steps`、`captcha`、`submit`、`receipt_keywords`。
3. 只读动作：直接用 `portal_query.py` 或 `advisor_ops.py check-cases` 跑一遍，结果入台账。
4. 提交类动作：`prepare-web --channel <ch> --payload-json ... [--spec-json ...] --notify-telegram` → 委托人直接回复随机 4 位数字 → `prefill-submit` 或 `web-agent --approval-id ...`。
5. 首次成功后把字段/弹窗/回执特征与轨迹写入 `PORTAL_PLAYBOOKS`；连续 3 次稳定后再按需固化为专用 adapter。

## 三、硬边界（不随需求放宽）

- **交费、撤诉/撤回、和解、注销账号**：D 级，永不自动点击；只能委托人本人在页面完成。
- **人脸、滑块、扫码**：默认全部由用户本人完成（扫码发 Telegram 二维码、人脸走手机端、滑块默认人工交接，仅在用户显式启用 opt-in 策略时辅助处理）；绝不绕过他人验证。
- 任何提交动作都必须过 `ApprovalStore` 与重复提交拦截；法院/信访/12309 均为 C 级。

## 四、当前状态

- 12309：材料包已定稿；`submit_supervision` 的 spec 仍为模板，需首次按真实表单填一遍。
- 信访：广东/四川/成都已闭环；其他省份按 `references/petition-portals.md` 配置后即可复用。
- 法院：登录/查案/送达已闭环；立案/上诉/执行/保全/签收/补正为「spec 就绪、待逐项填实」。
