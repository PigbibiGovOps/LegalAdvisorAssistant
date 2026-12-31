"""Trusted-side regressions through the deployed login, delivery and approval APIs."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, nullcontext, redirect_stdout
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import advisor_ops as ops
import approval_store as aps
import case_search_index as indexer
import channel_adapters as ca
from parallel_worker_pool import ParallelWorkerPool
import portal_login as login
import session_manager as sm
import telegram_agy_bridge as bridge


def adaptive(tmp, entry, landed, *, flags=(), change_after="", channel="womail"):
    fills, messages = [], []
    page = MagicMock()
    page.inner_text.return_value = ""
    page.goto.side_effect = lambda *a, **kw: setattr(page, "url", landed)
    page.locator.return_value.first.count.return_value = 0
    context = MagicMock(pages=[page])
    browser = MagicMock()
    browser.chromium.launch_persistent_context.return_value = context
    mgr = MagicMock()
    mgr.profile_lock.side_effect = lambda key: nullcontext(tmp / key)

    def locate(*args, **kwargs):
        loc = MagicMock()
        def fill(value, **kwargs):
            fills.append(value)
            if change_after:
                page.url = change_after
        loc.fill.side_effect = fill
        loc.element_handle.return_value = loc
        loc.owner_frame.return_value = page
        return loc, {}

    api = SimpleNamespace(sync_playwright=lambda: nullcontext(browser))
    env = {"WOMAIL_USER": "mail-user", "WOMAIL_PWD": "mail-password", "GD_SSO_USER": "sso-user",
           "GD_SSO_PWD": "sso-password", "OTHER": "unrelated"}
    with ExitStack() as stack:
        stack.enter_context(patch.dict(sys.modules, {"playwright.sync_api": api}))
        stack.enter_context(patch.object(sm, "resolve_chromium_bin", return_value="chromium"))
        stack.enter_context(patch.object(login.aph, "inspect_login_page_with_ai", return_value={}))
        stack.enter_context(patch.object(login.aph, "smart_locate", side_effect=locate))
        stack.enter_context(patch.object(login, "_is_generic_logged_in", return_value=True))
        login.smart_login_url(channel, entry, user_env=flags, session_mgr=mgr, env=env, mode="password",
                              allow_human_fallback=False, notify_text_fn=messages.append)
    return fills, mgr.profile_lock.call_args.args[0] if mgr.profile_lock.called else None, messages


def qr_redirect_profiles(tmp):
    mail, other = "https://mail.wo.cn/login", "https://unlisted.example/account"
    page, browser, mgr = MagicMock(), MagicMock(), MagicMock()
    page.goto.side_effect = lambda url, **kw: setattr(page, "url", url)
    page.locator.return_value.count.return_value = 0
    page.locator.return_value.first.count.return_value = 0
    page.inner_text.return_value = ""
    context = browser.chromium.launch_persistent_context.return_value
    context.pages = [page]
    mgr.profile_lock.side_effect = lambda key: nullcontext(tmp / key)
    mgr.write_metadata.side_effect = lambda key, **kw: kw

    def capture(*args, **kwargs):
        page.url = other
        return tmp / "code.png"

    api = SimpleNamespace(sync_playwright=lambda: nullcontext(browser))
    with patch.dict(sys.modules, {"playwright.sync_api": api}), patch.object(
        sm, "resolve_chromium_bin", return_value="chromium"
    ), patch.object(sm, "capture_qr_code", side_effect=capture), patch.object(
        login.aph, "inspect_login_page_with_ai", return_value={"supported_modes": ["qr"]}
    ):
        login.smart_login_url("womail", mail, mode="qr", session_mgr=mgr,
                              notify_text_fn=Mock(), notify_photo_fn=Mock())
    return [call.args[0] for call in mgr.profile_lock.call_args_list]


@patch("login_permissions.granted", lambda value, account="": value == "https://mail.wo.cn")
def check_credentials(tmp, check):
    mail = "https://mail.wo.cn/"
    other = "https://unlisted.example/"
    runs = [adaptive(tmp, url, url) for url in (other, other, mail.replace("https:", "http:"), mail[:-1] + ":444/")]
    check("A1 未登记的网址在后台不打开也不填凭据",
          all(not values and key is None and not notes for values, key, notes in runs))
    redirected = adaptive(tmp, mail, other)
    switched = adaptive(tmp, mail, mail, change_after=other)
    check("A1 首次跳转和两次填写之间的跳转都重新核对网站",
          not redirected[0] and not redirected[2] and switched[0] == ["mail-user"] and not switched[2])
    profiles = qr_redirect_profiles(tmp)
    check("A1 等待扫码时跨站先征求许可，不打开接管链接",
          profiles == ["womail"])
    flags = adaptive(tmp, mail, mail, flags=["OTHER"])
    sso = adaptive(tmp, "https://sipub.sz.gov.cn/hspms/", "https://tyrz.gd.gov.cn/login", channel="sz_medicare")
    check("A1 凭据变量不能跨用，深圳医保跳广东统一认证可填写", not flags[0] and not flags[2]
          and sso[0] == ["sso-user", "sso-password"])


def check_storage(tmp, check):
    mgr = sm.SessionManager(tmp / "sessions")
    origin = "https://first.example"
    data = {"origin": origin, "local": {"l": "1"}, "session": {"s": "2"}}
    page = Mock(url=origin + "/login")
    def evaluate(script):
        if "location.origin" in script:
            return data
        return data["local"] if "localStorage" in script else data["session"]
    page.evaluate.side_effect = evaluate
    ctx = Mock()
    ctx.cookies.return_value = []
    mgr.save_browser_storage(ctx, page, "sample")
    mgr.apply_browser_storage(ctx, "sample")
    js = ctx.add_init_script.call_args.args[0]
    program = """const vm = require('node:vm'); const src = JSON.parse(require('fs').readFileSync(0));
    const results = src.origins.map(origin => {const seen = [];
    const store = {setItem: (k,v) => seen.push(k+v)};
    vm.runInNewContext(src.js, {location: {origin}, localStorage: store, sessionStorage: store});
    return seen}); process.stdout.write(JSON.stringify(results));"""
    inp = {"js": js, "origins": [origin, "http://first.example", origin + ":444", "https://second.example"]}
    result = subprocess.run(["node", "-e", program], input=json.dumps(inp), capture_output=True, text=True, check=True)
    check("A2 浏览器只在保存来源恢复两种存储", json.loads(result.stdout) == [["l1", "s2"], [], [], []])
    ctx.reset_mock()
    mgr.storage_path("sample").write_text(json.dumps({"local": {"l": "1"}, "cookies": [{"name": "demo"}]}))
    mgr.apply_browser_storage(ctx, "sample")
    check("A2 旧会话保留受域约束的 Cookie，跳过来源不明的网页存储",
          ctx.add_cookies.called and not ctx.add_init_script.called)


def check_launchers(tmp, check):
    home = tmp / "launch-home"
    uv = home / ".local/bin/uv"
    uv.parent.mkdir(parents=True)
    uv.touch()
    project = tmp / "recordings"
    project.mkdir()
    (project / "pyproject.toml").touch()
    child = Mock(stdout=io.StringIO('{"ok":true}'), stderr=io.StringIO(""))
    child.poll.return_value = 0
    with patch.dict(os.environ, {"HOME": str(home), "RECORDING_ARCHIVE_DIR": str(project)}):
        with patch.object(bridge.subprocess, "Popen", return_value=child) as popen:
            bridge._run_commit_via_ops("apr_sample", SimpleNamespace(store_dir=Path("relative-approvals")))
            call = popen.call_args
        cmds = []
        bridge._launch_login_takeover("web:womail|https://mail.wo.cn", tmp, exec_fn=lambda *v: cmds.append(v))
        with patch.object(ops.subprocess, "run", return_value=Mock(returncode=0, stdout="[]")) as run:
            ops._search_recording_archive("sample")
        search = run.call_args
    commit_dir = call.kwargs.get("cwd")
    check("A3 提交和登录从私有目录启动，忽略工作区项目和配置",
          all("--no-project" in cmd and "--no-config" in cmd for cmd in [call.args[0], cmds[0][0]])
          and commit_dir and Path(commit_dir).stat().st_mode & 0o777 == 0o700
          and cmds[0][1] == commit_dir and commit_dir != str(tmp)
          and Path(call.kwargs["env"]["APPROVAL_STORE_DIR"]).is_absolute())
    check("A3 录音查询只显式选择录音项目", "--no-config" in search.args[0] and "--project" in search.args[0]
          and search.args[0][search.args[0].index("--project") + 1] == str(project)
          and search.kwargs["cwd"] == commit_dir)


def make_record(store, payload, channel="womail", **kwargs):
    return store.create(channel=channel, target_label="示例目标", summary="示例事项", payload=payload,
                        gate_report={"passed": True}, **kwargs)


def rejected(action):
    try:
        action()
    except (aps.ApprovalError, PermissionError):
        return True
    return False


def check_files(tmp, check):
    ws, cases, outside = (tmp / s for s in ("workspace", "cases", "outside"))
    out = ws / "outbound"
    out.mkdir(parents=True)
    cases.mkdir()
    outside.mkdir()
    secret = outside / "sample.txt"
    secret.write_text("external")
    linked_root = tmp / "linked-cases"
    linked_root.symlink_to(cases)
    home = tmp / "file-home"
    home.mkdir()
    (home / "Dropbox").symlink_to(linked_root)
    (cases / "ledger.md").write_text("ledger")
    safe = out / "good.txt"
    safe.write_text("good")
    (out / "alias").symlink_to(out)
    (cases / "redirect.txt").symlink_to(secret)
    with patch.dict(os.environ, {"HOME": str(home), "ADVISOR_WORKSPACE": str(ws), "LEGAL_CASES_DIR": str(linked_root)}):
        text, files, photos, _, _ = bridge.extract_and_strip_directives(
            f"继续处理 [SEND_FILE: {secret}] [SEND_PHOTO: outbound/alias/good.txt] [SEND_FILE: outbound/good.txt]", ws)
        check("A4 两种发送指令拒绝越界及中间软链接，保留其他内容", files == [safe] and not photos
              and "继续处理" in text and "文件" in text)
        store = aps.ApprovalStore(tmp / "file-approvals")
        routes = ({"docs": [str(secret)]}, {"upload_map": {"材料": [str(out / "alias/good.txt")]}},
                  {"spec": {"steps": [{"action": "upload", "files": str(cases / "redirect.txt")}]}})
        check("A4 预填时校验预览文件和各类上传文件", all(rejected(lambda: make_record(store, p)) for p in routes)
              and rejected(lambda: make_record(store, {}, preview_screenshot=str(secret))))
        allowed = make_record(store, {"attachments": [str(safe)]})
        aid = allowed["approval_id"]
        store.approve(aid, confirm_code=allowed["confirm_code"])
        safe.rename(out / "same.txt")
        safe.symlink_to(out / "same.txt")
        check("A4 内容相同的软链接仍不能用于已批准的提交", rejected(lambda: store.verify_ready_for_commit(aid)))
        rec = {"channel": "womail", "summary": "test"}
        check("A4 台账通过双层根别名追加，拒绝链接文件", ca.append_receipt_to_ledger(
            rec, {}, ledger_path=home / "Dropbox/ledger.md") and not ca.append_receipt_to_ledger(
            rec, {}, ledger_path=linked_root / "redirect.txt") and secret.read_text() == "external")
        refused = indexer.update_index(outside, tmp / "outside.db")
        indexer.update_index(linked_root, tmp / "case.db")
        check("A4 案卷根链接可索引，链接目标正文不入库",
              not refused["ok"] and not indexer.search_index("external", db_path=tmp / "case.db")
              and indexer.search_index("ledger", db_path=tmp / "case.db"))


def check_worker(tmp, check):
    ws = tmp / "worker"
    out = ws / "outbound"
    out.mkdir(parents=True)
    a, b = out / "a.txt", out / "b.png"
    a.write_bytes(b"a")
    b.write_bytes(b"b")
    elsewhere = tmp.parent / "other.png"
    elsewhere.write_bytes(b"other")
    notes, sent = [], []
    def on_text(chat, text):
        notes.append(text)
        if b.is_file() and not b.is_symlink():
            b.unlink()
            b.symlink_to(elsewhere)
    def on_file(chat, path, caption):
        sent.append((path.name, path.read_bytes()))
    ParallelWorkerPool()._deliver_reply(f"正文 [SEND_PHOTO: {b}] [SEND_FILE: {a}]", orig_question="",
        chat_id="1", workspace=ws, send_text_fn=on_text, send_doc_fn=on_file, send_photo_fn=on_file,
        send_card_fn=None, approval_store=None, challenge_store=None, proactive_context_file=None)
    check("A4 并行回复在发送时复核文件，换成链接后继续发送其他附件",
          sent == [("a.txt", b"a")] and len(notes) == 2)


def check_commit_bytes(tmp, check):
    store = aps.ApprovalStore(tmp / "commit-files")
    source = tmp / "upload.txt"
    source.write_text("reviewed")
    rec = make_record(store, {"to": ["unit@example.invalid"], "body": "sample", "attachments": [str(source)]})
    aid = rec["approval_id"]
    store.approve(aid, confirm_code=rec["confirm_code"])
    observed = []
    def send(**kwargs):
        source.write_text("new draft")
        path, = kwargs["attachments"]
        observed.append((path.name, path.read_text()))
        return {"confirmed": True}
    ca.WoMailAdapter(approval_store=store).commit(aid, send_fn=send)
    check("A4 上传使用已核验字节，并保留材料文件名", observed == [(source.name, "reviewed")])


def check_duplicates(tmp, check):
    first = tmp / "first.txt"
    second = tmp / "second.txt"
    first.write_text("same")
    second.write_bytes(first.read_bytes())
    results = []
    for state, age in (("SUBMITTED", 29), ("SUBMISSION_UNKNOWN", 31), ("COMMITTING", 31), ("SUBMITTED", 31)):
        store = aps.ApprovalStore(tmp / (state + str(age)))
        payload = {"body": "反映  事项", "to": ["unit@example.invalid"], "subject": "主题",
                   "attachments": [str(first)]}
        prior = make_record(store, payload)
        store._write(dict(prior, status=state, committed_at=int(time.time() - age * 86400)))
        new = make_record(store, dict(payload, body="反映\n事项", batch_id="again", attachments=[str(second)]))
        results.append(rejected(lambda: store.auto_approve(new["approval_id"])))
        second.write_text("different")
        changed = make_record(store, dict(payload, attachments=[str(second)]))
        results.append(not rejected(lambda: store.auto_approve(changed["approval_id"])))
        second.write_bytes(first.read_bytes())
    check("A5 按实质内容、文件字节和提交状态去重，三十天后允许已完成事项重投",
          results == [True, True, True, True, True, True, False, True])
    store = aps.ApprovalStore(tmp / "concurrent")
    records = [make_record(store, {"subject": "查询", "body": "进度", "to": ["unit@example.invalid"]}) for _ in range(2)]
    with ThreadPoolExecutor(2) as pool:
        blocked = list(pool.map(lambda r: rejected(lambda: store.auto_approve(r["approval_id"])), records))
    check("A5 并发自动批准只放行一次", sorted(blocked) == [False, True])


def check_owner_output(tmp, check):
    link, shot = "https://takeover.example/?token=sample", tmp / "private-login.png"
    shot.write_bytes(b"sample")
    adapter = Mock(display_name="示例门户")
    def ready(adapter, **kwargs):
        delivery = ops.phone.Delivery(adapter.display_name, kwargs["notify_text_fn"], kwargs["notify_photo_fn"])
        delivery(link, shot)
        return {"status": "AUTH_REQUIRED", "screenshot": str(shot), "metadata": {"url": link}}
    photo, text = Mock(), Mock()
    stdout = io.StringIO()
    with patch.object(ops, "_make_tg_notifiers", return_value=(photo, text)), redirect_stdout(stdout):
        with patch.object(ops.channel_login, "login", side_effect=ready):
            ops._run_smart_login("sample", adapter, ttl=3, notify_telegram=True, allow_web_takeover=True)
    check("A6 接管链接和登录截图仅发给 Telegram 委托人",
          link not in stdout.getvalue() and str(shot) not in stdout.getvalue()
          and all(link not in call.args[0] for call in text.call_args_list) and not photo.called
          and text.call_args_list[0].kwargs["reply_markup"]["inline_keyboard"][0][0]["url"] == link)

    store = aps.ApprovalStore(tmp / "output-approvals")
    rec = make_record(store, {})
    fake = Mock()
    fake.commit.return_value = {"ok": True, "receipt": {"receipt_no": "sample-ref", "prefill_report": {
        "captcha": {"screenshot": str(shot)}, "takeover_url": link}}}
    stdout = io.StringIO()
    with patch.object(ops.ca, "get_adapter", return_value=fake), patch.object(
        sys, "argv", ["advisor_ops", "commit", "--approval-id", rec["approval_id"]]
    ), patch.dict(os.environ, {"APPROVAL_STORE_DIR": str(store.store_dir)}), redirect_stdout(stdout):
        ops.main()
    check("A6 提交结果保留回执号，嵌套验证结果隐藏截图和接管链接",
          "sample-ref" in stdout.getvalue() and str(shot) not in stdout.getvalue() and link not in stdout.getvalue())


def run(tmp, check):
    from prereview_checks import run as check_prereview
    check_prereview(tmp, check)
    root = tmp / "trusted-boundaries"
    root.mkdir()
    with patch.dict(os.environ, {"LEGAL_CASES_DIR": str(root)}):
        for fn in (check_credentials, check_storage, check_launchers, check_files, check_worker, check_commit_bytes, check_duplicates, check_owner_output, check_petition_relogin):
            fn(root, check)


def check_petition_relogin(root, check):
    import petition_relogin as pr

    expired, fresh, logins = {"ok": False, "status": "AUTH_REQUIRED"}, {"ok": True}, []
    answers, outcomes = iter([expired, fresh, expired, expired]), iter(["AUTH_OK", "AUTH_REQUIRED"])
    adapter = SimpleNamespace(
        is_guangdong_unified_portal=True,
        authenticate_with_sms_or_telegram_captcha=lambda **kw: logins.append(kw) or {"status": next(outcomes)},
    )
    (root / "relogin").mkdir()
    with patch.dict(os.environ, {"GD_SSO_USER": "demo", "GD_SSO_PWD": "demo"}), \
         patch.object(pr, "private_cwd", return_value=str(root / "relogin")):
        results = [pr.read_with_relogin(adapter, lambda: next(answers), "petition") for _ in range(3)]
    check("RELOGIN 查信访过期时静默续登一次，失败后半小时内不再重发短信",
          results == [fresh, expired, expired] and logins == [{"allow_human_fallback": False}] * 2, f"logins={logins}")


def browser_locator(method):
    def locate(page, *args, **kwargs):
        locator = method(page, *args, **kwargs)
        locator.element_handle = lambda: SimpleNamespace(owner_frame=lambda: page,
            fill=lambda value: locator.fill(value))
        return locator
    return locate


def routine_attachment(tmp, rendered):
    attachment = tmp / "sample.txt"
    attachment.write_text("sample")
    return dict(rendered, attachments=[str(attachment)])
