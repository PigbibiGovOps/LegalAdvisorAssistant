# 通用引擎切换与个人定制适配指南

`LegalAdvisorAssistant` 的开源核心仓库采用 **引擎无关（Runner-Agnostic）+ 零 Fork 个人覆盖层（Personal Overlay）** 架构：

- **不绑定单一 AI 客户端**：默认自动探测已安装的 Agent CLI，原生支持 `agy`、`claude`（Claude Code）、`codex`（OpenAI Codex CLI）、`gemini`（Gemini CLI）、`openai_compat`（零 CLI 纯 HTTP 接入 OpenAI / DeepSeek / 通义千问 / OpenRouter / vLLM / 本机 Ollama）以及 `custom`（安全参数数组模板）。
- **个人规则与开源代码彻底解耦**：所有个人称呼、管辖地区、常用站点、静默时段、私有技能与策略微调都存放在仓库外的个人配置目录（默认 `~/.config/legal-advisor/custom/`），上游仓库随时可 `git pull` 升级，不会产生任何代码冲突或隐私泄露。

---

## 一、快速选择 AI 执行引擎（不限 agy）

优先级从高到低：命令行 `--runner` > 环境变量 `ADVISOR_AGENT_RUNNER` > 个人配置 `profile.json` / `agent_runner.local.json` > 自动探测（`agy -> claude -> codex -> gemini -> openai_compat`）。

| Runner 类型 | 适用场景 | 启动示例 / 关键环境变量 |
| :--- | :--- | :--- |
| `agy` | Antigravity CLI（支持原生会话续接与可选 bwrap 沙箱） | `ADVISOR_AGENT_RUNNER=agy`（或省略自动探测） |
| `claude` | Claude Code CLI（支持 `--resume` 会话续接） | `python3 scripts/telegram_bot_bridge.py --runner claude --model claude-sonnet-4-5` |
| `codex` | OpenAI Codex CLI（支持 `exec --json` / `exec resume`） | `python3 scripts/telegram_bot_bridge.py --runner codex --model o4-mini` |
| `gemini` | Gemini CLI（支持 `--output-format json --resume`） | `python3 scripts/telegram_bot_bridge.py --runner gemini --model gemini-2.5-pro` |
| `openai_compat` | 零 CLI 纯 HTTP（OpenAI / DeepSeek / Qwen / OpenRouter / vLLM / Ollama） | `ADVISOR_AGENT_RUNNER=openai_compat OPENAI_BASE_URL=https://api.openai.com/v1 OPENAI_API_KEY=...` |
| `custom` | 自定义任何支持非交互调用的本地 CLI（禁止 `shell=True`） | 在 `agent_runner.local.json` 中填写 `runners.custom.argv_template` |

> **安全边界**：`openai_compat` 默认强制要求 `https://`，禁止在 URL 中内嵌用户名或密码；仅当你显式设置 `allow_insecure_localhost: true`（或 `ADVISOR_ALLOW_INSECURE_LOCALHOST=1`）时，才允许对 `http://127.0.0.1` / `http://localhost`（例如本机 Ollama / vLLM）发起连接。

检查当前生效引擎与离线健康状态：

```bash
python3 scripts/agent_runners.py --check
```

### 网页规划与验证码通道

- **网页操作规划**（`ai_page_helper`、`web_agent`、`page_lists` 等）默认在 `ADVISOR_AGENT_RUNNER` 为非 `agy` 时优先走配置的 `planner_runner`（如 `claude`/`codex`/`gemini`/`openai_compat`），为 `agy` 时保持原有的只读沙箱 `agy` 优先逻辑，并可按需回退到统一网关或直连 API。
- **独立环境变量**：可通过 `ADVISOR_PLANNER_RUNNER` 与 `ADVISOR_PLANNER_MODEL` 为网页规划指定更轻量的模型（例如 `openai_compat` + `gpt-4.1-mini`）。

---

## 二、零 Fork 个人适配定制层（Personal Overlay）

### 1. 一键初始化个人定制目录

```bash
python3 scripts/personal_profile.py --init --runner claude
```

默认会在 `~/.config/legal-advisor/custom/`（权限 `0700`，文件 `0600`）生成以下模板，也可以通过环境变量 `LEGAL_ADVISOR_PROFILE_DIR` 指向任意独立目录或你的私有配置仓库目录：

```text
~/.config/legal-advisor/custom/
├── profile.json              # 语言、时区、地区标签、免打扰时段、案件目录、默认 Runner
├── agent_runner.local.json   # （可选）单独覆盖引擎与模型参数
├── SOUL.local.md             # （可选）个人称呼、回复语气与篇幅偏好
├── AGENTS.local.md           # （可选）个人办案规则、常用管辖地区与优先级约定
├── TOOLS.local.md            # （可选）本机工具与私有目录补充说明
├── autonomy.local.json       # （可选）仅可收紧二级自动跟进范围/限额/截止日期
├── portal_logins.local.json  # （可选）追加你所在地区的政务平台登录规则
├── channels.local.json       # （可选）调整启用渠道与渠道元数据
├── skills/<name>/SKILL.md    # （可选）自动发现的个人扩展技能
└── playbooks/<name>.md       # （可选）自动发现的个人站点操作手册
```

### 2. 配置合并与校验

- `*.local.json` 自动与主仓库 `config/*.json` 深度合并（`deep_merge`）。
- 若要在基础列表上**追加**或**前置**条目而不覆盖原列表，可使用声明式指令：

```json
{
  "jurisdiction": {
    "region_tags": {
      "__append__": ["示例省", "示例市"]
    }
  }
}
```

- 随时查看合并后的脱敏配置并执行安全校验：

```bash
python3 scripts/personal_profile.py --show-profile
python3 scripts/personal_profile.py --validate
```

### 3. 不可被个人配置削弱的安全红线

无论你在 `*.local.json` 或 `*.local.md` 中如何定制，代码层始终硬性锁定以下不变量：

1. **禁止放宽授权边界或关闭四位确认码闸门**：`autonomy.local.json` 只能收紧基线 `autonomy.json` 已授权的范围，不得设置 `require_approval_store: false`、`bypass_approval_store`、`allow_tier1_auto` 等字段，不得移除基线 `hard_blocked_actions` / `tier1_forbidden_keywords`，也不得提高 `max_per_day`、延长 `trial_until`、提前 `petition_evening_after` 或新增未授权的渠道/动作/收件域名。
2. **禁止在 JSON 配置中写明文密钥**：`--validate` 会拦截任何明文 `token` / `secret` / `password` / `api_key` 字段，只允许通过 `*_env`（如 `"api_key_env": "OPENAI_API_KEY"`）引用环境变量名。
3. **禁止不安全站点来源**：`portal_logins.local.json` 新增站点必须为 `https://` 且不得使用裸顶级通配符（如 `https://*.gov.cn`）。
4. **受保护司法渠道强制审批**：`channels.local.json` 不得关闭法院、12309、12388 等一级渠道的审批要求。

---

## 三、与私有部署仓库配合使用

如果你像维护者一样采用 **公开核心库 + 私有运维/定制库** 双库模式：

1. 公开核心库保持零隐私、零地域写死、零厂商锁定。
2. 私有库或本机目录只需维护你的 `custom/` 目录（`profile.json`、`AGENTS.local.md`、`portal_logins.local.json`、`skills/`、`playbooks/`），通过 `LEGAL_ADVISOR_PROFILE_DIR=/path/to/your-private-overlay` 挂载即可无缝生效。
