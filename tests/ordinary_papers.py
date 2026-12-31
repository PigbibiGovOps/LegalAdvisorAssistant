import isolated_home  # noqa: F401
import io
import json
from contextlib import redirect_stderr
import subprocess
import sys
from unittest.mock import patch

import pymupdf
from PIL import Image

import approval_store
import build_pleading as bp
import gate_check
import pleading_model as model
import proof_package
import proof_review
from paper_checks import refused, make_word

para="2026年1月5日，申请人在被申请人处购买电饭煲一台，付款399元。次日发现内胆开裂，多次联系均未得到处理。"*3
end=dict(recipient="青禾市云岭区人民法院",signer_label="具状人：",signature="李四",date="2026年3月2日")
P=["申请人：李四，男，1990年1月1日出生，住青禾市云岭区示例路1号。","被申请人：松石公司，住所地青禾市。"]
D={
 "民事上诉状":dict(title="民事上诉状",mode="narrative",meta_lines=P,blocks=[dict(heading="上诉请求",paragraphs=["一、撤销一审判决。","二、改判支付**399元**。"]),dict(heading="事实与理由",paragraphs=[para]*12)],closing=end),
 "情况说明":dict(title="情况说明",mode="narrative",lead_paragraphs=["本人李四，就材料中地址不一致一事说明如下：",para,"以上情况属实。"],closing=dict(end,signer_label="说明人：")),
 "补充意见书":dict(title="补充意见书",mode="narrative",meta_lines=P,blocks=[dict(heading="一、关于收货时间",paragraphs=[para]),dict(heading="二、关于检测结论",paragraphs=[para])],closing=end),
 "免交诉讼费申请书":dict(title="免交诉讼费用申请书",mode="narrative",meta_lines=P[:1],blocks=[dict(heading="申请事项",paragraphs=["免交本案诉讼费用。"]),dict(heading="申请理由",paragraphs=[para])],closing=end),
 "撤诉申请书":dict(title="撤诉申请书",mode="narrative",meta_lines=P,lead_paragraphs=["因双方已和解，现申请撤回起诉。"],closing=end),
 "授权委托书":dict(title="授权委托书",mode="narrative",meta_lines=["委托人：李四。","受托人：王五。"],lead_paragraphs=["现委托王五在本案中作为我的诉讼代理人，代理权限为一般代理。"],closing=dict(end,signer_label="委托人：")),
 "质证意见":dict(title="质证意见",mode="narrative",meta_lines=P,blocks=[dict(heading="对被告证据1的意见",paragraphs=["真实性认可，关联性不认可。"])],closing=end),
 "投诉举报信":dict(title="投诉举报信",mode="narrative",meta_lines=P,blocks=[dict(heading="投诉事项",paragraphs=["退款399元。"]),dict(heading="经过",paragraphs=[para])],closing=dict(end,recipient="示例市市场监督管理局",signer_label="投诉人：")),
 "证据目录":dict(title="证据目录",mode="narrative",meta_lines=P,tables=[dict(caption="证据目录",headers=["序号","证据名称","证明目的"],rows=[["1","付款截图","付款399元"],["2","照片","内胆开裂"]])],closing=dict(end,signer_label="提交人：")),
 "管辖权异议":dict(title="管辖权异议申请书",mode="narrative",meta_lines=P,blocks=[dict(heading="请求事项",paragraphs=["将本案移送示例区人民法院。"]),dict(heading="事实和理由",paragraphs=[para])],closing=end),
 "民事起诉状表格":dict(title="民事起诉状",mode="tabular",sections=[dict(header="当事人信息",rows=[dict(label="原告",lines=["李四，男"]),dict(label="被告",lines=["松石公司"])]),dict(header="诉讼请求和依据",rows=[dict(label="诉讼请求",lines=["返还399元"])]),dict(header="事实和理由",rows=[dict(span=2,lines=[para])])],closing=end),
}


def extra():
    def paper(title, **kw):
        return dict(title=title, mode="narrative", **kw)
    blank = dict(signature_image=False, signer_label="本人签名：", date="    年  月  日")
    return [
        paper("送达地址确认书", lead_paragraphs=["同意电子送达。"], closing=blank),
        paper("和解协议", lead_paragraphs=["甲乙双方达成和解。"], closing=[
            dict(blank, signer_label=label) for label in ("甲方：", "乙方：")]),
        paper("律师函回复", subtitle="关于样本", meta_indent=False, meta_lines=["致示例单位："],
              post_blocks=[dict(heading="答复", align="left", paragraphs=["已收到来函。"])]),
        paper("公开信", font_style="song", lead_paragraphs=["欢迎参加座谈。"]),
        paper("行政复议申请书", lead_paragraphs=["致示例市政府：", "申请人甲恳请撤销该决定。"], closing=blank),
        paper("保全申请书", lead_paragraphs=["申请人甲现申请查封样本物品。"], closing=dict(recipient="示例法院")),
        paper("财产清单", tables=[dict(headers=["编号","名称"], col_widths_pct=[20,80], rows=[[1,"纸张"],[2]])]),
        dict(title="民事答辩状", sections=[dict(header="当事人信息", rows=[dict(label="答辩人",lines=["甲"])] )],
             continuation=dict(title="答辩续页", blocks=[dict(paragraphs=["对金额有异议。"])]), closing=end),
    ]


