"""Exercise the installed bridge, replacing only its external peers."""
import datetime as dt
import json
import os
from pathlib import Path
import time
from unittest.mock import Mock, patch


def expand(value):
    return value[0] * value[1] if isinstance(value, list) else value


class Conversation:
    def __init__(self, row):
        self.row = row
        self.sent = []
        self.inputs = [row["ask"]]
        self.answers = [expand(row[k]) for k in ("agent", "next") if k in row]
        self.during = row.get("during")
        self.logins = []
        self.commits = []
        self.code = ""

    def prepare(self):
        import approval_store
        self.store = approval_store.ApprovalStore()
        card = self.store.create(channel="womail", target_label="示例站", summary="青禾材料",
                                 payload={}, gate_report={"passed": True})
        self.code = card["confirm_code"]
        self.answers[0] = self.answers[0].replace("{id}", card["approval_id"])
        self.inputs.extend(["8642" if self.code != "8642" else "8643", self.code])

    def commit(self, aid, *args, **kw):
        self.commits.append(self.current)
        self.store.mark_submitted(aid, {})
        return {"ok": True}

    def poll(self, token, offset, wait, **kw):
        if wait:
            if not self.inputs:
                raise KeyboardInterrupt
            self.current = text = self.inputs.pop(0)
        elif self.running and self.during:
            text, self.during = self.during, None
        else:
            return []
        return [dict(update_id=max(offset or 0, 1), message=dict(chat={"id": 1}, text=text))]

    def agent(self, cmd, *args, interrupt_check_fn=None, **kw):
        import telegram_agy_bridge as bridge
        self.running = True
        interrupted = interrupt_check_fn and interrupt_check_fn()
        self.running = False
        result = self.answers.pop(0)
        if interrupted:
            return bridge.INTERRUPTED_RC, "", ""
        return 0, json.dumps({"response": result + "\n[PLAN] []"}), ""

    def login(self, cmd, env, execute, reply, challenges):
        self.logins.append(self.row["login"] if self.row["login"] in cmd else "unexpected")
        reply.start(cmd, env, lambda *_: (0, '{"status":"AUTH_OK"}', ""), challenges)

    def send(self, token, chat, text, **kw):
        self.sent.append(text.replace(self.code, "{code}") if self.code else text)
        return {"ok": True}

    def run(self):
        import telegram_agy_bridge as bridge
        self.running = False
        if self.row.get("approval"):
            self.prepare()
        env = dict(TELEGRAM_BOT_TOKEN="synthetic", TELEGRAM_CHAT_ID="1",
                   BRIDGE_DEBOUNCE_SECONDS="0", PARALLEL_WORKERS="off")
        peers = dict(tg_poll_updates=self.poll, _run_with_keepalive=self.agent,
                     tg_set_my_commands=Mock(), tg_call=Mock(), tg_send_text=self.send,
                     tg_send_text_id=self.send, _has_running_login_subprocess=lambda: False,
                     _execute_login=self.login, _run_commit_via_ops=self.commit)
        with patch.dict(os.environ, **env), patch.multiple(bridge, **peers), \
                patch.object(bridge.followup_runner, "start"), patch.object(bridge.signal, "signal"), \
                patch.object(time, "sleep", side_effect=RuntimeError("loop error")):
            if bridge.main() or bridge._post_login_resume_path().exists():
                raise ValueError("bridge")
        if self.inputs or self.during or self.answers or self.commits != ([self.code] if self.code else []):
            raise ValueError("turn")
        if self.logins != ([self.row["login"]] if self.row.get("login") else []):
            raise ValueError("login")
        return self.sent


def followup(row):
    import followup_store as store
    import followup_runner as runner
    now = int(time.time())
    with store.transaction() as data:
        record = store.add(data, kind="work", goal=row["followup"], at=now+300, now=now)
        record.update(pending_notices=[], announced_revision=1, status="done", result=row["result"])
        store.touch(record, now, announce=True)
    sent = []
    runner.Runner(None, lambda text, markup: sent.append(text), None, {}, lambda: True).tick()
    return sent


def replay(row):
    if "followup" in row:
        return followup(row)
    if "scan" in row:
        from deploy_trial import scan
        ledger = Path.home() / "LegalCases/案件总台账.md"
        ledger.parent.mkdir(exist_ok=True)
        ledger.write_text("\n".join(row["scan"]))
        import case_state
        import deadline_watch
        cases = case_state.CaseStateStore()
        key = "sample" + str(len(cases.list()))
        cases.create(case_id=key, title="青禾材料")
        for name in row.get("checks", []):
            cases.add_deadline(key, name=name, date="2026-12-25")
        if row.get("duty"):
            cases.add_deadline(key, name=row["duty"], date="2026-12-27")
        clock = Mock(wraps=dt, date=dt.date, timedelta=dt.timedelta)
        clock.datetime.now.return_value = dt.datetime(2026, 12, 27, 17, 30)
        with patch.object(deadline_watch, "dt", clock):
            return scan(row.get("incomplete", ()))["messages"]
    return Conversation(row).run()
