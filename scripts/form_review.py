"""Check live form values and upload acknowledgements without exposing values to the planner."""
from pathlib import Path
import re

import form_binding as binding
import form_calendar
import form_controls as dom
from form_feedback import clean, evaluate


_VALIDATION = r"""first => {
    const visible = n => {
        if (!n.getClientRects().length) return false;
        for (let e=n; e; e=e.parentElement) {
            const style=getComputedStyle(e);
            if (e.hidden || e.inert || style.display==='none' || style.visibility==='hidden' ||
                style.opacity==='0' || style.contentVisibility==='hidden') return false;
        }
        return true;
    };
    const name = n => n.labels?.[0]?.innerText || n.getAttribute('aria-label') ||
        n.placeholder || n.name || n.id || n.previousElementSibling?.innerText || '必填项';
    if (!first) for (const n of document.querySelectorAll('input,textarea,select,[aria-required=true],[aria-invalid=true]')) {
        if (!visible(n) || n.disabled || n.type==='hidden' || n.matches(':disabled,[aria-disabled=true]')) continue;
        const required=n.required || n.getAttribute('aria-required')==='true';
        const choice=n.matches('[role=radio],[role=checkbox],input[type=checkbox],input[type=radio]');
        const filled=choice ? n.checked || n.getAttribute('aria-checked')==='true' ||
            n.type==='radio' && !n.validity.valueMissing : (n.value??n.innerText??'').trim();
        if (n.getAttribute('aria-invalid')==='true' || n.validity?.valid===false || required && !filled)
            return name(n);
    }
    // Text that stood on the page before anything was filled in is guidance, not a refusal.
    const known=new Set(first ? [] : window.__formHints || []), hints=[];
    for (const n of document.querySelectorAll('body *')) {
        if (!visible(n) || n.matches('option,textarea,script,style')) continue;
        const error=n.matches('[class*=error i],[class*=invalid i],[data-status=error],[data-state=rejected]');
        const alert=n.matches('[role=alert],[aria-live=assertive],[class*=toast i]');
        if (!error && !alert && n.children.length) continue;
        const s=n.innerText?.trim();
        if (!s || s.length>200 || !/[一-龥a-z]{2}/i.test(s) || /^(草稿已保存|保存成功|上传成功|上传完成|必填项?)$/.test(s)) continue;
        if (error || alert && /请|失败|不符|未填|无效|错误|required|failed|invalid/i.test(s) ||
            /上传失败|不能为空|格式不对|格式错误|必填项未|未通过验证|upload failed|is required|invalid (date|format|number)/i.test(s)) {
            if (first) hints.push(s);
            else if (!known.has(s)) return s;
        }
    }
    if (first) window.__formHints=hints;
    return '';
}"""

_SLOT = r"""(n, remember=false) => {
    if (!n.isConnected) return null;
    let box=n.parentElement;
    while (box?.parentElement && !box.matches('body,form,fieldset,[role=group]') &&
           box.parentElement.querySelectorAll('input[type=file]').length===1)
        box=box.parentElement;
    if (!box || box.querySelectorAll('input[type=file]').length!==1) return null;
    const shown=e=>e.getClientRects().length && getComputedStyle(e).visibility!=='hidden' &&
        getComputedStyle(e).opacity!=='0';
    const visible=s=>[...box.querySelectorAll(s)].filter(shown);
    const text=box.innerText || '';
    const rejected=visible('[data-status=error],[data-status=failed],[data-state=rejected],.upload-error').length>0;
    const busy=visible('[aria-busy=true],progress,[role=progressbar]').some(e=>
        !(e.max && e.value===e.max || e.getAttribute('aria-valuenow')==='100'));
    const done=visible('[data-status=done],[data-status=success],[data-state=complete],.upload-success').length;
    const buttons=visible('button,[role=button],input[type=button],label').map(e=>
        [e.innerText,e.value,e.className,e.disabled,e.title,e.getAttribute('aria-label'),e.style.cssText]);
    const icons=visible('img,canvas,svg,i,[role=img],[class*=icon i],[class*=thumbnail i]').map(e=>
        [e.tagName,e.className?.baseVal||e.className,e.getAttribute('src'),e.title]);
    const count=visible('span,b,em,output').some(e=>/^[1-9]\d*$/.test(e.innerText?.trim()));
    const state=JSON.stringify([buttons,icons,count]);
    if (remember) n.__uploadBefore=state;
    const changed=n.__uploadBefore!=null && state!==n.__uploadBefore;
    // The browser's own file control shows the chosen names itself.
    const size=n.getBoundingClientRect();
    const held=[...n.files||[]].map(f=>f.name);
    const native=shown(n) && size.width>60 && size.height>10;
    return {text,busy,rejected,done,changed,held,native,icon:(icons.length>0 || count) && n.__uploadBefore==null};
}"""

