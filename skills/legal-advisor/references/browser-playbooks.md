# 通用浏览器能力与站点自学（Playwright MCP）

> 目标：让顾问能访问**新的网站**、读取页面、预填表单、下载回执，并把一次成功的流程沉淀成可复用的站点 playbook。通用浏览器只负责“看、填、取证”，**最终提交/发送仍走现有 `ApprovalStore` + 编号文字确认**。

## 一、能力边界

**可以做（A/B 级）：**
- 打开新网站、读取页面结构/正文、截图、下载已公开或已登录可见的文书；
- 在登录态下预填表单、上传材料、选择选项、保存草稿；
- 查询页/进度页遇到**本人查询码的图形验证码**时，可用 `scripts/portal_query.py --preset <站点> --codes <码>` 发起查询；图形验证码默认发送小图由用户本人回码（仅在用户显式启用 opt-in OCR 配置后辅助识读）；
- 新站点遇到**图片/算式验证码**时，默认裁剪验证码小图发送由用户本人回码（若用户显式开启 `captcha_solver.enabled=true` 且配置了 OCR 后端，方可使用 `scripts/captcha_solver.py` 辅助读取，结果不写盘）；
- 为下一步起草/核对收集信息；
- 记录站点流程、字段、校验规则和失败点。

**不可以做（C/D 级）：**
- 用通用浏览器直接点击“提交/发送/确认/缴费/撤诉/和解”等最终按钮；
- 在页面里手输账号密码或支付信息（密码仍走受保护环境变量；**仅委托人主动回复的提交期一次性短信验证码，允许通过 `collect_portal_sms_otp` / `auth_challenge` 填入且用完即抹除，绝不落盘**）；
- 访问网银、支付、证券、医疗隐私等高风险站点；
- 把页面上的第三方个人信息、案件材料原文写进仓库或公开日志。

> 通用浏览器是“探索/预填工具”，不是“绕过审批的提交工具”。最终提交必须回到 `scripts/adapters/` + `ApprovalStore`，由委托人编号文字确认。

## 二、当前配置（自托管节点）

- MCP server：`playwright`（官方 `@playwright/mcp`，stdio，headless）。
- 浏览器：`~/.local/bin/chromium`；隔离模式下 `/tmp/mcp-browser` 仅本次启动有效，宿主登录资料不进入隔离环境；输出：`~/legal-advisor/outbound/mcp-browser`。
- 权限：`~/.gemini/antigravity-cli/settings.json` 的 `permissions.allow` 只列安全工具（navigate/snapshot/click/type/fill/upload/select/screenshot/pdf/tabs 等 21 个）；`browser_evaluate`、`browser_run_code_unsafe`、坐标鼠标/拖拽等已禁用，避免绕过页面提交拦截。
- 工具能力：`browser_navigate`、`browser_snapshot`、`browser_click`、`browser_type`、`browser_file_upload`、`browser_take_screenshot`、`browser_pdf_save` 等（以 MCP 实际暴露为准）。
- 提交防护：MCP 通过 `--init-script scripts/browser_submit_guard.js` 加载页面级拦截，命中“提交/发送/缴费/支付/删除”等标签的点击与表单提交会被阻止并写入 `window.__DSH_SUBMIT_BLOCKED__`。这是安全网，不是沙箱；最终提交仍必须走 adapter。
- 复现配置：`bash scripts/setup_playwright_mcp.sh`（幂等；写 MCP 配置 + `permissions.allow` 安全工具清单）。
- 验证：`agy -p "用 playwright 打开 https://example.com，只回复标题"` 返回 `Example Domain`；`browser_evaluate` 应被无头权限拒绝。

## 三、标准操作循环

1. **打开/确认站点**：`browser_navigate` 到入口；先读标题和 URL，确认不是钓鱼/镜像站。
2. **快照**：`browser_snapshot` 拿可访问性树（优先用 `role` + `name`，不要凭坐标/脆弱 CSS）。
3. **登录态**：跨次登录用宿主的 `advisor_ops.py web-login`，后续用同一渠道和站点的 `web-agent`；遇到图片验证码默认发 Telegram 由用户本人回码（仅在显式开启 `captcha_solver` 时辅助识读）；短信码走用户授权的 `sms_relay.py` 或 Telegram 回码；不在浏览器里手输密码。
4. **预填**：按字段语义填；上传只传已通过 `gate_check` 的材料；填完截图留证。
5. **校验**：逐项核对页面回显、文件名、金额/日期/主体；不把“页面看起来对”当成成功。
6. **停在提交前**：不点最终提交；有正式 adapter 的走 `ApprovalStore` 生成待批单；**若站点为免登录表单**：
   - 图片/算式验证码 + 可选短信码（如成都市网上信访）：准备时绑定含提交步骤的 spec，向委托人发确认卡。受控执行器后台预填上传，遇到图形码默认发送小图由用户本人回码（仅在显式启用 opt-in `captcha_solver` 时辅助识读），短信码走授权中继或 Telegram 回码，最后按确认提交并截回执；
   - 隔离模式用 `prepare-web` 出确认卡，扫码登录用 `login`；关闭隔离时，只有**滑块/人脸/扫码**（自动识码返回非图片验证码）才调用 `scripts/advisor_ops.py prefill-takeover --spec-json <file> --notify-telegram`：后台完成全量填表、附件上传与回显核验，再发一天内可用的操作按钮。委托人点开后才开启手机页面，操作完成后自动核对回执。
7. **提交后**：由 adapter 执行；核验回执/查询码；失败记 `SUBMISSION_UNKNOWN`，不盲目重试。

### prefill spec 最小模板（`prefill-submit`）

