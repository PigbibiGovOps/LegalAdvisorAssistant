"""Guangdong petition form fields and dropdown selection."""

_GD_CATEGORY_ALIASES: dict[str, str] = {
    "政务与组织人事": "党务政务",
    "卫生健康与医保": "劳动和社会保障",
    "人力资源和社会保障": "劳动和社会保障",
    "政法与公安": "政法",
    "消费者权益保护": "市场秩序",
    "医疗保障": "医疗和生育保险",
    "公安管理": "警务督察",
}


def _normalize_gd_category_token(raw: str) -> str:
    """Map legacy/approximate category labels to real ts.gdwsxf.gd.gov.cn dropdown labels."""
    tok = str(raw or "").strip()
    return _GD_CATEGORY_ALIASES.get(tok, tok)


def _infer_gd_petition_category(target_organ: str, summary: str, body_text: str) -> list[str]:
    """Infer a valid online petition category path from organ and subject keywords."""
    blob = f"{target_organ} {summary} {body_text}"
    if any(k in blob for k in ("医保", "医疗保险", "门诊", "报销")):
        return ["劳动和社会保障", "医疗和生育保险"]
    if any(k in blob for k in ("医院", "卫健", "公共卫生")):
        return ["卫生健康", "医政药政"]
    if any(k in blob for k in ("食品", "药品", "餐饮", "保健品")):
        return ["市场监管", "食品药品"]
    if any(k in blob for k in ("市场监管", "市监", "12315", "消费", "虚假宣传")):
        return ["市场监管", "市场秩序"]
    if any(k in blob for k in ("人社", "社保", "劳动", "欠薪", "公积金", "招聘")):
        return ["劳动和社会保障", "劳动关系"]
    if any(k in blob for k in ("公安", "派出所", "交警", "户籍", "治安")):
        return ["政法", "警务督察"]
    if any(k in blob for k in ("网信", "网络安全", "数据", "信息化")):
        return ["科技与信息产业", "信息化建设"]
    if any(k in blob for k in ("民政", "社会救助", "福利", "无障碍")):
        return ["民政与应急", "社会事务"]
    if any(k in blob for k in ("信访", "空白办结", "处理意见书", "政务公开", "信息公开", "12345")):
        return ["党务政务", "政务服务"]
    return ["党务政务", "政务服务"]


def petition_purpose_code(value):
    purpose_map = {
        "求决": "03",
        "求决具体问题": "03",
        "申诉": "02",
        "不服处理决定": "02",
        "举报": "04",
        "揭发控告": "04",
        "举报违纪行为": "04",
        "建议": "01",
        "人民建议": "01",
    }
    return purpose_map.get(str(value or "求决").strip(), "03")


def followup_payload(organ, summary, body, *, city: str = "", district: str = ""):
    return {
        "target_organ": organ, "summary": summary, "body_text": body,
        "city": city, "district": district, "category_path": ["党务政务", "政务服务"],
    }


# Helper to pick a Layui-rendered <select> option by text substring
def _select_layui_by_text(page, sel_id: str, text_target: str) -> bool:
    if not text_target:
        return False
    matched = page.evaluate(
        """([sid, target]) => {
            const sel = document.getElementById(sid);
            if (!sel) return null;
            const opt = Array.from(sel.options).find(o => o.value && (o.textContent || "").trim() === target)
                || Array.from(sel.options).find(o => o.value && (o.textContent || "").includes(target));
            return opt ? {val: opt.value, txt: opt.textContent.trim()} : null;
        }""",
        [sel_id, text_target],
    )
    if not matched:
        return False
    # Click Layui dropdown dd[lay-value=...] so Layui triggers form.on('select(...)') cascade!
    dd = page.locator(f"#{sel_id} + .layui-form-select dd[lay-value='{matched['val']}']").first
    if dd.count() > 0:
        sel_box = page.locator(f"#{sel_id} + .layui-form-select .layui-select-title").first
        if sel_box.count() > 0:
            sel_box.click()
            page.wait_for_timeout(250)
        dd.click()
        page.wait_for_timeout(900)
        return True
    return False


