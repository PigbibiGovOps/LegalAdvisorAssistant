# LegalAdvisorAssistant

> **重要免责声明 / Legal Disclaimer**：
> 本项目仅为**开源法律工作流辅助、案卷整理与程序期限计算工具**，**不构成执业律师法律意见、不建立律师代理关系、亦不提供任何形式的执业法律服务**。
> 1. 所有由 AI 生成的文书草稿、法条检索结果、费用与期限测算仅供参考，**必须由使用者本人核实原文、事实与现行法规并自行承担法律后果**；
> 2. 本开源版**默认关闭所有无人值守自动提交与自动过码功能**（`config/autonomy.example.json` 中 `enabled: false`、`config/channels.json` 中 `captcha_solver.enabled: false` 与 `slider_solver.enabled: false`），所有对外提交均须使用者本人审核全文与预览截图，并回复一次性 4 位数字确认码后方可放行；
> 3. 请勿在本仓库或任何公开分支提交真实姓名、身份证号、手机号、住址、真实法院案号、工单编号、凭据、Cookie 或真实案卷材料。

基于 **可插拔 Agent/LLM 运行时（`agy` / `claude` / `codex` / `gemini` / 任意 OpenAI 兼容 API / 自定义 CLI）+ Telegram 单窗口对话 + 代码层提交前硬确认闸门 + 零 Fork 个人定制覆盖层** 的开源个人法律工作流与案卷协作框架。

## 核心能力与安全架构

- **多后端可插拔运行时（不绑定 `agy`，`scripts/agent_runners.py` + `scripts/telegram_bot_bridge.py`）**：默认自动检测并支持 Antigravity CLI (`agy`)、Claude Code (`claude`)、Codex CLI (`codex`)、Gemini CLI (`gemini`)、零 CLI 的 OpenAI 兼容 HTTP API（OpenAI / DeepSeek / Qwen / OpenRouter / vLLM / Ollama），以及安全参数数组模板 `custom`（永不调用 `shell=True`）。
- **零 Fork 个人适配定制层（`scripts/personal_profile.py` + [docs/customization.md](docs/customization.md)）**：将个人沟通风格（`SOUL.local.md`）、办案习惯（`AGENTS.local.md`）、常用管辖地区与运行偏好（`profile.json`）、本地站点/渠道扩展（`*.local.json`）以及私有 `skills/` / `playbooks/` 存放在 `~/.config/legal-advisor/custom/`，与开源上游仓库彻底解耦；代码层强制锁定 Tier-1 红线与四位确认码闸门，绝不允许个人配置放宽安全底线。
- **单一统一技能 × 四轨隔离（`skills/legal-advisor`）**：将司法诉讼/复议排版、行政查处固证、行政监督与非诉协调、以及人工把关提交流程整合为统一技能，所有渠道约束外置在声明式配置 `config/channels.json`。
- **零凭据注入沙箱与受控代理（`agent_broker.py` + `broker_policy.py` + `trusted_files.py`）**：可选 `bubblewrap` 隔离模式，运行态模型无法直接读取账号密码与 Token，只能通过受控代理执行白名单只读检查或准备待确认草稿。
- **代码层提交前 4 位确认码闸门（`approval_store.py` + `gate_check.py` + `browser_submit_guard.js`）**：
  - 所有预填与打包动作在提交前必过 `gate_check.py`（检查空页、孤行落款、Markdown 残留、附件体积与格式红线）；
  - 物理停在最终提交/发送按钮前，推送完整正文、附件清单与预览截图，须使用者回复一次性 **随机 4 位数字确认码** 且代码层核验 `payload_hash` 一致后才放行；
  - 通用 Playwright 浏览器注入 `browser_submit_guard.js` 防止误点最终提交/发送/支付/删除按钮；回执不明一律锁定 `SUBMISSION_UNKNOWN` 防重提。
- **确定性法条核验、法定算期与原件保护**：
  - `law_check.py` 联网核对国家法律法规数据库现行条文，降低 AI 幻觉；
  - `legal_deadlines.py` 结合 `config/legal_calendar.json` 精确计算自然日/工作日与节假日顺延；
  - `legal_calc.py` 按国务院《诉讼费用交纳办法》测算诉讼费区间；
  - `evidence_index.py` 与 `evidence_guard.py` 按 SHA-256 去重分类并对证据原件施以 `0444` 只读保护；
  - `build_pleading.py` / `enhance_scan_pdf.py` / `build_print_bundle.py` 支持要素式/传统式双格式法律文书排版、手机实拍去阴影保红章转 A4 PDF 及双面防串页打印包。
- **多渠道适配与通用视觉代理（默认人工接力）**：内置邮箱（IMAP/SMTP 与 Webmail）、法院在线服务、网上信访、全国 12315、政务公开、12345 热线及通用网页代理 `web_portal`（`web_agent_runner.py` 视觉+DOM 闭环与 L0 自学习回放）。图形/算式验证码与滑块验证在开源默认配置下均交由使用者本人通过 Telegram 人工接力完成，仅在使用者显式启用配置与受保护 API 后才走自动辅助。
- **单窗口连续记忆与静音巡检**：支持 `MEMORY.md` / `MEMORY_COMPACT.md` 增量偏好与记忆压缩；支持无事静音的法定红线巡检与服务健康心跳监控。

