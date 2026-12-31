/**
 * Minimal external dead-man's switch for LegalAdvisorAssistant.
 *
 * - POST /ping (Authorization: Bearer <PING_TOKEN>) records last healthy heartbeat in KV.
 * - Cron Trigger (every 15 min) alerts Telegram once if silence exceeds MAX_SILENCE_MIN
 *   (default 45 min), repeats every REPEAT_ALERT_HOURS (default 6 h), and sends one
 *   recovery message when the next ping arrives.
 */

const STATE_KEY = "advisor_deadman_state";

async function sendTelegram(env, text) {
  const token = (env.TELEGRAM_BOT_TOKEN || "").trim();
  const chatId = (env.TELEGRAM_CHAT_ID || "").trim();
  if (!token || !chatId) return false;
  const resp = await fetch(`https://api.telegram.org/bot${token}/sendMessage`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ chat_id: chatId, text }),
  });
  return resp.ok;
}

function constantTimeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) {
    diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  }
  return diff === 0;
}

async function readState(env) {
  const raw = await env.WATCHDOG_KV.get(STATE_KEY);
  if (!raw) return { last_ping_ts: 0, alerted: false, outage_started_ts: 0, last_alert_ts: 0 };
  try {
    return JSON.parse(raw);
  } catch {
    return { last_ping_ts: 0, alerted: false, outage_started_ts: 0, last_alert_ts: 0 };
  }
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (request.method === "GET" && url.pathname === "/health") {
      const state = await readState(env);
      const now = Math.floor(Date.now() / 1000);
      const ageMin = state.last_ping_ts ? Math.round((now - state.last_ping_ts) / 60) : null;
      return Response.json({ ok: true, last_ping_age_min: ageMin, alerted: Boolean(state.alerted) });
    }

    if (request.method !== "POST" || url.pathname !== "/ping") {
      return new Response("Not Found", { status: 404 });
    }

    const expected = (env.PING_TOKEN || "").trim();
    const auth = request.headers.get("Authorization") || "";
    const provided = auth.startsWith("Bearer ") ? auth.slice(7).trim() : "";
    if (!expected || !constantTimeEqual(provided, expected)) {
      return new Response("Unauthorized", { status: 401 });
    }

    const now = Math.floor(Date.now() / 1000);
    let detail = "";
    try {
      const body = await request.json();
      detail = String(body?.detail || "").slice(0, 300);
    } catch {
      // Optional JSON body
    }

    const prev = await readState(env);
    const wasAlerted = Boolean(prev.alerted);
    const downMin = prev.outage_started_ts ? Math.max(1, Math.round((now - prev.outage_started_ts) / 60)) : 0;

    await env.WATCHDOG_KV.put(
      STATE_KEY,
      JSON.stringify({
        last_ping_ts: now,
        last_detail: detail,
        alerted: false,
        outage_started_ts: 0,
        last_alert_ts: 0,
      })
    );

    if (wasAlerted) {
      await sendTelegram(
        env,
        `✅ LegalAdvisorAssistant 外部死人开关恢复：已重新收到心跳（此前中断约 ${downMin} 分钟）。`
      );
    }

    return Response.json({ ok: true, recovered: wasAlerted });
  },

  async scheduled(_controller, env) {
    const now = Math.floor(Date.now() / 1000);
    const maxSilenceMin = Number(env.MAX_SILENCE_MIN || 45);
    const repeatHours = Number(env.REPEAT_ALERT_HOURS || 6);
    const state = await readState(env);

    if (!state.last_ping_ts) return; // Wait for first ping after initial deploy

    const ageMin = (now - state.last_ping_ts) / 60;
    if (ageMin <= maxSilenceMin) return;

    const outageStarted = state.outage_started_ts || now;
    const shouldRepeat =
      state.alerted &&
      repeatHours > 0 &&
      now - (state.last_alert_ts || 0) >= repeatHours * 3600;

    if (!state.alerted || shouldRepeat) {
      let sent = false;
      try {
        sent = await sendTelegram(
          env,
          `⚠️ LegalAdvisorAssistant 外部死人开关告警：距离上次主动心跳已过去 ${Math.round(ageMin)} 分钟（阈值 ${maxSilenceMin} 分钟）。\n` +
            "可能原因：宿主机断电、有线与 Wi-Fi 同时断网，或本地 watchdog 停止，请抽空核查。"
        );
      } catch {
        sent = false;
      }
      await env.WATCHDOG_KV.put(
        STATE_KEY,
        JSON.stringify({
          ...state,
          alerted: sent ? true : Boolean(state.alerted),
          outage_started_ts: outageStarted,
          last_alert_ts: sent ? now : state.last_alert_ts || 0,
        })
      );
    }
  },
};