def _select_layui_fallback(page, sel_id: str, prefer_texts: tuple[str, ...] = ()) -> bool:
    """Ensure a visible required Layui <select> never stays on empty placeholder."""
    info = page.evaluate(
        """([sid, prefs]) => {
            const sel = document.getElementById(sid);
            if (!sel) return null;
            if (sel.value) return {already: true};
            const valid = Array.from(sel.options).filter(o => (o.value || "").trim() !== "");
            if (!valid.length) return null;
            for (const p of prefs) {
                const hit = valid.find(o => (o.textContent || "").trim() === p)
                    || valid.find(o => (o.textContent || "").includes(p));
                if (hit) return {val: hit.value, txt: hit.textContent.trim()};
            }
            return {val: valid[0].value, txt: valid[0].textContent.trim()};
        }""",
        [sel_id, list(prefer_texts)],
    )
    if not info or info.get("already"):
        return bool(info)
    dd = page.locator(f"#{sel_id} + .layui-form-select dd[lay-value='{info['val']}']").first
    if dd.count() > 0:
        sel_box = page.locator(f"#{sel_id} + .layui-form-select .layui-select-title").first
        if sel_box.count() > 0:
            sel_box.click()
            page.wait_for_timeout(250)
        dd.click()
        page.wait_for_timeout(900)
        return True
    return False



def fill_location(page, city_name, district_name, address_detail):
    # Step 2b: Location (city -> district -> detailed address)
    if city_name:
        _select_layui_by_text(page, "shi", city_name)
    dist_picked = False
    if district_name:
        for dist_sel in ("qu", "xian", "area"):
            if page.locator(f"#{dist_sel}").count() > 0 and _select_layui_by_text(page, dist_sel, district_name):
                dist_picked = True
                break
    if not dist_picked:
        pref_dists = ("市辖区",)
        for dist_sel in ("qu", "xian", "area"):
            if page.locator(f"#{dist_sel}").count() > 0 and _select_layui_fallback(page, dist_sel, pref_dists):
                break
    if address_detail:
        addr_el = page.locator("#address_detail").first
        if addr_el.count() > 0:
            addr_el.fill(address_detail)



def fill_category(page, cat_path):
    # Step 2c: Problem category cascade (#s1 -> #s2 -> #s3) with alias + required fallback
    cat_fallbacks = {
        "s1": ("党务政务", "其他"),
        "s2": ("政务服务", "其他"),
        "s3": ("其他",),
    }
    for idx, sel_id in enumerate(("s1", "s2", "s3")):
        if page.locator(f"#{sel_id}").count() == 0:
            continue
        picked = False
        if idx < len(cat_path) and cat_path[idx]:
            raw_tok = str(cat_path[idx]).strip()
            norm_tok = _normalize_gd_category_token(raw_tok)
            picked = _select_layui_by_text(page, sel_id, norm_tok)
            if not picked and norm_tok != raw_tok:
                picked = _select_layui_by_text(page, sel_id, raw_tok)
        if not picked:
            _select_layui_fallback(page, sel_id, cat_fallbacks.get(sel_id, ("其他",)))


def matches_choices(page, form):
    """A site fallback must never replace an approved district or category."""
    selected = page.evaluate("""() => {
        const choice = id => {
            const el = document.getElementById(id);
            return el?.value ? el.selectedOptions[0].textContent.trim() : '';
        };
        return {city: choice('shi'), district: choice('qu') || choice('xian') || choice('area'),
                categories: ['s1','s2','s3'].map(choice).filter(Boolean)};
    }""")
    return (selected["city"] == form["city"] and selected["district"] == form["district"]
            and selected["categories"] == form["categories"])
