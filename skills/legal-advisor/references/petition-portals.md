# 网上信访「按省通用化」配置与接入指南

> 目标：新增任何一个省/市/区级网上信访平台，只改配置与预填 spec，不改代码；广东全省、四川/成都、国家局已内置。

## 一、解析规则（`config/channels.json` → `petition_portals`）

每个入口字段：

```json
"hunan": {
  "level": "province",
  "display_name": "湖南省网上信访",
  "portal_url": "https://<官方入口>",
  "session_group": "petition_hunan",
  "sms_preset": "hunan-sms",
  "aliases": ["湖南", "长沙", "湘"]
}
```

- `region` / `target_organ` 命中 `aliases` 或 key 即直达该入口；区县可用 6 位行政区划码（广东已内置，其他省可加 `province_districts` 映射）。
- 未命中且未设 `PETITION_PORTAL_URL` 时，**会回落到国家信访局**——新增省份后务必用 `advisor_ops.py check-portal --region <省>` 验证，避免投错入口。
- 登录方式按平台实际情况选：免登录、账密+图形码、手机短信、扫码（扫码走二维码发 Telegram 的既有流程）。

## 二、接入一个新省份（4 步）

1. **加入口**：在 `config/channels.json` 的 `petition_portals` 增加上述条目（别名至少覆盖省名、省会、常用简称）。
2. **验证解析**：`python3 scripts/advisor_ops.py check-portal --region 湖南 --level province`。
3. **写预填 spec**：复制 `docs/spec-templates/petition_generic.example.json`，用 Playwright MCP 实际打开表单，把选择器/附件槽/回执关键词填实（字段用 `role`/`name` 稳定选择器，不用坐标）。
4. **走审批+提交**：
   ```bash
   python3 scripts/advisor_ops.py prepare-web --channel petition --payload-json <payload>.json \
     --spec-json <spec>.json --notify-telegram
   ```
   委托人核对卡片并回复四位码，提交由受控执行器完成。全程受 `ApprovalStore` 与重复提交拦截保护；验证码默认发 Telegram 由本人回码（仅在显式开启 opt-in 识码配置时辅助识读）。

## 三、注意

- 省级入口优先于市级（减少转办），只有确需属地办理时才用市/区直达。
- 每个新平台首次成功后，把字段规则写入 `PORTAL_PLAYBOOKS.md`（可用 `portal_playbooks.record_portal_learning`）。
- 12309、法院在线立案同样走“spec + prepare-web + prefill-submit”，模板见 `docs/spec-templates/`。