## 快速开始与环境配置

1. 安装 Python 3.11+ 及可选依赖：
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   pip install -e ".[all]"
   ```
2. 按需在受保护的本机 `chmod 600` 环境文件（如 `~/.config/legal-advisor/bot.env`）中配置所需变量（切勿提交至 Git）：

| 环境变量（均通过本机受保护 env 或私有部署 Secrets 注入） | 用途 |
| :--- | :--- |
| `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` | Telegram 机器人 Token 与本人专属白名单 Chat ID |
| `RCLONE_GDRIVE_TOKEN` / `RCLONE_DROPBOX_TOKEN` | 可选：云盘同步 `rclone` 凭据（同步案卷目录） |
| `WOMAIL_SMTP_USER` / `WOMAIL_SMTP_AUTH_CODE` / `WOMAIL_USER` / `WOMAIL_PWD` | 可选：邮箱 SMTP/IMAP 或 Webmail 凭据 |
| `COURT_ONLINE_USER` / `COURT_ONLINE_PWD` | 可选：人民法院在线服务账号凭据 |
| `P12315_USER` / `P12315_PWD` / `P12315_PORTAL_URL` | 可选：12315 平台账号凭据与入口 URL |
| `P12309_USER` / `P12309_PWD` / `P12309_PHONE` | 可选：12309 平台账号凭据 |
| `GD_SSO_USER` / `GD_SSO_PWD` / `PETITION_USER` / `PETITION_PWD` / `PETITION_PORTAL_URL` | 可选：省级统一认证或网上信访账号凭据与自定义入口 |
| `AI_GATEWAY_URL` / `AI_GATEWAY_TOKEN` / `GEMINI_API_KEY` | 可选：OpenAI 兼容 AI Gateway 或 Gemini API 密钥 |
| `PUSHPLUS_RELAY_INBOX_URL` / `PUSHPLUS_RELAY_INBOX_TOKEN` / `SMS_SILENT_INTERCEPT` | 可选：受保护短信转发收件箱（默认关闭静默拦截） |
| `CAPTCHA_AUTO_SOLVE` / `SLIDER_AUTO_SOLVE` / `MODAL_VISION_RESOLVE` | 可选：人机验证与弹窗辅助开关（默认在 `config/channels.json` 关闭自动过码） |
| `WATCHDOG_DEADMAN_URL` / `WATCHDOG_DEADMAN_TOKEN` | 可选：外部死人开关失联心跳上报 |
| `ADVISOR_AGENT_RUNNER` / `ADVISOR_PLANNER_RUNNER` | 可选：切换底层运行时（`auto`/`agy`/`claude`/`codex`/`gemini`/`openai_compat`/`custom`）与只读规划器 |
| `OPENAI_BASE_URL` / `OPENAI_API_KEY` / `OPENAI_MODEL` | 可选：`openai_compat` 零 CLI 模式的 OpenAI 兼容接口地址、密钥与模型 |
| `LEGAL_ADVISOR_PROFILE_DIR` | 可选：自定义本机个人定制目录（默认 `~/.config/legal-advisor/custom`） |
| `ADVISOR_MODEL` | 可选：固定底层推理模型名称 |

> 个人定制快速初始化：`python3 scripts/personal_profile.py --init --runner auto`（支持 `--validate` / `--show-profile`），运行时自检：`python3 scripts/agent_runners.py --check`，通用启动入口：`python3 scripts/telegram_bot_bridge.py --runner <type>`。详见 [docs/customization.md](docs/customization.md)。

## 统一测试与全仓零隐私审计

```bash
# 一键运行核心回归与门禁测试
for t in \
  tests/test_gates.py \
  tests/test_watchdog.py \
  tests/test_model_selector.py \
  tests/test_bridge.py \
  tests/test_captcha_solver.py \
  tests/test_slider_solver.py \
  tests/test_autonomy_policy.py \
  tests/test_case_ops.py \
  tests/test_case_event_bus.py \
  tests/test_governance_constraints.py \
  tests/test_identity_mode.py \
  tests/test_12345_identity_cases.py \
  tests/test_pdf_img_convert.py \
  tests/test_auth_flows.py \
  tests/test_web_agent.py \
  tests/test_workflow_ops.py \
  tests/test_personal_profile.py \
  tests/test_agent_runners.py \
  tests/test_static_ast.py; do
  python3 "$t" || exit 1
done

# 扫描件高清转 A4 PDF 专项测试（依赖 pymupdf / pillow / numpy）
python3 tests/test_enhance_scan_pdf.py

# 全仓库零隐私 / 脱敏门禁审计（覆盖全部受跟踪文件，含 tests/ 与 docs/）
python3 scripts/gate_check.py --channel skill-audit --skill-dir .
```

## 开源许可与安全政策

- 许可证：[LICENSE](LICENSE)
- 安全策略与沙箱隔离说明：[SECURITY.md](SECURITY.md)
- 贡献指南：[CONTRIBUTING.md](CONTRIBUTING.md)