ERROR = re.compile(r"上传失败|不支持该|文件过大|拒绝上传|上传未成功|failed|rejected", re.I)
BUSY = re.compile(r"正在上传|上传中|等待上传|待上传|uploading|pending", re.I)
DONE = re.compile(r"上传成功|上传完成|已上传|上传完毕|upload(?:ed| complete| successful)", re.I)
HINT = re.compile(r"缩略图|预览(?!和提交)|重新上传|移除|更换|删除|[✓✔☑]|(?:^|附件|文件|共|[（(])\s*[1-9]\d*\s*(?:$|份|个|张|[）)/])")


def file_status(state, files):
    """Return a definite problem and a separate item for visual review."""
    names = [Path(p).name for p in files]
    if not names:
        return "", ""
    if not isinstance(state, dict):
        return "", names[0]
    text = re.sub(r"(?<=[\u4e00-\u9fff）)】》])[-—:：/]", " ", state.get("text", "").strip())
    if state.get("rejected") or ERROR.search(text):
        return names[0], ""
    if state.get("busy") or BUSY.search(text):
        return "", names[0]
    held = set(names) <= set(state.get("held") or [])
    if held and state.get("native"):
        return "", ""
    for name in names:
        match = re.search(r"(?<![a-zA-Z0-9_.-])" + re.escape(name) + r"(?![a-zA-Z0-9_.-])", text)
        if not match:
            missing, unsure = unnamed(state, text, name, len(names))
            return ("", name) if missing and held else (missing, unsure)
        text = text[:match.start()] + " " + text[match.end():]
    return "", ""


def unnamed(state, text, name, count):
    generic = max(state.get("done", 0), len(DONE.findall(text)))
    if generic >= count and not re.search(r"\.[A-Za-z0-9]{2,6}\b", text):
        return "", ""
    if HINT.search(text) or any(state.get(key) for key in ("icon", "thumbnail", "count", "changed")):
        return "", name
    return name, ""


def file_review(node, files):
    try:
        state = node.evaluate(_SLOT)
    except Exception:
        state = None
    return file_status(state, files)


def _is_native_file_input(node) -> bool:
    ev = getattr(node, "evaluate", None)
    if not callable(ev):
        return True
    try:
        res = ev("el => !!(el && el.tagName === 'INPUT' && (el.type || '').toLowerCase() === 'file')")
        return bool(res) if isinstance(res, bool) else True
    except Exception:
        return True


def upload(page, node, files, timeout=15000):
    target_node = node
    use_chooser = False
    if not _is_native_file_input(node):
        loc_fn = getattr(node, "locator", None)
        child_found = False
        if callable(loc_fn):
            try:
                child = loc_fn("input[type='file']")
                if child.count() > 0:
                    target_node = child.first
                    child_found = True
            except Exception:
                child_found = False
        if not child_found:
            use_chooser = callable(getattr(page, "expect_file_chooser", None))

    if use_chooser:
        with page.expect_file_chooser(timeout=min(8000, timeout)) as fc_info:
            node.click(timeout=3500)
        fc_info.value.set_files(files)
        for _ in range(4):
            page.wait_for_timeout(450)
            body_txt = ""
            try:
                body_txt = page.inner_text("body") or ""
            except Exception:
                body_txt = ""
            missing, unsure = file_status({"text": body_txt, "changed": True}, files)
            if not missing and not unsure:
                return True, "网页已显示附件。"
            if not missing:
                return True, "请再从截图核对附件。"
        return True, "已通过文件选择器上传附件，请从截图核对。"

    try:
        target_node.evaluate(_SLOT, True)
    except Exception:
        pass
    target_node.set_input_files(files, timeout=timeout)
    for _ in range(2):
        page.wait_for_timeout(350)
        missing, unsure = file_review(target_node, files)
        if not missing and not unsure:
            return True, "网页已显示附件。"
    if unsure:
        return True, "请再从截图核对附件。"
    return False, f"网页还没显示《{missing}》，请检查上传结果。"


