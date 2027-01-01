#!/usr/bin/env python3
"""Automated regression & guardrail test suite for LegalAdvisorAssistant.

Verifies BOTH negative cases (gate MUST block real failure modes) and positive
cases (compliant packs, judicial court_online, womail & unified skill audit MUST pass).
"""
from __future__ import annotations

import isolated_home  # noqa: F401  (must stay first)
from contextlib import redirect_stderr, redirect_stdout
import io
import json
import os
import subprocess
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch
import zipfile
from pathlib import Path

import pymupdf as fitz
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT / "scripts"
SKILL_DIR = ROOT / "skills" / "legal-advisor"
GATE = SCRIPTS_DIR / "gate_check.py"
PACK = SCRIPTS_DIR / "pack_evidence.py"
sys.path.insert(0, str(SCRIPTS_DIR))
import build_pleading as bp
import gate_check
from law_checks import run_law_checks
import deadline_calc_checks
import pack_evidence


def run_gate_cli(*extra_args: str) -> tuple[int, dict]:
    cmd = [sys.executable, str(GATE), *extra_args, "--json"]
    res = subprocess.run(cmd, capture_output=True, text=True)
    data = json.loads(res.stdout)
    return res.returncode, data


def run_gate(*extra_args: str) -> tuple[int, dict]:
    buf = io.StringIO()
    with patch.object(sys, "argv", [str(GATE), *extra_args, "--json"]), redirect_stdout(buf):
        try:
            rc = gate_check.main()
        except SystemExit as exc:
            rc = exc.code if isinstance(exc.code, int) else 1
    return int(rc or 0), json.loads(buf.getvalue())


def run_pack(*extra_args: str) -> SimpleNamespace:
    out, err = io.StringIO(), io.StringIO()
    with patch.object(sys, "argv", [str(PACK), *extra_args]), redirect_stdout(out), redirect_stderr(err):
        try:
            rc = pack_evidence.main()
        except SystemExit as exc:
            if isinstance(exc.code, int):
                rc = exc.code
            else:
                if exc.code:
                    print(exc.code, file=err)
                rc = 1
    return SimpleNamespace(returncode=int(rc or 0), stdout=out.getvalue(), stderr=err.getvalue())


def make_pdf(path: Path, pages_text: list[str]) -> None:
    doc = fitz.open()
    for txt in pages_text:
        pg = doc.new_page()
        pg.insert_text((72, 72), txt, fontsize=11)
    doc.save(str(path))
    doc.close()


def make_docx(path: Path, text: str) -> None:
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body><w:p><w:r><w:t>{text}</w:t></w:r></w:p></w:body></w:document>"
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("word/document.xml", xml)


def make_dummy_file(path: Path, size_kb: int) -> None:
    path.write_bytes(b"\x00" * (size_kb * 1024))


def make_jpg(path: Path, w: int, h: int, noise: bool = False) -> None:
    if noise:
        raw = os.urandom(w * h * 3)
        im = Image.frombytes("RGB", (w, h), raw)
    else:
        im = Image.new("RGB", (w, h), (235, 240, 245))
    im.save(str(path), "JPEG", quality=85)


def run_pdf_checks(check, tmp):
    """Checks that read real PDFs. The deploy starts only this suite and a few others with PyMuPDF."""
    import paper_checks
    paper_checks.run(check, tmp)
    run_law_checks(check, tmp)
    deadline_calc_checks.run(check, tmp)


