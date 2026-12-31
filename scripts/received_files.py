#!/usr/bin/env python3
"""Put files the owner sent into the folder of their case. The adviser decides which case, this keeps the books."""
import argparse
import json
import os
from pathlib import Path
import sys
import time

import case_state as cs
import evidence_index as ei
import intake_official_doc as intake
import originals
import trusted_files as files

FOLDER = "委托人提供材料"
VOICE = {".oga", ".ogg", ".opus"}
DAY = 86400


def inbox():
    return files.local_path(originals.roots()["inbox"])


def _store(state_dir=None):
    return cs.CaseStateStore(state_dir) if state_dir else cs.CaseStateStore()


def _book(store):
    path = store.base_dir / "来件归档.json"
    return path, originals.cached(path)


def _write(store, change):
    path, _ = _book(store)
    with files.file_lock(path):
        data = originals.cached(path)
        change(data)
        files.write_json(path, data)


def _received(raw):
    path = files.local_path(Path(raw).expanduser().absolute())
    if not path.is_relative_to(inbox()) or not files.is_file(path):
        raise ValueError(f"收件箱里没有这个文件：{Path(raw).name}")
    return path


def unfiled(now=None, state_dir=None, older=DAY, newer=14 * DAY):
    """Files of the last two weeks that belong to no case yet, oldest first."""
    now, store = now or time.time(), _store(state_dir)
    known = set(_book(store)[1])
    known.update(row.get("sha256") for case in store.iter_cases() for row in case.get("evidence", []))
    rows = {}
    for rel in originals.walk(inbox()):
        path = inbox() / rel
        age = now - files.file_stat(path).st_mtime
        if older <= age <= newer and path.suffix.lower() not in VOICE:
            digest = ei.sha256_file(path)
            if digest not in known:
                rows.setdefault(digest, (-age, str(path)))
    return [path for _, path in sorted(rows.values())]


@cs.locked_change
def _forget(store, case_id, digest):
    data = store.get(case_id)
    data["evidence"] = [row for row in data["evidence"] if row.get("sha256") != digest]
    store._write(data)
    index = store.base_dir / "证据索引" / f"{case_id}.json"
    with files.file_lock(index):
        rows = [row for row in ei.load_index(index) if row.get("sha256") != digest]
        files.write_json(index, {"version": 1, "entries": rows})


def _withdraw(store, digest, previous):
    """Filed under the wrong case before: take the copy and its entry out there. The received file stays."""
    copy = Path(previous.get("path") or "")
    if copy.name and files.is_file(copy) and copy.parent.name == FOLDER:
        with files.directory_fd(copy.parent) as folder:
            os.unlink(copy.name, dir_fd=folder)
    _forget(store, previous["case_id"], digest)


def file(case_id, paths, name, state_dir=None, cases_root=None):
    store = _store(state_dir)
    case = store.get(case_id)
    root = Path(cases_root or files.cases_dir())
    label = intake._safe_name(name, max_len=40)
    folder = intake.case_folder(root, case) / FOLDER
    sources = [_received(path) for path in paths]
    done = []
    for index, source in enumerate(sources, 1):
        digest = ei.sha256_file(source)
        previous = _book(store)[1].get(digest) or {}
        if previous.get("case_id") == case_id and files.is_file(Path(previous["path"])):
            done.append(previous["path"])
            continue
        copy = intake.archive_file(source, folder, label, index, len(sources) > 1, checked=False)
        intake._index_documents(store, case_id, [copy], label, store.base_dir / "证据索引", None)
        if previous.get("case_id") and previous["case_id"] != case_id:
            _withdraw(store, digest, previous)
        _write(store, lambda data: data.update({digest: dict(case_id=case_id, path=str(copy), name=label)}))
        done.append(str(copy))
    return dict(ok=True, case=case.get("title") or case_id, folder=str(folder), files=done)


def skip(paths, state_dir=None):
    store = _store(state_dir)
    digests = [ei.sha256_file(_received(path)) for path in paths]
    _write(store, lambda data: [data.setdefault(digest, dict(skipped=True)) for digest in digests])
    return dict(ok=True, skipped=len(digests))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("list", help="还没归到案件的来件")
    add = sub.add_parser("file", help="复制到案件文件夹并登记，归错了换个案件再执行一次")
    add.add_argument("--case-id", required=True)
    add.add_argument("--name", required=True, help="材料名，例如：付款凭证")
    add.add_argument("--file", action="append", required=True)
    drop = sub.add_parser("skip", help="与案件无关，不用归档")
    drop.add_argument("--file", action="append", required=True)
    args = parser.parse_args()
    try:
        result = (unfiled(older=0) if args.action == "list" else skip(args.file) if args.action == "skip"
                  else file(args.case_id, args.file, args.name))
    except (cs.CaseStateError, OSError, ValueError) as exc:
        result = dict(ok=False, error=str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if isinstance(result, list) or result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
