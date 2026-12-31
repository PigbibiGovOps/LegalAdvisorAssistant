import isolated_home  # noqa: F401
import os
import json
from pathlib import Path
from unittest.mock import patch
import zipfile

import pymupdf as fitz
from PIL import Image

import approval_store
import build_pleading as bp
import case_state
import evidence_index
import gate_check
import intake_official_doc
import pack_evidence
import pleading_model
import proof_package
import proof_pages


def refused(fn, message=""):
    try:
        fn()
    except (ValueError, approval_store.ApprovalError) as exc:
        return message in str(exc)
    return False


def source(path):
    with fitz.open() as doc:
        for i in range(1, 4):
            doc.new_page().insert_text((40, 52), f"2026-02-0{i}")
        doc.save(path)


def packing(check, tmp):
    pdf = tmp / "source.pdf"
    source(pdf)
    dest = tmp / "bundle.pdf"
    for pages in ["0", "8", "2-4", "3-1,2", "2,2", "1-2,2", "2,", "1-999999999"]:
        spec = str(pdf) + ":" + pages
        check("Reject invalid pages before output " + pages,
              refused(lambda: pack_evidence.pack_lossless_pdf([spec], dest, "test")) and not dest.exists())
    spec = str(pdf) + ":3,1"
    pack_evidence.pack_lossless_pdf([spec], dest, "test")
    with fitz.open(dest) as doc:
        check("Exact caller page order", [p.get_text().strip() for p in doc] == ["2026-02-03", "2026-02-01"])
        swapped = [proof_pages.fingerprint(p) for p in doc][::-1]
        check("Same count, different order rejected", refused(lambda: proof_pages.verify(doc, swapped)))
    for call in [lambda: pack_evidence.pack_email_pdf([str(pdf)+":0"], dest, 900),
                 lambda: pack_evidence.pack_12388_jpgs(["page.jpg="+str(pdf)+":4"], tmp, 900),
                 lambda: pack_evidence.pack_12309_slots(["evidence="+str(pdf)+":2-1"], tmp)]:
        check("Other packing modes reject bad selections", refused(call))


def document():
    return dict(type="民事起诉状", court="示例法院", parties=["原告甲", "被告乙"], claims=["返还样本"],
                facts=["2026年2月3日收件，见{{证据1}}。另有约定。", "随后核对。"],
                signature="甲", date="2026年2月4日", signature_image=None,
                manifest=[dict(number=1, name="收条", proves="签收", source="source.pdf", source_pages=[3,1],
                               origin="来函", kind="original")])


def rendering(check, tmp):
    incomplete = dict(title="民事起诉状", blocks=[dict(heading="诉讼请求", paragraphs=["样本"])])
    out = tmp / "incomplete.docx"
    check("Default layout cannot discard blocks", refused(lambda: bp.build_docx(incomplete, out, None), "版式")
          and not out.exists() and refused(lambda: bp.build_html(incomplete, None), "版式"))
    data = dict(document(), evidence=["收条"])
    del data["manifest"]
    for field, label in dict(type="文书类型", court="法院", parties="当事人", claims="请求").items():
        spec = {k:v for k,v in data.items() if k != field}
        check("Missing " + field, refused(lambda: bp.build_html(spec, None), label))
    for field in ("facts", "evidence", "signature", "date"):
        spec = {k:v for k,v in data.items() if k != field}
        check("Optional " + field, bool(bp.build_html(spec, None)))
    legacy = dict(mode="narrative", title=data["type"], meta_lines=data["parties"],
                  blocks=[dict(heading="请求", paragraphs=["返还"]), dict(heading="事实与理由", paragraphs=["签收"])],
                  tables=[dict(caption="证据目录", headers=["材料"], rows=[["**收条**"]])],
                  closing=dict(recipient=data["court"], signature="甲", date=data["date"]))
    check("HTML table emphasis", "<strong>收条</strong>" in bp.build_html(legacy, None))
    if bp.Document:
        bp.build_docx(legacy, out, None)
        check("Word table emphasis", "**" not in gate_check.extract_text(out)
              and bp.Document(out).tables[0].cell(1,0).paragraphs[0].runs[0].bold)
        with patch.object(bp, "add_narrative_blocks_docx"):
            check("Word readback catches omission", refused(lambda: bp.build_docx(legacy, out, None), "成稿"))
    with patch.object(bp, "append_narrative_blocks_html"):
        check("HTML readback catches omission", refused(lambda: bp.build_html(legacy, None), "成稿"))
    with patch.object(bp, "resolve_chrome_bin", return_value="synthetic"), patch.object(bp.subprocess, "run") as run:
        run.return_value.returncode = 0
        check("PDF readback catches unrelated pages", refused(lambda: bp.build_pdf(legacy, tmp/"source.pdf", None)))


