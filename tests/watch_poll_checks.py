"""Regression checks for watcher polling and login reminders."""
import isolated_home  # noqa: F401
import os
from types import SimpleNamespace
from unittest import mock

import deadline_watch as dw


def check_auth_expiry(check):
    state, start = {}, 1800000000
    def poll(status, hours):
        dw._poll_result("petition", status, state, now_ts=start + hours * 3600)
        return dw.quiet.finish(None, state, [], None)
    first = poll("AUTH_REQUIRED", 0)
    warning, keyboard = poll("AUTH_REQUIRED", 48)
    late = poll("AUTH_REQUIRED", 160)
    poll("ok", 161)
    check("OPS-11c Expiry alerts only once after two days, then clears on recovery",
          first == late == (None, None) and "按钮登录" in warning and keyboard
          and "petition" not in state["auth_expired"] and not state["poll_failures"])


def _check_mixed_failures(check):
    state = {}
    results = []
    for day, status in enumerate(("error", "AUTH_REQUIRED", "error", "AUTH_REQUIRED", "ok", "error", "error", "error")):
        dw._poll_result("petition", status, state, now_ts=day * 86400)
        results.append(bool(dw.quiet.finish(None, state, [], None)[0]))
    check("WATCH-FLAP Auth and transport errors share one outage until recovery",
          results == [False, False, True, False, False, False, False, True])


def _check_poll_errors(check, channel, reader, notice, mode, clock):
    clean = {"ok": True, "cases": [], "filings": [], "deliveries": [], "notices": [], "petitions": []}
    reader.return_value = clean
    notice()
    reader.side_effect = OSError("poll unavailable")
    first = notice()
    reader.side_effect = None
    reader.return_value = {"ok": False, "status": "UNAVAILABLE"}
    second = notice()
    clock.return_value += 48 * 3600
    os.environ[mode] = "silent"
    muted = notice()
    os.environ[mode] = "jit"
    warning = notice()
    reader.return_value = clean
    notice()
    reader.return_value = {"ok": False}
    check("CEB-17 " + channel + " sustained failures warn after grace, reset on complete read",
          first is None and second is None and warning and "登录" not in warning and notice() is None)
    check("CEB-18 " + channel + " explicit silence preserves unsent gap", muted is None and warning)


def _check_channel(check, credentials, cursor, channel, fetch, method, login):
    cursor = cursor.with_name(channel + "-poll")
    reader = mock.Mock(return_value={"ok": False, "status": "AUTH_REQUIRED"})
    reauth = mock.Mock(return_value={"status": "AUTH_REQUIRED"})
    adapter = SimpleNamespace(**{method: reader, login: reauth})
    state = {}

    def notice(dry=False):
        args = {"adapter": adapter, "dry_run": dry}
        if channel == "womail":
            fetch(state, **args)
        else:
            fetch(cursor_file=cursor, notify_state=state, **args)
        return dw.quiet.finish(None, state, [], None)[0]

    mode = dw._CHANNEL_INFO[channel][2]
    with mock.patch.dict(os.environ, {"HOME": os.environ["HOME"]}, clear=True):
        never_configured = notice() is None and not state["auth_expired"]
    with mock.patch.dict(os.environ, dict(credentials, HOME=os.environ["HOME"]), clear=True), mock.patch.object(dw.time, "time") as clock:
        clock.return_value = 1000000
        os.environ[mode] = "weekly" if channel == "petition" else "jit"
        notice(dry=True)
        first = notice()
        suppressed = notice() is None
        clock.return_value += (24 if channel == "court_online" else 48) * 3600 - 1
        early = notice() is None
        clock.return_value += 1
        due = notice()
        clock.return_value += 96 * 3600
        check("CEB-16 " + channel + " configured outage has one delayed login request",
              never_configured and first is None and due and "按钮登录" in due and suppressed and early
              and notice() is None and reauth.called and reauth.call_args.kwargs["allow_human_fallback"] is False)
        _check_poll_errors(check, channel, reader, notice, mode, clock)


def _check_webmail_backoff(check):
    """A healthy inbox poll must not reset the Webmail login backoff (each login may send an SMS)."""
    mail = mock.Mock()
    mail.check_inbox_updates.return_value = {"ok": True, "bounces": [], "replies": []}
    mail._check_webmail_session.return_value = {"status": "AUTH_REQUIRED"}
    mail.authenticate_with_password.return_value = {"status": "AUTH_REQUIRED"}
    env = {"WOMAIL_USER": "demo", "WOMAIL_PWD": "demo"}
    state = {}
    with mock.patch.dict(os.environ, env):
        for _ in range(3):
            dw.fetch_womail_alerts(state, adapter=mail)
        failed_logins = mail.authenticate_with_password.call_count
        dw.fetch_womail_alerts(state, adapter=mail, dry_run=True)
        mail._check_webmail_session.return_value = {"status": "AUTH_OK"}
        dw.fetch_womail_alerts(state, adapter=mail)
    check(
        "WATCH-WEBMAIL 收件正常但网页登录失败时按退避重试，恢复后清零",
        failed_logins == 1 and mail.authenticate_with_password.call_count == 1
        and "womail_webmail" not in state["reauth_backoff"],
        f"logins={failed_logins} state={state}",
    )


def check_polling(check, tmp, cli, cli_ctx):
    _check_webmail_backoff(check)
    _check_mixed_failures(check)
    # Drive every channel through its real watcher entry point with synthetic poll responses.
    credentials = {k: "sample" for k in (
        "COURT_ONLINE_USER", "COURT_ONLINE_PWD", "GD_SSO_USER", "GD_SSO_PWD",
        "P12315_USER", "P12315_PWD", "WOMAIL_USER", "WOMAIL_PWD",
    )}
    cursor = tmp / "missing-cursor.json"
    for channel, fetch, method, login in (
        ("court_online", dw.fetch_court_alerts, "fetch_cases", "authenticate_with_password_and_telegram_captcha"),
        ("petition", dw.fetch_petition_alerts, "fetch_petitions", "authenticate_with_sms_or_telegram_captcha"),
        ("12315", dw.fetch_12315_alerts, "fetch_cases", "authenticate_with_password"),
        ("womail", dw.fetch_womail_alerts, "check_inbox_updates", "authenticate_with_password"),
    ):
        _check_channel(check, credentials, cursor, channel, fetch, method, login)

    # Neither a preview nor a keepalive is a delivered notification.
    ka_path = tmp / "keepalive.json"
    fake = SimpleNamespace(fetch_cases=lambda **kw: {"ok": False, "status": "AUTH_REQUIRED"})
    with mock.patch.dict(os.environ, {**credentials, "HOME": os.environ["HOME"], "DEADLINE_NOTIFY_STATE_FILE": str(ka_path),
                         "PROACTIVE_CONTEXT_FILE": str(cli_ctx)}, clear=True), \
         mock.patch.object(dw.ca, "CourtOnlineAdapter", return_value=fake), \
         mock.patch.object(dw, "fetch_petition_alerts", return_value=([], 0, None)), \
         mock.patch.object(dw, "run_daily_autonomous_planner"), mock.patch.object(dw, "send_telegram", return_value=True) as send:
        cli("--keepalive-only")
        before = ka_path.read_bytes()
        cli("--check-court", "--dry-run")
        unchanged = before == ka_path.read_bytes()
        cli("--check-court")
        check("CEB-19 Keepalive and preview do not consume a warning", unchanged and all("按钮登录" not in call.args[2] for call in send.call_args_list)
              and "court_online" in dw.load_notify_state(ka_path)["auth_expired"])