```json
{
  "portal_url": "https://example.gov.cn/form",
  "channel": "demo_portal",
  "display_name": "示例政务表单",
  "steps": [
    {"action": "wait", "ms": 800},
    {"action": "fill", "selector": "#title", "value": "标题"},
    {"action": "upload", "selector": "input[type=file]", "files": ["/abs/path/evidence.pdf"]}
  ],
  "captcha": {
    "image_selectors": ["img#captchaImg"],
    "input_selector": "#captchaInput",
    "refresh_selector": "#captchaImg",
    "confirm_selector": ".layui-layer-btn0",
    "kind": "alnum",
    "min_length": 4,
    "max_length": 4,
    "max_attempts": 2
  },
  "submit": {"submit_button_selector": "#submitBtn"},
  "sms_submit": {
    "send_button_selector": "#getCode",
    "code_input_selector": "#smsCode",
    "submit_button_selector": "#submitBtn",
    "sms_preset": "petition-sms"
  }
}
```

- 站点若要求“先访问入口页再进表单”（常见 WAF 门禁，直接深链会 400），在 `steps` 开头加同主机跳转：
  `{"action": "goto", "url": "https://<同主机入口页>"}`，再 `{"action": "goto", "url": "<表单页>"}`；跨主机跳转会被硬拦截。
- 隐藏样式的勾选框先 `{"action": "wait", "selector": "input[name='...']", "state": "attached"}` 再用 `check`（不可见时自动 force 勾选，仍只勾选协议框、不碰提交）。
- `submit` 用于纯图片码表单；`sms_submit` 用于短信码表单；两者都给时先过图片码、再点「获取验证码」收集短信码。
- 弹窗式图片码（点「获取验证码」后弹出 canvas + 输入框 + 确定）：`captcha.image_selectors` 填 canvas，`input_selector` 填弹窗输入框，`confirm_selector` 填「确定」按钮，填完自动点确定才会真正发短信。
- `captcha.image_selectors` 只放**图片/画布**元素；命中滑块/人脸/iframe 时函数会直接判为需人工，不会硬猜。
- 选择器优先用稳定 `id`/`name`，不要依赖坐标；图片码截图只截元素本身，不含账号信息。

## 四、通用视觉网页代理与真自学习闭环（`web_agent_runner.py` + `PORTAL_PLAYBOOKS.md`）

新网站、改版页面或未知子步骤弹窗（如法院「送达地址确认书 / 引入签章」）不再靠写死 CSS 选择器硬扛，统一走 **L0 已学快跑 → 异常原地切 L2 视觉闭环 → 跑通后自动蒸馏回写**：

- **一键调用**：`python3 scripts/advisor_ops.py web-agent --channel <ch> --url <url> --goal "<目标>" [--fields-json ...] [--uploads-json ...] [--replay] [--notify-telegram]`
  - 无 `--approval-id` 时，`ActionPolicyGate` 代码级硬锁在最终提交按钮前（返回 `PRE_SUBMIT_READY` + 预览截图），绝不越权提交；
  - 通用网站准备时绑定含提交步骤的 spec 或提供 `agent_goal`，由桥接器在委托人确认后启动提交并核验回执；
  - **高危红线永远停手问人**：缴费支付、通用浏览器裸点电子送达签收（电子送达代签收统一走 `advisor_ops.py sign-court-delivery` 归档算期必处理闭环）、撤诉放弃、删除注销、人脸核验即便已获普通提交授权，也绝不在通用网页代理中自动点击，而是保持浏览器原地挂起，通过 `AuthChallengeStore(kind="user_choice")` 发图到 Telegram 等委托人一句自然语言回复后原地续跑。
- **真自学习单一真相源**：
  - 结构化规则库：`~/.config/legal-advisor/portal_playbooks.json` → 自动渲染为 `~/legal-advisor/PORTAL_PLAYBOOKS.md`（由 `scripts/portal_playbooks.py` 维护，部署绝不覆盖）；
  - 系统**拒绝写入空洞的未知失败套话**；仅当视觉确认到真实弹窗规则、委托人确认了安全弹窗偏好或代理验证跑通完整流程后，才将可执行 `modal_actions` / `distilled_steps` 沉淀入库，下次直接 L0 零 token 命中；
  - 若单个新站点字段极长，可在 `~/LegalCases/案卷备忘/site-playbooks/<域名>.md` 补长笔记，并在 `PORTAL_PLAYBOOKS.md` 留一句摘要链接。
  - **严禁直接改写已部署的 `~/legal-advisor/scripts/` 运行文件**（会被 CI `rsync --delete` 覆盖）；playbook 严禁写入密码、短信码、Cookie 或当事人隐私。

## 五、失败与安全

- 页面结构变化：先截图 + 快照，报告“站点改版”，不连续盲试；
- 验证码/滑块/人脸：默认人机协同（图形验证码发小图人工回码，仅在显式启用 opt-in 识码时辅助；滑块/人脸/扫码均由用户本人完成或按需使用 `prefill-takeover` 预填后交接最后一步）；
- 提交结果不明：立即停手，记 `SUBMISSION_UNKNOWN`，核查“我的办件/已发送”，不重复提交；
- 发现页面要求上传身份证/隐私材料：先确认最小必要，能打码就打码，不能打码则转人工；
- 任何“提交/发送/缴费/确认”按钮，一律视为 C 级，必须编号文字确认。

## 六、与现有 adapter 的关系

- **高 stakes、重复、需要回执核验**的渠道（法院、信访、12345、12388/12389/12309）：继续用专用 adapter，稳定、可测试、可门禁。
- **新站点、低频、先探索**：用通用 MCP + playbook；成熟后再适配器化。
- 不要把通用浏览器当成“绕过 adapter 的快捷方式”；adapter 的价值是失败兜底、回执解析、防重复提交和单测。
