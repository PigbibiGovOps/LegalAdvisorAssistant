"""Resolve a planned control on a new rendering of the same form."""
from web_agent_targets import observed_target


def bind(item):
    keys = ("tag", "type", "name", "el_id", "row", "placeholder", "aria", "text", "order", "picker")
    return {k: item.get(k) for k in keys if item.get(k)}


def exact(obs, key):
    same = [e for e in obs["elements"] if e.get("tag") == key.get("tag")
            and (e.get("type") or "") == key.get("type", "")]
    for k in ("row", "name", "el_id", "placeholder", "aria", "order"):
        if k in key:
            same = [e for e in same if e.get(k) == key[k]]
    # The caption is part of the identity. Only a picker may have replaced its prompt with the selected
    # text, and only if no control still carries the old caption.
    captioned = [e for e in same if (e.get("text") or "") == key.get("text", "")]
    if not captioned and key.get("picker") and any(key.get(k) for k in ("row", "name", "el_id")):
        captioned = same
    return captioned[0] if len(captioned) == 1 else None


def numbered(elements):
    groups = {}
    for e in elements:
        if e["tag"] in ("input", "textarea", "select", "div") and e["type"] not in ("checkbox", "radio"):
            groups.setdefault(tuple(bind(e).items()), []).append(e)
    for group in groups.values():
        if len(group) > 1:
            for i, e in enumerate(group):
                e["order"] = (i, len(group))
    return elements


def field_control(item):
    if item.get("type") in ("button", "submit", "reset", "image", "file", "password"):
        return False
    return item.get("tag") in ("input", "textarea", "select") or item.get("picker") or item.get("type") == "radio"


def by_key(obs, key, value=None):
    if not key:
        return None
    matches = [e for e in obs["elements"] if key in (e.get("row"), e.get("name"), e.get("el_id"),
               e.get("aria"), e.get("placeholder"), e.get("text")) and field_control(e)]
    if value is not None:
        matches = [e for e in matches if e.get("type") != "radio" or e.get("text") == str(value)]
    return matches[0] if len(matches) == 1 else None


def rebind(original, obs, step):
    if not isinstance(step, dict) or step.get("action") not in ("click", "select", "check", "fill", "upload"):
        return step
    old = observed_target(original, step)
    if not old:
        return step if step.get("action") == "select" or step.get("target_id", -1) == -1 else None
    current = exact(obs, bind(old))
    if not current and step["action"] == "select":
        current = by_key(obs, step.get("field_key"))
    if current and step["action"] == "click" and current.get("text") != old.get("text"):
        return None
    return dict(step, target_id=current["id"]) if current else None


def field_item(obs, plan, values):
    target = observed_target(obs, plan)
    if plan.get("action") != "select":
        return target
    key = plan.get("field_key")
    named = by_key(obs, key, values.get(key, plan.get("value")))
    if named:
        return named
    if target and target.get("list_owner") is None and target.get("tag") != "li" and target.get("role") not in ("listbox", "option"):
        return target
    ids = {e.get("list_owner") for e in ([target] if target else obs["elements"])} - {None, -1}
    return observed_target(obs, {"target_id": ids.pop()}) if len(ids) == 1 else None


def normalized(plan):
    if plan.get("action") != "click_at":
        return plan
    raw_xy = plan.get("click_xy")
    xy = (
        [raw_xy[0], raw_xy[1]]
        if plan.get("x") is None and isinstance(raw_xy, (list, tuple)) and len(raw_xy) == 2
        else [plan.get("x"), plan.get("y")]
    )
    if not all(type(v) in (float, int) and 0 <= v <= 1000 for v in xy):
        return {"action":"invalid"}
    return dict(plan, action="click", click_xy=xy, target_id=-1)
