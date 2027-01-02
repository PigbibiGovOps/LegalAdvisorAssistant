"""Own the lifecycle of a chat login, including the terminal reply and scoped retry."""
import json
import os
import re
import secrets
import subprocess
import threading
from contextlib import ExitStack
import time
from functools import partial

import chat_activity
from io_utils import atomic_write_json, file_lock
import login_router
from trusted_runtime import private_cwd, private_dir

# Match just a fixed site phrase. Never relay raw page text, CLI output or secrets.
_REASON = re.compile(
    r"(?:账号|帐号|账户|用户名|手机号|用户|密码|短信验证码|手机验证码|图形验证码|图形码|验证码|校验码|计算结果|二维码)"
    r"(?:(?:或|和|与)(?:密码|账号))?(?:已|已经|被|尚|输入|验证|格式|次数)*"
    r"(?:错误|有误|不正确|不匹配|失效|过期|无效|不存在|未注册|锁定|冻结|次数过多|超限|不对|失败)"
    r"|(?:获取验证码|操作|请求|登录|发送短信)(?:过于|太)?频繁|请先注册|系统繁忙|登录超时|网络异常|登录失败")
_site_reason = ""
_asked = False


_FAILURES = {
    "face": "网站还要求人脸核验，需要你在手机上完成。",
    "second_factor": "网站还要短信验证码，我没收到转发的短信。",
    "identity_choice": "网站还在等你选择登录身份。",
    "qr": "网站还需要你用手机扫码登录。",
    "bind": "网站要求先绑定账号，需要你亲自确认。",
    "change_password": "网站要求先修改密码，需要你亲自处理。",
    "terms": "网站还需要你确认登录条款。",
    "captcha": "网站的验证码还没通过。",
    "error": "网站报错了，稍后再试吧。",
    "site_down": "网站暂时打不开（报错或维护），不用你登录，我稍后自动再试。",
    "loading": "登录页面一直在加载，稍后再试吧。",
    "home_signed_out": "回到首页后，网站仍然提示要登录。",
    "home_unclear": "回到首页后，我没找到已经登录的标志。",
    "form": "页面还停在登录表单上，没能登录。",
    "origin": "登录跳转到了未经允许的网站，我停下了。",
    "password_limit": "这次不能再试密码了，我先停下了。",
    "planner_unavailable": "我暂时没法判断下一步怎么登录，稍后再试吧。",
    "time": "等了很久，网站还没完成登录。",
    "steps": "试了几次，还是没能完成登录。",
    "rejected": "登录操作没能继续，我先停下了。",
    "owner_needed": "网站还有一步需要你亲自完成。",
}


def managed():
    return os.getenv("CHAT_LOGIN") == "1"


def observe(text):
    global _site_reason
    if managed() and (match := _REASON.search(str(text))):
        _site_reason = match[0]


def asked():
    global _asked
    _asked = True


_MID_LOGIN_NOISE = re.compile("没能登录|没登录成功|还没登录|再试|提示验证码不对|帮你注册吗")


def _silent_login_mode():
    return os.getenv("ADVISOR_AUTONOMOUS_MODE") == "1" or os.getenv("ADVISOR_SILENT_LOGIN") == "1"


def notifiers(photo, send, *, login_only: bool = False):
    if (managed() or login_only) and _silent_login_mode():
        return (lambda *_a, **_k: None), (lambda *_a, **_k: False)
    if not managed():
        if not login_only:
            return photo, send

        def guarded(text, **kwargs):
            if not kwargs and _MID_LOGIN_NOISE.search(str(text or "")):
                return True
            return send(str(text).replace("您", "你"), **kwargs)

        return photo, guarded

    def question(text, **kwargs):
        if not kwargs and _MID_LOGIN_NOISE.search(str(text or "")):
            if not _site_reason:
                observe(text)
            return True
        if "短信验证码" in text and "回复" in text and "注册" not in text:
            text = "请把刚收到的短信验证码发给我。"
        ok = send(text.replace("您", "你"), **kwargs)
        if ok is not False and kwargs.get("reply_markup"):
            asked()
        return ok

    return photo, question