def candidates(obs, key):
    return [e for e in obs["elements"] if (binding.field_control(e) or e.get("type") == "file") and key and key in
            (e.get("name"), e.get("el_id"), e.get("row"), e.get("aria"), e.get("placeholder"), e.get("text"))]


def field_status(item, node, expected, label, *, strict=False):
    if item.get("type") in ("checkbox", "radio"):
        state = node.evaluate(dom._STATE)
        if not state["checked"]:
            return label, ""
        actual = state.get("caption", "")
        plain = re.sub(r"\s+", "", actual)
        if item["type"] == "radio" and expected not in ("true", "True", "1") and plain and plain not in expected and \
                re.sub(r"\s+", "", expected) not in plain:
            return label, ""
    elif item.get("tag") not in ("input", "select", "textarea"):
        actual = node.inner_text().strip()
    else:
        if item.get("tag") == "select" and node.evaluate("n => n.selectedOptions[0]?.textContent.trim()") == expected:
            return "", ""
        actual = node.input_value(timeout=1000).strip()
        if form_calendar.parse(expected) and form_calendar.displays(node, form_calendar.parse(expected)):
            return "", ""
    if re.sub(r"\s+", "", actual) == re.sub(r"\s+", "", expected):
        return "", ""
    if not actual or strict:
        return label, ""
    return "", label


def locate(job, obs, key, bound, plan):
    import web_agent_runner as web
    named = candidates(obs, key)
    item = binding.exact(obs, bound) if bound else None
    if named:
        options = [e for e in named if e.get("text") == job.values.get(key)]
        if len(options or named) == 1:
            item = (options or named)[0]
        elif item not in named:
            return None, None
    if item:
        return item, item.get("_node") or web._resolve_target_locator(job.page, item, plan)
    if plan.get("selector") and not bound:
        return {"tag":"input"}, job.page.locator(plan["selector"]).first
    return None, None


def _live_page_text(job, obs=None) -> str:
    full_text = str((obs or {}).get("body_text") or "")
    try:
        live_body = job.page.inner_text("body") or ""
        if len(live_body) > len(full_text):
            full_text = live_body
    except Exception:
        pass
    return full_text


def check_field(job, obs, key, bound, plan):
    files = job.uploads.get(key)
    label = Path(files[0]).name if files else plan.get("target_label") or bound.get("row") or key
    try:
        item, node = locate(job, obs, key, bound, plan)
        if node is None:
            if files and not bound:
                return file_status({"text": _live_page_text(job, obs)}, files)
            return "", label
        if files:
            return file_review(node, files)
        value = job.values.get(key, plan.get("value", ""))
        strict = bool(getattr(getattr(job, "policy", None), "allow_final_submit", False))
        return field_status(item, node, str(value), label, strict=strict)
    except Exception:
        return "", label


def review(job, obs, final, journal):
    current = job.current if journal is None else journal
    entries = {plan.get("field_key"):(bound, plan) for bound, plan in current if plan.get("field_key")}
    past = {plan.get("field_key") for page, advance in job.history if advance for _, plan in page}
    past |= set(getattr(job, "verified_uploads", ()) or ())
    uncertain = []
    for key in [*job.values, *job.uploads]:
        if key not in entries and (not final or key in past) and not candidates(obs, key):
            continue
        bound, plan = entries.get(key, ({}, {}))
        problem, unsure = check_field(job, obs, key, bound, plan)
        if problem:
            return problem, []
        if unsure:
            uncertain.append(unsure)
    validation = evaluate(job.page, _VALIDATION)
    if not isinstance(validation, str):
        uncertain.append("必填项")
        validation = ""
    return clean(validation), uncertain


