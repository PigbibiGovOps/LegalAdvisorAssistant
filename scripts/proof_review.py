"""Reconcile known exhibits with the material actually being submitted."""
import json
from pathlib import Path

import approval_files
from approval_codes import ApprovalError
import pleading_model as model
import proof_package as proof
import trusted_files


def manifests(paths, opener, notes):
    seen = set()
    for path in paths:
        if path.suffix.lower() not in (".pdf", ".docx"):
            continue
        original = approval_files.original_input(path)
        stem = original.stem.removesuffix("证据合订本")
        candidate = original.with_name(stem + ".manifest.json")
        if candidate in seen or not trusted_files.is_file(candidate):
            continue
        seen.add(candidate)
        try:
            with opener(candidate) as stream:
                package = json.load(stream)
            if isinstance(package, dict) and package.get("exhibits"):
                yield candidate.parent, package
        except (OSError, ValueError, ApprovalError):
            notes.append("证据清单没能读到，请核对附件。")


def document_text(path):
    from gate_check import extract_text
    try:
        return extract_text(path)
    except Exception:
        return ""


def attached(package, files, opener, notes, digests):
    rows = package["exhibits"]
    outputs = package.get("outputs", {})
    bundle = package.get("bundle")
    for name, digest in {**outputs, bundle:package.get("bundle_sha256")}.items():
        if name in files and digest and proof.sha(files[name].read_bytes()) != digest:
            raise proof.Contradiction(f"《{name}》在核对后已改变。")
    supplied = []
    for row in rows:
        try:
            proof.source_data(row, opener)
        except (OSError, ApprovalError, KeyError):
            notes.append("有证据原件暂时读不到，请核对附件。")
        if not row.get("proves"):
            notes.append(f"证据{row['number']}还没写证明目的。")
        if bundle in files or row.get("sha256") in digests or package.get("bundle_sha256") in digests:
            supplied.append(row)
    return supplied


def verify(package, files, opener, notes, digests):
    rows = attached(package, files, opener, notes, digests)
    outputs = package.get("outputs", {}).keys() & files.keys()
    if not outputs:
        return rows
    checked = model.checked(package["document"], signed=package.get("signed", False))
    if not rows and any(proof.CITE.search(model.compact(v)) for v in checked.parts):
        raise proof.Contradiction("文中引用了证据，请附上对应的材料。")
    warning = proof.review(checked, rows)
    if warning:
        notes.append(f"{warning}还没标明对应的证据，提交前请再看一下。")
    # The output digest covers the exact bytes read back by the builder.
    return rows


def packages_for(files, opener, notes):
    packages, skip = [], set()
    found = list(manifests(files, opener, notes))
    digests = {proof.sha(path.read_bytes()):path for path in files} if found else {}
    for parent, package in found:
        local = {p.name:p for p in files if approval_files.original_input(p).parent == parent}
        try:
            rows = verify(package, local, opener, notes, digests)
            for row in rows:
                if row.get("sha256") in digests:
                    skip.add(digests[row["sha256"]])
            if package.get("bundle_sha256") in digests:
                skip.add(digests[package["bundle_sha256"]])
        except proof.Contradiction:
            raise
        except (KeyError, TypeError, AttributeError, OSError, ValueError, ApprovalError):
            notes.append("清单有些内容没能核对，请查看附件。")
            continue
        packages.append(rows)
        skip.update(local[n] for n in [package.get("bundle"), *package.get("outputs", {})] if n in local)
    return packages, skip


def review(files, texts, opener):
    notes = []
    packages, skip = packages_for(files, opener, notes)
    for path in files:
        if path not in skip and path.suffix.lower() in {".pdf", ".docx", ".txt", ".md"}:
            texts.append(document_text(path))
    for text in texts:
        if not proof.CITE.search(model.compact(text)):
            continue
        if len(packages) == 1 and packages[0]:
            proof.reconcile(text, packages[0])
        else:
            notes.append("文中的证据编号没能逐一核对，请查看附件。")
    return "".join(dict.fromkeys(notes))


def inspect(files, texts=(), *, pinned=False):
    opener = approval_files.read_input if pinned or approval_files.in_scope() else trusted_files.open_local
    return review(list(dict.fromkeys(files)), list(texts), opener)


@approval_files.within_file_scope
def approval(record):
    from submission_content import content
    fields, files = content(record)
    paths = []
    for raw in files:
        if Path(raw).suffix.lower() in {".pdf", ".docx", ".txt", ".md", ".png", ".jpg", ".jpeg", ".webp"}:
            with approval_files.read_input(raw) as stream:
                paths.append(Path(stream.name))
    texts = [str(v) for k,v in fields if k not in {"提交网站", "操作目的", "打开网页", "点击选项"} and v]
    try:
        return inspect(paths, texts, pinned=True)
    except ValueError as exc:
        raise ApprovalError(str(exc)) from exc