def outcome(result):
    key = result.get("reason")
    fixed = key if isinstance(key, str) and key in _FAILURES else ""
    if not managed():
        return {"reason": fixed} if fixed else {}
    if not _site_reason:
        observe(result.get("message") or result.get("errors") or result.get("note") or "")
    if fixed in {"face", "identity_choice", "qr", "bind", "change_password", "terms", "second_factor"}:
        return dict(reason=fixed, asked=_asked)
    return dict(reason=_site_reason or fixed, asked=_asked)


def strip_tag(text, name, replace, *, plain_only=False, standalone=False):
    from owner_controls import lines
    tag = re.compile(r"\[" + name + r":\s*([^\]\n]+)\]")
    result = []
    for raw, plain in lines(text):
        if plain_only and not plain:
            result.append(raw)
        elif tag.fullmatch(raw.strip()):
            value = tag.sub(replace, raw.strip())
            if value:
                result.append(value + "\n")
        else:
            result.append(raw if standalone else tag.sub(replace, raw))
    return "".join(result)


def blanks(text):
    return re.sub(r"\n(?:[ \t]*\n){2,}", "\n\n", text.replace("\r\n", "\n")).strip()


def retry(spec, prompt, label):
    path = private_dir() / "login-retries.json"
    ref = secrets.token_hex(12)
    with file_lock(path):
        jobs = read_retries(path)
        jobs[ref] = dict(spec=spec, prompt=prompt, label=label, expires=time.time() + 86400)
        atomic_write_json(path, dict(list(jobs.items())[-30:]))
    return {"inline_keyboard": [[{"text": "再试一次", "callback_data": "login:retry:" + ref}]]}


def read_retries(path):
    try:
        return {k: v for k, v in json.loads(path.read_text()).items() if v["expires"] > time.time()}
    except (OSError, ValueError):
        return {}


def pop_retry(ref):
    path = private_dir() / "login-retries.json"
    with file_lock(path):
        jobs = read_retries(path)
        job = jobs.pop(ref, {})
        atomic_write_json(path, jobs)
        return job


def same_site(one, other):
    if one == other:
        return bool(one)
    from login_permissions import origin
    hosts = [origin(str(spec).split("|", 1)[-1]) for spec in (one, other)]
    return bool(hosts[0]) and hosts[0] == hosts[1]


def ready(spec, data):
    from telegram_agy_bridge import mark_post_login_ready
    if spec.startswith("web:"):
        channel, url = spec[4:].split("|", 1)
        return mark_post_login_ready(channel, url=url, profile=data.get("channel", ""))
    return mark_post_login_ready(spec.partition(":")[0], profile=data.get("channel", ""))


