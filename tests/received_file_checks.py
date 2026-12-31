"""Files the owner sends end up in the right case, and none is forgotten. Synthetic data only."""
import json
import os
from pathlib import Path
import time
from unittest.mock import patch

import case_state as cs
import daily_review
import phone_messages as phone
import received_files as received


def run(check, tmp):
    root = tmp / "received"
    env = dict(ADVISOR_WORKSPACE=str(root / "ws"), LEGAL_CASES_DIR=str(root / "cases"), ADVISOR_INBOX_DIR=str(root / "ws/inbox"),
               LEGAL_CASE_STATE_DIR=str(root / "cases/案件状态"))
    inbox = root / "ws/inbox"
    inbox.mkdir(parents=True)
    with patch.dict(os.environ, env):
        store = cs.CaseStateStore()
        for key, title in (("a", "某甲诉某乙公司"), ("b", "某甲诉某丙公司")):
            store.create(case_id=key, title=title)
        _filing(check, store, inbox)
        _leftovers(check, store, inbox)
        _old_records(check, store, inbox)


def _put(inbox, name, text, days=0):
    path = inbox / name
    path.write_text(text)
    os.utime(path, (time.time() - days * 86400,) * 2)
    return path


def _hashes(store, case):
    return [row["sha256"] for row in store.get(case)["evidence"]]


def _filing(check, store, inbox):
    pay = _put(inbox, "1_x_photo.jpg", "pay")
    first = received.file("a", [pay], "付款凭证")
    again = received.file("a", [pay], "付款凭证")
    copy = Path(first["files"][0])
    check("RF copied into the case, the received file stays", copy.read_text() == "pay" and pay.read_text() == "pay"
          and copy.parent.name == "委托人提供材料" and copy.name == "付款凭证.jpg" and not copy.stat().st_mode & 0o222)
    check("RF filing twice changes nothing", again["files"] == first["files"] and len(_hashes(store, "a")) == 1)
    moved = received.file("b", [pay], "付款凭证")
    check("RF a wrong case is corrected without a trace there", not copy.exists() and not _hashes(store, "a")
          and len(_hashes(store, "b")) == 1 and Path(moved["files"][0]).is_file() and pay.is_file())
    back = received.file("a", [pay], "付款凭证")
    check("RF and back again", Path(back["files"][0]).is_file() and _hashes(store, "a") and not _hashes(store, "b"))
    pages = [_put(inbox, f"{n}_x_photo.jpg", str(n)) for n in (2, 3)]
    several = received.file("a", pages, "../聊天记录")
    check("RF several pages keep their order inside the case folder", [Path(p).read_text() for p in several["files"]] == ["2", "3"]
          and {Path(p).parent for p in several["files"]} == {Path(back["files"][0]).parent})
    outside = inbox.parent / "secret.txt"
    outside.write_text("x")
    refused = []
    for case, path in (("a", outside), ("a", inbox / "../secret.txt"), ("none", pay)):
        try:
            received.file(case, [path], "材料")
        except (ValueError, OSError, cs.CaseStateError):
            refused.append(path)
    check("RF only received files and known cases", len(refused) == 3)


def _leftovers(check, store, inbox):
    old, meme = _put(inbox, "4_x_receipt.pdf", "old", 2), _put(inbox, "5_x_photo.jpg", "meme", 2)
    _put(inbox, "6_x_photo.jpg", "today")
    _put(inbox, "7_x_photo.jpg", "long ago", 40)
    _put(inbox, "8_x_file_1.oga", "voice", 2)
    check("RF only files of the last days wait", received.unfiled() == [str(old), str(meme)], received.unfiled())
    received.skip([meme])
    check("RF a file without a case is settled", received.unfiled() == [str(old)])
    material = json.loads(daily_review.prompt(dict(review=time.time(), history=[]), inbox.parent, None))
    check("RF the morning review sees what is left", material["没归案的来件"] == [str(old)])
    received.file("b", [old], "收据")
    check("RF filed files no longer wait", received.unfiled() == [])
    ask = dict(case="来件", idea="两张照片", outcome="question", message="有两张照片我分不清是哪件案子的，是停车费那件吗？")
    check("RF one question about unclear files is allowed", daily_review.parse(json.dumps(ask)) == ask
          and not daily_review.parse(json.dumps(dict(ask, case="a"))))
    earlier = [dict(ask, message="有一张收据分不清是哪件案子的，是租房那件吗？")]
    check("RF new files may be asked about later, the same question not", not daily_review.overlaps(ask, earlier, [])
          and daily_review.overlaps(ask, [ask], []))
    note = phone.render([dict(message_id=1, attachment="inbox/x.jpg", caption="")])
    check("RF the adviser is told to file attachments", "received_files.py" in note
          and "received_files.py" not in phone.render([dict(message_id=1, text="你好")]))


def _old_records(check, store, inbox):
    """Records from before the evidence index name files in plain words, as one text, or without a hash."""
    fine = []
    for number, old in enumerate((["/x/付款截图.png", {"label": "合同"}], "口头约定", {"e1": {"path": "/x/合同.pdf"}}, None)):
        case = store.create(case_id=f"old{number}", title="某甲诉某丁公司")
        path = store.base_dir / f"old{number}.json"
        path.write_text(json.dumps(dict(case, evidence=old), ensure_ascii=False))
        late = _put(inbox, f"9{number}_x_photo.jpg", f"old{number}", days=3)
        waiting = str(late) in received.unfiled()
        received.file(f"old{number}", [late], "照片")
        rows = store.get(f"old{number}")["evidence"]
        fine.append(waiting and str(late) not in received.unfiled() and len(rows) == len(old or []) + 1 if not isinstance(old, str)
                    else waiting and [row.get("label") for row in rows] == ["口头约定", "照片"])
        received.file("a", [late], "照片")
        fine.append(len(store.get(f"old{number}")["evidence"]) == len(rows) - 1)
    check("RF old case records are read, extended and kept", all(fine))