def run_tests() -> None:
    results: list[tuple[str, bool, str]] = []

    def check(name: str, cond: bool, detail: str = "") -> None:
        results.append((name, cond, detail))
        mark = "PASS" if cond else "FAIL"
        print(f"[{mark}] {name}" + (f" :: {detail}" if detail else ""))

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)

        # 1. Silent litigation isolation MUST block litigation mentions
        lit_txt = tmp / "lit.txt"
        lit_txt.write_text("本案虽经最高法再审裁定不属于行政诉讼受案范围，现举报如下。", encoding="utf-8")
        rc, out = run_gate_cli("--channel", "12389", "--doc", str(lit_txt), "--silent-litigation")
        check("NEG-1 静默隔离拦截涉诉词", rc == 1 and any("静默隔离" in e for e in out["errors"]), str(out["errors"]))

        # 2. Backtick / markdown residue MUST block (txt & docx)
        bt_txt = tmp / "bt.txt"
        bt_txt.write_text("工单号 `DEMO1234500001` 存在超期问题。", encoding="utf-8")
        rc, out = run_gate("--channel", "12389", "--doc", str(bt_txt))
        check("NEG-2 格式污染拦截反引号", rc == 1 and any("反引号" in e for e in out["errors"]), str(out["errors"]))

        bad_docx = tmp / "补充意见书.docx"
        make_docx(bad_docx, "原告**代理意见**如下，含未渲染星号与违规称谓。")
        rc, out = run_gate("--channel", "judicial", "--doc", str(bad_docx))
        check(
            "NEG-2b .docx格式与自诉称谓红线拦截",
            rc == 1 and any("星号" in e for e in out["errors"]) and any("称谓红线" in e for e in out["errors"]),
            str(out["errors"]),
        )

        # 3. Orphan signature page in PDF MUST block
        orphan_pdf = tmp / "orphan.pdf"
        doc = fitz.open()
        p1 = doc.new_page()
        p1.insert_text((72, 72), "Main body content page 1 " * 20, fontsize=11)
        p2 = doc.new_page()
        p2.insert_text((72, 72), "2026-12-09", fontsize=11)
        doc.save(str(orphan_pdf))
        doc.close()
        rc, out = run_gate("--channel", "print", "--doc", str(orphan_pdf))
        check("NEG-3 PDF孤行末页拦截", rc == 1 and any("孤行" in e for e in out["errors"]), str(out["errors"]))

        # 4. Forbidden litigation phone leaked into supervision body MUST block
        ph_txt = tmp / "ph.txt"
        ph_txt.write_text("举报人联系电话：18800001111，请书面回复。", encoding="utf-8")
        rc, out = run_gate("--channel", "12389", "--doc", str(ph_txt), "--forbid-phone", "18800001111")
        check("NEG-4 号码隔离拦截诉讼手机号", rc == 1 and any("号码隔离" in e for e in out["errors"]), str(out["errors"]))

        # 5. Missing written-only response clause MUST block when required
        nw_txt = tmp / "nw.txt"
        nw_txt.write_text("举报某单位超期办结工单，请依法核查。", encoding="utf-8")
        rc, out = run_gate("--channel", "12389", "--doc", str(nw_txt), "--require-written-clause")
        check("NEG-5 书面答复门禁拦截缺书面声明", rc == 1 and any("书面答复" in e for e in out["errors"]), str(out["errors"]))

        # 6. Dead/bounced gov email MUST block on womail & email
        ok_txt = tmp / "ok.txt"
        ok_txt.write_text("为留存书面记录，不便接听语音电话，请通过电子邮箱书面回复核查结果。", encoding="utf-8")
        dead_cfg = tmp / "channels_dead.json"
        cfg_data = json.loads((ROOT / "config" / "channels.json").read_text(encoding="utf-8"))
        cfg_data["dead_endpoints"] = {"dead@example.gov.cn": "已停用退信测试地址"}
        dead_cfg.write_text(json.dumps(cfg_data, ensure_ascii=False), encoding="utf-8")
        rc, out = run_gate("--channel", "womail", "--doc", str(ok_txt), "--to", "dead@example.gov.cn", "--config", str(dead_cfg))
        check("NEG-6 沃邮箱拦截声明式配置中的停用邮箱", rc == 1 and any("停用/退信" in e for e in out["errors"]), str(out["errors"]))

        # 7. Oversized email attachments (>1.55 MB) MUST block
        big_ev = tmp / "核心证据合订本.pdf"
        make_dummy_file(big_ev, 1600)
        rc, out = run_gate("--channel", "womail", "--doc", str(ok_txt), "--attachment", str(big_ev), "--to", "office@example.gov.cn")
        check("NEG-7 邮箱防退信体积拦截", rc == 1 and any("防退信" in e for e in out["errors"]), str(out["errors"]))

        # 8. 12388 PDF attachment AND >1 MB JPG total MUST block
        rc, out = run_gate("--channel", "12388", "--doc", str(ok_txt), "--attachment", str(big_ev))
        check("NEG-8a 12388拦截非图片PDF", rc == 1 and any("非图片" in e for e in out["errors"]), str(out["errors"]))
        big_jpg1 = tmp / "big1.jpg"
        big_jpg2 = tmp / "big2.jpg"
        make_jpg(big_jpg1, 1400, 1400, noise=True)
        make_jpg(big_jpg2, 1400, 1400, noise=True)
        rc, out = run_gate("--channel", "12388", "--doc", str(ok_txt), "--attachment", str(big_jpg1), "--attachment", str(big_jpg2))
        check("NEG-8b 12388拦截超大图片防断连", rc == 1 and any("12388" in e for e in out["errors"]), str(out["errors"]))

        # 9. Judicial court_online blocks internal lawyer risk notes and underscore prefixes
        bad_note = tmp / "律师风险告知书.pdf"
        make_pdf(bad_note, ["Internal risk memo"])
        bad_prefix = tmp / "01_证据材料.pdf"
        make_pdf(bad_prefix, ["Evidence"])
        rc, out = run_gate("--channel", "court_online", "--attachment", str(bad_note), "--attachment", str(bad_prefix))
        check(
            "NEG-9 人民法院在线服务拦截内部风险告知书与数字下划线前缀",
            rc == 1 and any("卷宗隔离" in e for e in out["errors"]) and any("命名规范" in e for e in out["errors"]),
            str(out["errors"]),
        )

        # 10. Skill PII audit MUST catch phone numbers and hardcoded user paths across .md and .py
        fake_skill = tmp / "fake_skill"
        fake_skill.mkdir()
        (fake_skill / "SKILL.md").write_text("联系人电话 13912345678", encoding="utf-8")
        (fake_skill / "leak.py").write_text('PATH = "/ho" "me/alice_real/.config/secret"\n'.replace('"/ho" "me/', '"/home/'), encoding="utf-8")
        rc, out = run_gate("--channel", "skill-audit", "--skill-dir", str(fake_skill))
        check(
            "NEG-10 Skill隐私审计拦截手机号与硬编码用户目录",
            rc == 1 and len(out["errors"]) >= 2,
            str(out["errors"]),
        )

        # 11. Real unified Skill directory MUST pass zero-PII audit
        rc, out = run_gate_cli("--channel", "skill-audit", "--skill-dir", str(SKILL_DIR))
        check("POS-1 统一legal-advisor技能目录零隐私审计", rc == 0, str(out["errors"]))

        # 12. End-to-end pack_evidence.py (email, 12388, court_online) -> gate_check.py MUST pass
        sample_pdf = tmp / "sample_ev.pdf"
        make_pdf(sample_pdf, ["Evidence page 1 " * 15, "Evidence page 2 " * 15])
        packed_pdf = tmp / "核心证据合订本.pdf"
        r1 = subprocess.run([sys.executable, str(PACK), "--mode", "email", "--input", str(sample_pdf), "--output", str(packed_pdf)], capture_output=True, text=True)
        check("POS-2a pack_evidence(email)打包成功", r1.returncode == 0 and packed_pdf.exists(), r1.stdout.strip() or r1.stderr.strip())
        rc, out = run_gate(
            "--channel", "womail",
            "--doc", str(ok_txt),
            "--attachment", str(packed_pdf),
            "--to", "office@example.gov.cn",
            "--silent-litigation",
            "--require-written-clause",
        )
        check("POS-2b 沃邮箱压缩包过门禁放行", rc == 0, str(out["errors"]))

        jpg_dir = tmp / "jpg12388"
        r2 = run_pack(
            "--mode", "12388",
            "--input", f"证据1.jpg={sample_pdf}:1",
            "--input", f"证据2.jpg={sample_pdf}:2",
            "--output", str(jpg_dir),
        )
        check("POS-3a pack_evidence(12388)拼图成功", r2.returncode == 0, r2.stdout.strip() or r2.stderr.strip())
        rc, out = run_gate(
            "--channel", "12388",
            "--doc", str(ok_txt),
            "--attachment", str(jpg_dir / "证据1.jpg"),
            "--attachment", str(jpg_dir / "证据2.jpg"),
            "--silent-litigation",
            "--require-written-clause",
        )
        check("POS-3b 12388轻量图片包过门禁放行", rc == 0, str(out["errors"]))

        court_pdf = tmp / "证据1 行政复议决定书.pdf"
        r3 = run_pack("--mode", "court_online", "--input", str(sample_pdf), "--output", str(court_pdf))
        check("POS-4a pack_evidence(court_online)高清打包成功", r3.returncode == 0 and court_pdf.exists(), r3.stdout.strip() or r3.stderr.strip())
        rc, out = run_gate("--channel", "court_online", "--doc", str(court_pdf), "--attachment", str(court_pdf))
        check("POS-4b 人民法院在线服务合规包过门禁放行", rc == 0, str(out["errors"]))

        # 13. Wrapped Chinese written-response clause across line breaks MUST still pass gate_check
        wrapped_txt = tmp / "wrapped_body.txt"
        wrapped_txt.write_text("因本人不便接听语音电\n话，为留存记录，请以书\n面回复核查结果。", encoding="utf-8")
        rc, out = run_gate(
            "--channel", "womail",
            "--doc", str(wrapped_txt),
            "--attachment", str(packed_pdf),
            "--to", "office@example.gov.cn",
            "--require-written-clause",
        )
        check("POS-5b 换行断词书面回复条款过门禁放行", rc == 0, str(out["errors"]))

        # 12309 slot readiness gate: blocks missing identity proof / application, passes split set
        p_bundle = tmp / "证据材料合订本.pdf"
        make_pdf(p_bundle, ["Administrative supervision evidence bundle."])
        rc_12309_bad, out_12309_bad = run_gate(
            "--channel", "12309",
            "--attachment", str(p_bundle),
        )
        check(
            "NEG-12309 仅传大合订本缺少独立申请书与身份证明被槽位门禁拦截",
            rc_12309_bad != 0
            and any("申请书" in e for e in out_12309_bad["errors"])
            and any("身份证明" in e for e in out_12309_bad["errors"])
            and any("相关法律文书" in w for w in out_12309_bad["warnings"]),
            f"errors={out_12309_bad['errors']} warnings={out_12309_bad['warnings']}",
        )

        p_app = tmp / "行政检察监督申请书.pdf"
        p_id = tmp / "申请人身份证明材料.pdf"
        p_judg = tmp / "原审行政判决书.pdf"
        make_pdf(p_app, ["Administrative supervision application text."])
        make_pdf(p_id, ["Applicant identity proof."])
        make_pdf(p_judg, ["Original judgment document."])
        rc_12309_ok, out_12309_ok = run_gate(
            "--channel", "12309",
            "--doc", str(p_app),
            "--attachment", str(p_id),
            "--attachment", str(p_judg),
        )
        check(
            "POS-12309 按栏位拆分申请书/身份证明/裁判文书通过门禁",
            rc_12309_ok == 0 and not out_12309_ok["warnings"],
            f"errors={out_12309_ok['errors']} warnings={out_12309_ok['warnings']}",
        )

        # 12309 slotted packer splits inputs into 4 slot PDFs and passes gate_check cleanly
        p_ev = tmp / "EMS签收记录.pdf"
        make_pdf(p_ev, ["EMS delivery receipt."])
        out_12309_dir = tmp / "pack_12309"
        res_p12309 = run_pack(
            "--mode",
            "12309",
            "--input",
            str(p_app),
            "--input",
            str(p_id),
            "--input",
            str(p_judg),
            "--input",
            str(p_ev),
            "--output",
            str(out_12309_dir),
        )
        slot_app = out_12309_dir / "监督申请书.pdf"
        slot_id = out_12309_dir / "申请人身份证明.pdf"
        slot_doc = out_12309_dir / "原审裁判及行政文书.pdf"
        slot_ev = out_12309_dir / "证据材料.pdf"
        rc_12309_pack, out_12309_pack = run_gate(
            "--channel", "12309",
            "--doc", str(slot_app),
            "--attachment", str(slot_id),
            "--attachment", str(slot_doc),
            "--attachment", str(slot_ev),
        )
        check(
            "POS-12309b pack_evidence(12309)自动分4槽打包并通过门禁零告警",
            res_p12309.returncode == 0
            and slot_app.is_file()
            and slot_id.is_file()
            and slot_doc.is_file()
            and slot_ev.is_file()
            and rc_12309_pack == 0
            and not out_12309_pack["warnings"],
            f"pack_rc={res_p12309.returncode} gate={out_12309_pack}",
        )

        # 14. build_pleading.resolve_heading_align auto-left-aligns numbered sub-headings
        left_cases = ["一、基本事实", "（一）程序违法", "(二) 实体认定错误", "1. 证据来源", "2、法律依据"]
        center_cases = ["事实与理由", "诉讼请求"]
        align_ok = all(
            bp.resolve_heading_align({"heading": h}, default_align="center") == "left" for h in left_cases
        ) and all(
            bp.resolve_heading_align({"heading": h}, default_align="center") == "center" for h in center_cases
        )
        check(
            "POS-PLEADING build_pleading 自动左对齐 一、/（一）/(二)/1. 编号小标题且保留顶层大节居中",
            align_ok,
            f"left={[bp.resolve_heading_align({'heading': h}, 'center') for h in left_cases]}",
        )

        run_pdf_checks(check, tmp)

    passed = sum(1 for _, ok, _ in results if ok)
    total = len(results)
    print(f"\nSUMMARY: {passed}/{total} tests passed")
    if passed != total:
        sys.exit(1)


if __name__ == "__main__":
    run_tests()