class Reply:
    def __init__(self, spec, label, prompt, send, card):
        self.spec = spec
        self.label = label
        self.prompt = prompt if not login_router.only(prompt) and not prompt.startswith("/") else ""
        self.send, self.card = send, card
        self.destination = None
        self.progress_id = None
        self.followup = ""

    @property
    def silent_mid_task(self):
        """True when login is triggered mid-task to auto-continue an owner request (no permanent chatter)."""
        return bool(self.prompt) and not self.followup

    def parse(self, output):
        try:
            data = json.loads(output)
        except (TypeError, ValueError):
            data = {}
        return data if isinstance(data, dict) else {}

    def finish(self, rc, output):
        import turn_guard
        data = self.parse(output)
        site = self.label or "网站"
        if rc == 0 and data.get("status", "AUTH_OK" if data.get("ok") is True else "") == "AUTH_OK":
            if self.followup:
                self.send(f"{self.label}登好了。" if self.label else "登好了。")
                import followup_login
                channel, _, url = self.spec.removeprefix("web:").partition("|")
                followup_login.resume(self.followup, channel.partition(":")[0], url)
            else:
                resumed = ready(self.spec, data)
                if not self.silent_mid_task:
                    self.send(f"{self.label}登好了。" if self.label else "登好了。")
                elif not resumed:
                    topic = turn_guard.extract_task_qualifier(self.prompt)
                    if topic:
                        self.send(f"「{topic}」没能自动接着办，请再发一次。")
                    else:
                        self.send("原来的请求没能接着办，请再发一次。")
            return
        if data.get("auth_method") in ("waiting", "cancelled") or data.get("asked"):
            return
        reason = _REASON.search(str(data.get("reason") or data.get("message") or ""))
        text = f"{site}提示“{reason[0]}”。" if reason else f"{site}还没有确认登录成功。"
        mapped = _FAILURES.get(str(data.get("reason")))
        if mapped:
            if self.label and mapped.startswith("网站"):
                text = self.label + mapped[2:]
            elif self.label and mapped.startswith("回到首页后，网站"):
                text = f"回到首页后，{self.label}" + mapped[8:]
            else:
                text = mapped
        if rc < 0:
            text = f"{self.label}登录页面没能打开。" if self.label else "登录页面没能打开。"
        if self.card:
            self.card(text, None if self.followup else retry(self.spec, self.prompt, self.label))
        else:
            self.send(text)

    def pending(self, challenges):
        import login_permissions
        import takeover_jobs
        if challenges and challenges.get_active():
            return True
        pending = [*takeover_jobs.read().values(), *login_permissions._read()["questions"].values()]
        return any(same_site(item.get("spec"), self.spec) for item in pending)

    def progress(self, proc, challenges):
        if proc.poll() is None and not self.pending(challenges):
            from tg_client import tg_edit_text, tg_send_text_id
            text = f"还在登录{self.label}，暂时没收到网站的确认。" if self.label else "还在登录，暂时没收到网站的确认。"
            if self.destination:
                if self.progress_id:
                    tg_edit_text(*self.destination, self.progress_id, text)
                else:
                    self.progress_id = tg_send_text_id(*self.destination, text)
            else:
                self.send(text)

    def outlast(self, proc, challenges):
        """Five minutes without the owner. While they still have something to do, as long as that takes."""
        from broker_policy import operation
        end = time.monotonic() + operation("advisor_ops", ["login"]).timeout()
        limit = 260
        while True:
            try:
                return proc.communicate(timeout=limit)[0]
            except subprocess.TimeoutExpired:
                if not self.pending(challenges) or time.monotonic() >= end:
                    raise
                limit = 20

    def watch(self, proc, lease, challenges):
        from tg_client import best_effort, tg_delete_message
        try:
            try:
                output, _ = proc.communicate(timeout=40)
            except subprocess.TimeoutExpired:
                best_effort(self.progress, proc, challenges)
                output = self.outlast(proc, challenges)
        except subprocess.TimeoutExpired:
            try:
                import signal
                os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
            except Exception:
                try:
                    proc.terminate()
                except Exception:
                    pass
            try:
                proc.wait(timeout=3)
            except Exception:
                try:
                    import signal
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except Exception:
                    proc.kill()
                proc.wait()
            self.finish(2, "")
        except (OSError, UnicodeError):
            self.finish(2, "")
        else:
            self.finish(proc.returncode, output)
        finally:
            if self.progress_id:
                best_effort(tg_delete_message, *self.destination, self.progress_id)
            lease.close()

    def start(self, cmd, env, execute, challenges):
        from telegram_agy_bridge import save_post_login_resume
        if not self.silent_mid_task:
            self.send(f"好，我来登录{self.label}。")
        if self.prompt:
            save_post_login_resume(self.spec, self.prompt)
        if execute:
            result = execute(cmd, private_cwd())
            if isinstance(result, tuple) and len(result) == 3:
                self.finish(*result[:2])
            return
        lease = ExitStack()
        lease.enter_context(chat_activity.foreground())
        if env.get("TELEGRAM_BOT_TOKEN") and env.get("TELEGRAM_CHAT_ID"):
            self.destination = env["TELEGRAM_BOT_TOKEN"], env["TELEGRAM_CHAT_ID"]
            if self.silent_mid_task:
                from tg_client import tg_send_text_id
                try:
                    hint = f"正在登录{self.label}，稍后直接给你结果…" if self.label else "正在登录网站，稍后直接给你结果…"
                    self.progress_id = tg_send_text_id(*self.destination, hint)
                except Exception:
                    self.progress_id = None
        try:
            proc = subprocess.Popen(cmd, cwd=private_cwd(), env=dict(env, CHAT_LOGIN="1"),
                                    stdout=subprocess.PIPE, text=True, start_new_session=True)
            threading.Thread(target=self.watch, args=(proc, lease, challenges), daemon=True).start()
        except (OSError, RuntimeError):
            if self.progress_id and self.destination:
                from tg_client import best_effort, tg_delete_message
                best_effort(tg_delete_message, *self.destination, self.progress_id)
                self.progress_id = None
            lease.close()
            self.finish(-1, "")


