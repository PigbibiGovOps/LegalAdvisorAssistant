"""Drive a visible date picker using only its controls."""
from datetime import date
import re

import form_binding
import form_controls as dom

# Return fresh handles on every move. Exclude spillover days from adjacent months.
_PANEL = r"""field => {
    const r=field.getBoundingClientRect(), panels=[];
    const visible=n=>n.getClientRects().length && n.checkVisibility({checkVisibilityCSS:true,checkOpacity:true});
    const text=n=>(n.innerText||'').trim();
    const months=['一','二','三','四','五','六','七','八','九','十','十一','十二'];
    const number=s=>{s=s.replace(/[年月日]$/,''); return months.indexOf(s)+1 || Number(s)};
    for (const p of field.getRootNode().querySelectorAll('div,section,table,dialog,[role=dialog],[role=grid]')) {
        if (p.contains(field) || p.childElementCount===0 || !visible(p)) continue;
        const b=p.getBoundingClientRect();
        if (b.right<r.left || b.left>r.right || Math.min(Math.abs(b.top-r.bottom),Math.abs(b.bottom-r.top))>70) continue;
        const leaves=[...p.querySelectorAll('*')].filter(n=>!n.children.length && !n.closest('select') && visible(n));
        const days=leaves.filter(n=>/^(0?[1-9]|[12]\d|3[01])日?$/.test(text(n)) &&
            !n.closest('[disabled],[aria-disabled=true],.disabled,.other-month,.prev-month,.next-month,.outside,.off,.prevMonthDay,.nextMonthDay'));
        if (new Set(days.map(n=>number(text(n)))).size<24) continue;
        const header=text(p).match(/(\d{4})\s*(?:年|[-.\/])\s*(1[0-2]|0?[1-9])(?:\s*月|\b)/);
        const lists=[...p.querySelectorAll('select')].filter(visible);
        const labels=n=>[...n.options].map(o=>number(o.text.trim()));
        const yearList=lists.find(n=>labels(n).some(i=>i>=1000 && i<=9999));
        const monthList=lists.find(n=>labels(n).includes(1) && labels(n).includes(12));
        const year=yearList ? labels(yearList)[yearList.selectedIndex] : Number(header?.[1]);
        const month=monthList ? labels(monthList)[monthList.selectedIndex] : Number(header?.[2]);
        if (!year || !(month>=1 && month<=12)) continue;
        const result={year,month,yearList,monthList};
        for (const n of leaves) {
            const label=[text(n),n.title,n.getAttribute('aria-label'),n.getAttribute('class')].join(' ');
            if (/«|≪|<<|上年|上一年|prev.*year/i.test(label)) result.py=n;
            else if (/»|≫|>>|下年|下一年|next.*year/i.test(label)) result.ny=n;
            else if (/‹|←|<|上月|上个月|prev.*month/i.test(label)) result.pm=n;
            else if (/›|→|>|下月|下个月|next.*month/i.test(label)) result.nm=n;
        }
        for (const n of days) {
            const key='d'+number(text(n));
            result[key]=key in result ? null : n;
        }
        // Some pickers take the day only after a button of their own.
        for (let a=p; a && !a.contains(field) && !a.matches('body') && !result.ok; a=a.parentElement) {
            const ok=[...a.querySelectorAll('button,a,[role=button]')].filter(n=>visible(n) && /^(确定|确认|应用|Apply|OK)$/i.test(text(n)));
            if (ok.length===1) result.ok=ok[0];
        }
        if (!panels.some(other=>p.contains(other.p))) panels.push({p,result});
    }
    const inner=panels.filter(a=>!panels.some(b=>a!==b && a.p.contains(b.p)));
    return inner.length===1 ? inner[0].result : {};
}"""


MONTHS = "一 二 三 四 五 六 七 八 九 十 十一 十二".split()


def parse(value):
    match = re.fullmatch(r"(\d{4})\s*[-./年]?\s*(\d{1,2})\s*[-./月]?\s*(\d{1,2})日?", value.strip())
    if match:
        try:
            return date(*map(int, match.groups()))
        except ValueError:
            pass
    return None


def displays(node, wanted):
    text = node.input_value().strip()
    if parse(text) == wanted:
        return True
    match = re.fullmatch(r"(\d{1,2})[-./](\d{1,2})[-./](\d{4})", text)
    if not match:
        return False
    a, b, year = map(int, match.groups())
    return year == wanted.year and (a, b) in ((wanted.month, wanted.day), (wanted.day, wanted.month))


def panel(node):
    group = node.evaluate_handle(_PANEL)
    try:
        props = group.get_properties()
        if not props:
            return None
        return {k: v.json_value() if k in ("year", "month") else v.as_element() for k, v in props.items()}
    finally:
        group.dispose()


def move(view, wanted):
    years, months = wanted.year - view["year"], wanted.month - view["month"]
    if years:
        if view.get("yearList"):
            return view["yearList"], wanted.year
        arrow = view.get("ny" if years > 0 else "py")
        if arrow:
            return arrow, None
        months += 12 * years
    if months:
        if not years and view.get("monthList"):
            return view["monthList"], wanted.month
        return view.get("nm" if months > 0 else "pm"), None
    return view.get(f"d{wanted.day}"), None


def activate(control, number, policy):
    if not control or not dom.live(control) or not dom.safe(control, policy):
        return False
    if number is None:
        control.click(timeout=1000)
    else:
        labels = control.evaluate("n=>Array.from(n.options,o=>o.text.trim())")
        names = (str(number), MONTHS[number - 1] if number <= 12 else str(number))
        hits = [i for i, s in enumerate(labels) if s.rstrip("年月").strip().lstrip("0") in names]
        if len(hits) != 1:
            return False
        control.select_option(index=hits[0], timeout=1000)
    return True


def confirm(page, node, wanted, policy):
    button = (panel(node) or {}).get("ok")
    if not button or not activate(button, None, policy):
        return False
    page.wait_for_timeout(80)
    return displays(node, wanted)


def pick(page, item, value, policy):
    wanted, node = parse(value), item["_node"]
    if not wanted or not dom.safe(node, policy):
        return False
    if displays(node, wanted):
        return True
    view = panel(node)
    if not view:
        node.click(timeout=1500)
    seen = set()
    for _ in range(121):
        view = view or panel(node)
        if not view or (view["year"], view["month"]) in seen:
            return False
        current = view["year"], view["month"]
        seen.add(current)
        if not activate(*move(view, wanted), policy):
            return False
        page.wait_for_timeout(80)
        if not dom.live(node):
            node = dom.replacement(page, form_binding.bind(item))
        if not node:
            return False
        if current == (wanted.year, wanted.month):
            return displays(node, wanted) or confirm(page, node, wanted, policy)
        view = None
    return False