def make_word(path, text):
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("word/document.xml", f'<w:document xmlns:w="test"><w:p><w:t>{text}</w:t></w:p></w:document>')


def package(check, tmp, mode):
    spec, manifest = proof_package.prepare(dict(document(), mode=mode), tmp)
    checked = pleading_model.checked(spec)
    bundle, doc = tmp / "文书证据合订本.pdf", tmp / "文书.docx"
    proof_package.build_bundle(manifest, checked, bundle)
    if bp.Document:
        bp.build_docx(checked, doc, None)
    else:
        make_word(doc, checked.body)
    proof_package.finish(manifest, checked, [doc])
    html = bp.build_html(checked, None)
    check("One index and inline references " + mode, html.count("证据1《收条》第1至2页") == 2)
    def gate():
        return gate_check.evaluate_gates(channel="judicial", docs=[doc], attachments=[bundle])
    ok, errors, warnings = gate()
    check("Uncited facts warn once " + mode, ok and len(warnings)==1 and all(
        s in warnings[0] for s in ("另有约定","随后核对")), str(errors))
    store = approval_store.ApprovalStore(store_dir=tmp / "approvals")
    def create():
        return store.create(channel="judicial", target_label="示例法院", summary="样本",
                            payload=dict(docs=[str(doc)], attachments=[str(bundle)]), gate_report=dict(passed=True))
    record = create()
    show = lambda: approval_store.format_telegram_card(record)
    check("Owner sees the warning in the card", warnings[0] in show())
    for path in (tmp/"source.pdf", bundle, doc):
        original = path.read_bytes()
        path.write_bytes(original + b" ")
        check("Reject changed " + path.name, not gate()[0] and refused(create) and refused(show))
        path.write_bytes(original)
    check("Reject missing final attachment", not gate_check.evaluate_gates(channel="judicial", docs=[doc])[0])
    for text in ["证据7第99页","证据1第3页","证据1第2至3页","证据1 P99","证据1第99、2页","证据1第2至1页",
                 "被告的行为见证据7","被申请人不答复，证据7可以证明","我方提交的证据7"]:
        check("Reject mismatched citation " + text, refused(lambda: proof_package.reconcile(text, manifest["exhibits"])))


    for text in ["证据1《其他》","2026年2月2日","2026-02-01见证据1第1页","卷宗第99页","被告证据9",
                 "附件证据7份","被告提交的证据9不予认可","对方当庭出示的证据9与本案无关","被申请人的证据9",
                 "见证据1，另见判决书第99页"]:
        check("No definite contradiction " + text, not refused(lambda: proof_package.reconcile(text, manifest["exhibits"])))