def ordinary(check, tmp):
    for spec in [*D.values(), *extra()]:
        html = bp.build_html(spec, None)
        title = spec["title"]
        path = tmp / (title + ".docx")
        if bp.Document:
            bp.build_docx(spec, path, None)
        check("Legacy rendering " + title, title in html and (not bp.Document or title in gate_check.extract_text(path)))
        if title == "和解协议":
            check("Both handwritten blocks", all(s in html for s in ("甲方：___","乙方：___","    年  月  日"))
                  and (not bp.Document or gate_check.extract_text(path).count("____")>=2))


def integrity(check, tmp):
    spec = dict(D["撤诉申请书"], filename_stem="样本", draft=False, empty=None, extra="", duplicate="撤诉申请书")
    notes = io.StringIO()
    with redirect_stderr(notes):
        bp.build_html(spec, None)
    check("Extra duplicate named", "duplicate" in notes.getvalue())
    check("Lost extra text named", refused(lambda: bp.build_html(dict(spec, supplement="尚有一项请求。"), None), "supplement"))
    for override, label in [(dict(title=""), "标题"), (dict(meta_lines=[],lead_paragraphs=[]), "正文"),
                            (dict(lead_paragraphs=["曾有争议。"]), "请求"), (dict(closing={}), "法院")]:
        check("Missing " + label, refused(lambda: bp.build_html(dict(spec, duplicate=None, **override), None), label))
    malformed = tmp/"missing.json"
    malformed.write_text(json.dumps(dict(spec, lead_paragraphs=[], duplicate=None)))
    proc = subprocess.run([sys.executable,bp.__file__,"--input",str(malformed),"--output-dir",str(tmp),"--skip-pdf"],
                          capture_output=True, text=True)
    check("CLI refusal is one line", proc.returncode==1 and len((proc.stdout+proc.stderr).splitlines())==1
          and "请求" in proc.stderr and "Traceback" not in proc.stderr)


def readback(check, tmp):
    spec = dict(title="说明", mode="narrative", lead_paragraphs=["一、支付**３９９元**。再付费用。", "office sample"],
                tables=[dict(headers=["项目","金额"],rows=[["退款",399],["利息",2]])])
    doc = model.checked(spec)
    actual = "说明\n• 再付费用。\n1. 支付3\u200b99元。\noﬃce sam-\nple\n金额项目\n399\n2\n利息退款" + "项目金额"*20
    model.compare(doc, actual, False)
    check("Missing sentence reported", refused(lambda:model.compare(doc,actual.replace("再付费用。",""),False),"再付费用。"))
    check("Foreign text", refused(lambda:model.compare(doc,actual+"无关内容"*20,False),"多出"))
    repeated = model.checked(dict(title="说明", mode="narrative", lead_paragraphs=["支付。"]*2))
    check("Count repeated sentences", refused(lambda:model.compare(repeated,"说明支付。",False),"支付。"))
    with patch.object(gate_check, "extract_docx_text", side_effect=OSError), redirect_stderr(io.StringIO()) as notes:
        if bp.Document:
            bp.build_docx(spec,tmp/"readback.docx",None)
        model.check_pdf(doc, tmp/"unreadable.pdf")
    check("Unavailable extraction is a note", "无法读回" in notes.getvalue())


def sources(check, tmp):
    image = tmp/"ticket.png"
    Image.new("RGB",(72,72),"gray").save(image)
    scan = tmp/"ticket.pdf"
    with pymupdf.open() as doc:
        page = doc.new_page()
        page.insert_image(page.rect,filename=str(image))
        doc.save(scan)
    dest = tmp/"扫描件证据合订本.pdf"
    spec = dict(D["情况说明"], manifest=[dict(number=i,source=p.name) for i,p in enumerate((image,scan),1)])
    data, package = proof_package.prepare(spec,tmp)
    checked = model.checked(data)
    proof_package.build_bundle(package,checked,dest)
    output = tmp/"扫描件.docx"
    if bp.Document:
        bp.build_docx(checked,output,None)
    else:
        make_word(output,checked.body)
    proof_package.finish(package,checked,[output])
    record = dict(channel="judicial",payload=dict(docs=[str(output)], attachments=[str(dest)]))
    check("Image and scan without proves reach approval", "证明目的" in proof_review.approval(record))
    with pymupdf.open(dest) as doc:
        check("Image and scan bundled", len(doc)==2 and all(page.get_images() for page in doc))
    store = approval_store.ApprovalStore(store_dir=tmp / "scan-approvals")
    def preview(path, attachments):
        rec = store.create(channel="judicial", target_label="示例法院", summary="说明",
                           payload=dict(docs=[str(path)], attachments=list(map(str,attachments))),
                           gate_report=dict(passed=True))
        return approval_store.format_telegram_card(rec)
    check("Image and scan on the card", "证明目的" in preview(output, [dest]))
    check("Original attachments instead of bundle", "证明目的" in preview(output, [scan,image]))
    standalone = tmp/"单独意见.docx"
    make_word(standalone,"质证意见，见证据9。")
    check("Standalone card without manifest", "证据编号" in preview(standalone, []))
    check("Unknown attached exhibit", refused(lambda:proof_review.inspect([output,dest],["证据3"]),"证据3"))


def run(check, tmp):
    ordinary(check,tmp)
    integrity(check,tmp)
    readback(check,tmp)
    sources(check,tmp)