def first_seen(job):
    if getattr(job, "seen_page", None) != len(job.history):
        job.seen_page = len(job.history)
        evaluate(job.page, _VALIDATION, True)
    if getattr(job, "uploads", None):
        verified = getattr(job, "verified_uploads", None)
        if verified is None:
            verified = set()
            job.verified_uploads = verified
        live_text = ""
        for key, files in job.uploads.items():
            if key in verified or not files:
                continue
            if not live_text:
                live_text = _live_page_text(job)
            missing, unsure = file_status({"text": live_text}, files)
            if not missing and not unsure:
                verified.add(key)


def required(job, obs, *, final, journal=None):
    problem, unsure = review(job, obs, final, journal)
    if problem or unsure:
        job.page.wait_for_timeout(350)
        problem, unsure = review(job, job.view(), final, journal)
    if not hasattr(job, "uncertain_pages"):
        job.uncertain_pages = {}
    job.uncertain_pages[len(job.history)] = unsure
    job.unconfirmed = [label for page in job.uncertain_pages.values() for label in page]
    return problem


def review_note(job):
    names = list(dict.fromkeys(getattr(job, "unconfirmed", [])))
    return "请对照截图再看一下「" + "、".join(names) + "」，网页上没能完全确认。" if names else ""


def replayed(job, obs, entries):
    return not required(job, obs, final=False, journal=entries)


def failure(job, item, plan):
    files = job.uploads.get(plan.get("field_key")) if plan.get("action") == "upload" else None
    return {"row":Path(files[0]).name} if files else item


def ready(job, trajectory, *, final=True):
    if final and job.current and not job.saved and not job.policy.allow_final_submit:
        job.save(job.view())
    obs = job.view()
    problem = required(job, obs, final=final)
    if problem:
        job.message = ""
        job.fail(trajectory, {}, "请核对这一项，网页还没有确认。", {"row":problem})
        return False
    note = review_note(job)
    page = len(job.history)
    if job.uncertain_pages[page] and getattr(job, "looked_again", None) != page and job.total_calls < job.step_limit and job.calls < 8:
        job.looked_again = page
        trajectory.append(dict(action="observe", ok=True, result=note + "请根据新截图判断是否可以预览。"))
        return False
    return True


def static_review(job, obs, *, final=True):
    problem = required(job, obs, final=final)
    if problem:
        raise ValueError(f"网页还没有确认「{problem}」，请再核对一下。")


def ask_owner(runner, plan, **kwargs):
    return (False, "") if plan.get("for_agent") else runner._ask_user_live(**kwargs)


def observing(job, plan):
    return plan["action"] == "observe" or not job.remaining()


def preview(job, shot, obs, trajectory, modals):
    return dict(ok=True, status="PRE_SUBMIT_READY", confirmed=False, not_submitted=True,
                note="".join(job.differs) + (review_note(job) or "表单填好了，请你再看一眼。"), pages=job.metrics,
                prefill_screenshot=str(job.preview(shot, obs)), receipt_screenshot=str(shot),
                trajectory=trajectory, modals_handled=modals, **job.told())


def dispatch(job, decision, trajectory):
    return decision != "allow_final_submit" or job.policy.final_submit_clicked or ready(job, trajectory)


def remember(job, plan, target):
    if plan.get("action") in {"fill", "select", "upload", "check"} and target:
        job.current.append((binding.bind(target), dict(plan)))


def static_job(page, runner, steps):
    from web_agent_runner import ActionPolicyGate
    from form_job import Job
    uploads = {str(i): step["files"] for i, step in enumerate(steps) if step["action"] == "upload"}
    allowed = {path for paths in uploads.values() for path in paths}
    values = {str(i): step.get("label", step.get("value", "")) for i, step in enumerate(steps)
              if step["action"] in {"fill", "select"}}
    return Job(runner, page, "", ActionPolicyGate(allowed_upload_files=allowed), values, uploads)


def remember_static(job, step, idx):
    if step["action"] in {"fill", "select", "upload"} and not any(
            plan.get("field_key") == str(idx) for _,plan in job.current):
        job.current.append(({}, dict(step, field_key=str(idx))))


def static_notes(job, verified, warnings):
    note = review_note(job)
    if note:
        warnings.append(note)
    return [name for name in verified if name not in job.unconfirmed]