def pdf_checks(check, tmp):
    spec, manifest = proof_package.prepare(document(), tmp)
    checked = pleading_model.checked(spec)
    path = tmp / "样本.pdf"
    bundle = tmp / "样本证据合订本.pdf"
    proof_package.build_bundle(manifest, checked, bundle)
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_textbox((45,45,550,700),checked.body, fontname="china-s", fontsize=12)
        page.insert_text((250,820),"第 1 页", fontname="china-s")
        doc.save(path)
    pleading_model.check_pdf(checked, path)
    proof_package.finish(manifest, checked, [path])
    def gate(config=None):
        return gate_check.evaluate_gates(channel="court_online", docs=[path], attachments=[bundle],
                                         config_path=config)[0]
    check("Real Chinese PDF with footer agrees with the model", gate())
    config = tmp/"limits.json"
    rules = gate_check.load_channel_config()
    rules["channels"]["court_online"]["max_pages"] = 1
    config.write_text(json.dumps(rules))
    check("Only configured PDF page limits apply", not gate(config))
    rec = dict(channel="web_portal", payload=dict(field_values={"经过":"见证据1第99页"},
               upload_map={"文书":[str(path)],"材料":[str(bundle)]}))
    import proof_review
    check("Inline reference checked against actual web uploads", refused(lambda:proof_review.approval(rec)))
    rec["payload"]["field_values"]["经过"]="见证据1第1页"
    check("Matching web uploads and citation", bool(proof_review.approval(rec)))
    rec["payload"]["upload_map"].pop("材料")
    rec["payload"]["attachments"] = [str(bundle)]
    check("Unsent attachments do not count", refused(lambda:proof_review.approval(rec)))


def receipts(check, tmp):
    store = case_state.CaseStateStore(tmp/"state")
    store.create(case_id="fixture", title="示例")
    for i, channel in enumerate(["womail","platform","mail_registered"], 1):
        src = tmp / f"incoming{i}.txt"
        src.write_text("identical bytes")
        intake_official_doc.intake_official_document(case_id="fixture", file_paths=[src], doc_type="other",
            service_date=f"2026-01-0{i}", delivery_channel=channel, tracking_no=f"track{i}", doc_title=f"样本{i}",
            cases_root=tmp, state_dir=store.base_dir, index_dir=tmp/"index")
    indexed, = evidence_index.load_index(tmp/"index/fixture.json")
    recorded, = store.get("fixture")["evidence"]
    history = recorded["acquisitions"]
    check("All receipts share one content identity", indexed["path"] == recorded["path"]
          and indexed["acquisitions"] == history and len(history)==3
          and history[1]["source"]=="platform" and history[-1]["tracking_no"]=="track3"
          and history[0]["original_name"]=="incoming1.txt" and history[1]["received_at"]=="2026-01-02"
          and all(Path(h["archive_path"]).is_file() for h in history))


def enhanced(check, tmp):
    import enhance_scan_pdf
    image = tmp / "sample.png"
    Image.new("RGB",(240,180),"white").save(image)
    copy = tmp / "scan.pdf"
    enhance_scan_pdf.build_a4_pdf([image], copy, deskew=False)
    result = evidence_index.index_paths([copy],index_path=tmp/"scans.json")
    row = dict(document()["manifest"][0], source=copy.name, source_pages=[1])
    check("Enhanced scan retains parent identity and is labelled a copy",
          result["entries"][0]["is_copy"] and result["entries"][0]["source_hashes"]==[evidence_index.sha256_file(image)]
          and proof_package.exhibits([row], tmp)[0]["kind"]=="copy")


def run(check, tmp):
    tmp = tmp / "papers"
    tmp.mkdir()
    with patch.dict(os.environ, LEGAL_CASES_DIR=str(tmp)):
        packing(check, tmp)
        rendering(check, tmp)
        import ordinary_papers
        ordinary_papers.run(check, tmp)
        for text in ("民事起诉状", "证据目录 证据7第99页", "民事起诉状 证据7第99页"):
            doc = tmp / "bad.docx"
            make_word(doc, text)
            check("No manifest " + text, gate_check.evaluate_gates(channel="court_online", docs=[doc])[0])
        for mode in ("narrative","tabular"):
            package(check, tmp, mode)
        pdf_checks(check, tmp)
        receipts(check, tmp)