def followup_reply(spec, ref, send):
    def card(text, _markup):
        from tg_client import tg_send_text
        markup = {"inline_keyboard": [[{"text": "再试一次", "callback_data": "followup-login:" + ref}]]}
        tg_send_text(os.environ["TELEGRAM_BOT_TOKEN"], os.environ["TELEGRAM_CHAT_ID"], text, reply_markup=markup)
    reply = Reply(spec, login_router.channel_label(spec), "", send, card)
    reply.followup = ref
    return reply


def launch(spec, prompt, workspace, execute, challenges, send, card=None, label=""):
    from telegram_agy_bridge import _launch_login_takeover, _login_channel_label
    reply = Reply(spec, label or _login_channel_label(spec), prompt, send, card)
    return _launch_login_takeover(spec, workspace, exec_fn=execute, challenge_store=challenges,
                                  notify_fn=send, reply=reply)


def direct(msg, workspace, execute, challenges, send, card=None, sessions=None, cases=None):
    name = login_router.candidate(msg)
    if not name:
        return False
    try:
        choices = login_router.resolve(name, sessions, cases)
    except (ValueError, OSError, KeyError, TypeError):
        return False
    if not choices:
        return False
    if len(choices) > 1:
        send(login_router.question(choices))
    else:
        row = choices[0]
        launch(row["spec"], "", workspace, execute, challenges, send, card, row["label"])
    return True


def deliver(specs, text, workspace, execute, challenges, chat, send, card):
    if specs:
        launch(specs[0], text, workspace, execute, challenges, partial(send, chat),
               partial(card, chat) if card else None)


def callback(raw, state, workspace, execute, challenges, send, approvals, card=None):
    from telegram_agy_bridge import _normalize_login_spec
    import approval_store
    job = {}
    if raw.startswith("retry:"):
        job = pop_retry(raw[6:])
        raw = job.get("spec", "")
    elif raw.startswith("ref:"):
        raw = state.get("deferred_login_specs", {}).pop(raw[4:], "")
    spec = _normalize_login_spec(raw)
    if not spec:
        send("这个按钮过期了，请告诉我要登录哪个平台。")
        return
    if not job:
        old = state.get("deferred_login_prompts", {}).pop(spec, {})
        if old and (not old.get("saved_at") or time.time() - old["saved_at"] < 86400):
            job = old
    prompt = job.get("prompt", "")
    pending = approvals.list_records(status="PENDING") if approvals else []
    launch(spec, approval_store.mask_codes(prompt, pending), workspace, execute, challenges, send, card,
           label=job.get("label", ""))


def continuation(rec, chat):
    region = str(rec.get("region") or "").strip()
    region_part = f"（{region}）" if region else ""
    return dict(automatic=True, chat={"id": chat}, original=rec["user_prompt"],
                scope=rec["channel"], region=region, profile=rec.get("profile", ""),
                text=(f"[系统自动续跑] 已登录 {rec['channel']}{region_part}，使用 {rec.get('profile') or rec['channel']}。"
                      "只完成下面原话中尚未完成的任务。仅限刚登录的网站和原话指定的事项，禁止打开其他网站、查别的案件或按记忆扩展任务。"
                      "缺信息就停下问一句。对外提交必须出确认卡等本人回码，严禁直接提交。\n" + rec["user_prompt"]))

def deferred(spec, prompt, chat, send, card):
    from telegram_agy_bridge import _login_channel_label
    import turn_guard
    label = _login_channel_label(spec)
    topic = turn_guard.extract_task_qualifier(str(prompt or ""), max_len=24) if prompt else ""
    if card:
        markup = retry(spec, prompt, label)
        markup["inline_keyboard"][0][0]["text"] = "去登录"
        msg = f"关于「{topic}」，方便时请点下方按钮登录{label}，登好后我接着办。" if topic else f"方便时请登录{label}。"
        card(chat, msg, markup)
    else:
        msg = f"关于「{topic}」，方便时告诉我登录{label}，登好后我接着办。" if topic else f"方便时告诉我登录{label}。"
        send(chat, msg)
