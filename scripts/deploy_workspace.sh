#!/usr/bin/env bash
set -euo pipefail

# Deploy version-controlled advisor workspace, single-source scripts, declarative config,
# unified legal-advisor skill, and systemd units onto the target host.
umask 077
repo="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
scripts=(
  deploy_settings.py \
  deploy_guard.py \
  deploy_files.py \
  deploy_probe.py \
  deploy_trial.py \
  deploy_replay.py \
  deploy_replay.jsonl \
  deploy_health.py \
  deploy_host.sh \
  rollout_limit.py \
  agent_launcher.py \
  personal_profile.py \
  agent_runners.py \
  telegram_bot_bridge.py \
  sandbox_browser.py \
  sandbox_gemini.py \
  sandbox_health.py \
  sandbox_check.py \
  sandbox_transcript.py \
  sandbox_mode.sh \
  broker_evidence.py \
  broker_client.py \
  broker_policy.py \
  broker_files.py \
  broker_jobs.py \
  approval_reconciliation.py \
  broker_notice.py \
  agent_broker.py \
  io_utils.py \
  owner_intents.py \
  owner_controls.py \
  telegram_targets.py \
  document_pages.py \
  record_answers.py \
  phone_messages.py \
  telegram_inbox.py \
  followup_login.py \
  tg_client.py \
  telegram_agy_bridge.py \
  waiting_requests.py \
  answer_promises.py \
  second_look.py \
  conversation_memory.py \
  memory_reconciler.py \
  autonomous_reply_handler.py \
  site_credentials.py \
  route_discovery.py \
  followup.py \
  followup_controls.py \
  daily_review.py \
  originals.py \
  restore_check.py \
  model_choice.py \
  host_health.py \
  state_backup.py \
  followup_runner.py \
  followup_schedule.py \
  followup_store.py \
  parallel_results.py \
  parallel_worker_pool.py \
  rclone_confined.py \
  sync_dropbox.sh \
  select_best_model.py \
  watchdog_check.py \
  lead_12315_router.py \
  gh_auth_cli.py \
  portal_playbooks.py \
  portal_packet_observer.py \
  petition_queue.py \
  intake_official_doc.py \
  sync_ledger_to_case_state.py \
  wait_bridge_idle.py \
  form_review.py \
  pleading_model.py \
  proof_package.py \
  proof_pages.py \
  proof_review.py \
  gate_check.py \
  law_source.py \
  law_rules.py \
  law_word.py \
  law_citations.py \
  law_check.py \
  approval_law.py \
  pack_evidence.py \
  enhance_scan_pdf.py \
  pdf_img_convert.py \
  build_print_bundle.py \
  build_pleading.py \
  approval_dispatch.py \
  approval_files.py \
  business_content.py \
  login_controls.py \
  login_observation.py \
  login_loop.py \
  login_feedback.py \
  login_forms.py \
  login_permissions.py \
  login_sms.py \
  submission_index.py \
  watch_matching.py \
  private_trace.py \
  scan_worker.py \
  portal_lists.py \
  consumer_lists.py \
  page_lists.py \
  chat_activity.py \
  chat_login.py \
  login_router.py \
  turn_guard.py \
  quiet_messages.py \
  ux_guards.py \
  court_sms.py \
  muse_portal_reader.py \
  matter_records.py \
  matter_plan.py \
  matter_letters.py \
  matter_autonomy.py \
  matter_conversation.py \
  matter_checks.py \
  owner_outcomes.py \
  watch_progress.py \
  login_sites.py \
  channel_login.py \
  quick_login.py \
  petition_relogin.py \
  trusted_files.py \
  trusted_runtime.py \
  approval_store.py \
  approval_cards.py \
  approval_codes.py \
  approval_delivery.py \
  approval_units.py \
  approval_web_payload.py \
  petition_form_fields.py \
  autonomy_submission.py \
  autonomy_tier2_rules.py \
  auth_challenge.py \
  autonomy_policy.py \
  case_state.py \
  case_watch_updates.py \
  case_search_index.py \
  event_dates.py \
  performance_duties.py \
  legal_deadlines.py \
  legal_calc.py \
  legal_lpr.py \
  evidence_index.py \
  browser_submit_guard.js \
  setup_playwright_mcp.sh \
  evidence_guard.py \
  ai_service_client.py \
  captcha_solver.py \
  slider_solver.py \
  modal_resolver.py \
  petition_receipts.py \
  submission_content.py \
  submission_evidence.py \
  submission_audit.py \
  submission_review.py \
  web_agent_images.py \
  web_agent_submission.py \
  web_agent_submit_policy.py \
  form_answers.py \
  form_binding.py \
  form_calendar.py \
  form_controls.py \
  form_feedback.py \
  form_picture.py \
  form_job.py \
  web_agent_targets.py \
  web_agent_runner.py \
  ai_page_helper.py \
  ai_inbox_triage.py \
  portal_query.py \
  portal_capabilities.py \
  case_event_bus.py \
  case_event_matching.py \
  takeover.html \
  takeover_http.py \
  takeover_live.py \
  takeover_jobs.py \
  takeover_chat.py \
  portal_takeover.py \
  portal_login.py \
  portal_sms_helpers.py \
  portal_smoke_check.py \
  sms_relay.py \
  sms_backlog.py \
  sms_daily_advisor.py \
  sms_realtime_subscriber.py \
  session_manager.py \
  channel_adapters.py \
  ops_output.py \
  advisor_ops.py \
  watch_notices.py \
  watch_polling.py \
  petition_window.py \
  petition_closures.py \
  court_feeds.py \
  court_lists.py \
  court_news.py \
  notice_voice.py \
  received_files.py \
  court_service.py \
  mail_cursor.py \
  watch_state.py \
  deadline_watch.py
)
run_with_timeout() {
  if command -v timeout >/dev/null 2>&1; then
    exec timeout --kill-after=2 428 "$@"
  elif command -v gtimeout >/dev/null 2>&1; then
    exec gtimeout --kill-after=2 428 "$@"
  else
    exec "$@"
  fi
}

mode="${1:---deploy}"
if [[ "$mode" != --rollback ]] && [[ -f "$HOME/.config/legal-advisor/bot.env" ]] &&
  awk '/^[[:space:]]*DEPLOY_GUARD[[:space:]]*=/ {
    sub(/^[^=]*=[[:space:]]*/, ""); sub(/[[:space:]]*$/, ""); value=$0
  } END {exit !(value=="off" || value=="\"off\"" || value=="\047off\047")}' "$HOME/.config/legal-advisor/bot.env"; then
  echo "DEPLOY_GUARD=off, plain copy and restart"
  run_with_timeout bash "$repo/scripts/deploy_plain.sh" "$mode" "${scripts[@]}"
fi
echo "guarded deployment"
run_with_timeout python3 -I -B "$repo/scripts/deploy_guard.py" "$mode" "${scripts[@]}"
