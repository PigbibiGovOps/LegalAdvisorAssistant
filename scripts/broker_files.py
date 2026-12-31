"""Freeze broker inputs below the roots allowed for the requested operation."""
import json
import os
import shutil
import tempfile
import uuid
from pathlib import Path

from approval_files import map_payload, map_spec
from broker_policy import Refused
from trusted_files import directory_fd, case_roots, open_below, producer_roots, workspace_dir as workspace

JSON_LIMIT = 1 << 20


def location(value, *, approval_input=False):
    p = Path(value).expanduser()
    if ".." in p.parts or not p.is_absolute():
        raise Refused("文件路径必须在允许的目录内，且不能含上级目录。")
    ws = workspace()
    roots = case_roots() + [(ws / part, ws / part) for part in ("inbox", "outbound")]
    if approval_input:
        roots.extend(producer_roots(ws))
    for alias, base in roots:
        if alias in p.parents:
            return base, p.relative_to(alias)
    raise Refused("文件只能取自收件箱、发件箱或案件目录。")


def open_confined_local(root, rel):
    return open_below(root / rel, roots=[(root, root)])


def original(value):
    # Mutations re-open the original through directory descriptors in the child.
    root, rel = location(value)
    with open_confined_local(root, rel):
        return str(root / rel)


def copy_snapshot(src, out):
    remaining = os.fstat(src.fileno()).st_size
    while remaining:
        data = src.read(min(remaining, 1 << 20))
        if not data:
            raise Refused("材料在复制时发生变化，请重新准备。")
        out.write(data)
        remaining -= len(data)


def export_file(source, dest_name):
    parts = ("outbound", "ops", uuid.uuid4().hex)
    with directory_fd(workspace(), parts, create=True) as parent:
        fd = os.open(dest_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
        with os.fdopen(fd, "wb") as out, source.open("rb") as src:
            shutil.copyfileobj(src, out)
    return str(workspace().joinpath(*parts, dest_name))


def validate_extra(value):
    if isinstance(value, dict):
        for child in value.values():
            validate_extra(child)
    elif isinstance(value, list):
        for child in value:
            validate_extra(child)
    elif isinstance(value, str):
        candidate = value.strip()
        if candidate.lower().startswith(("/", "~", "./", "../", "file:", "\\")) or "/../" in candidate:
            location(candidate)  # Extra fields are never file capabilities.


def validate_payload(value):
    schema = {"docs", "attachments", "body_file", "preview_screenshot", "upload_map", "evidence",
              "spec", "prefill_spec", "prefill_spec_json", "field_values"}
    for key, child in value.items():
        if key not in schema:
            validate_extra(child)
    if any(not isinstance(value[k], list) for k in ("docs", "attachments") if value.get(k)):
        raise Refused("文档和附件需要使用文件清单。")


class Snapshot:
    def __init__(self, job):
        self.job = job
        self.outputs = job / "outputs"
        self.outputs.mkdir()
        self.saved = {}
        self.reading = set()

    def freeze(self, value, fmt="file", *, approval_input=False):
        path = Path(value).expanduser()
        if not path.is_absolute():
            path = workspace() / path
        key = (str(path), fmt, approval_input)
        if key in self.reading or len(self.reading) > 16:
            raise Refused("材料中的文件引用存在循环或嵌套过深。")
        if key in self.saved:
            return self.saved[key]
        # The request envelope itself must come from an agent-visible root.
        root, rel = location(path, approval_input=approval_input and fmt != "--payload-json")
        dest = Path(tempfile.mkdtemp(dir=self.job)) / rel.name
        self.reading.add(key)
        with open_confined_local(root, rel) as src:
            if fmt == "file":
                with dest.open("xb") as out:
                    copy_snapshot(src, out)
            else:
                self.freeze_json(src, dest, fmt, approval_input)
        self.reading.remove(key)
        self.saved[key] = str(dest)
        return str(dest)

    def freeze_json(self, src, dest, fmt, approval_input):
        data = src.read(JSON_LIMIT + 1)
        if len(data) > JSON_LIMIT:
            raise Refused("表单或材料清单超过 1 MB。")
        value = json.loads(data)
        if not isinstance(value, dict):
            raise Refused("表单或材料清单需要 JSON 对象。")
        rewritten = self.rewrite(value, fmt, approval_input)
        dest.write_text(json.dumps(rewritten, ensure_ascii=False), encoding="utf-8")

    def freeze_step_files(self, spec):
        # `map_spec` already freezes `files` across both `upload` and non-`upload` steps.
        return spec

    def rewrite(self, value, fmt, approval_input):
        def file(path):
            return self.freeze(path, approval_input=approval_input)

        if fmt == "--uploads-json":
            return {k: file(v) if isinstance(v, str) else [file(p) for p in v] for k, v in value.items()}
        if fmt == "--spec-json":
            return self.freeze_step_files(map_spec(value, file))
        if fmt != "--payload-json":
            return value
        validate_payload(value)
        result = map_payload(value, file, lambda p: self.freeze(p, "--spec-json", approval_input=approval_input))
        for key in ("spec", "prefill_spec"):
            if isinstance(result.get(key), dict):
                self.freeze_step_files(result[key])
        if result.get("evidence"):
            result["evidence"] = [dict(e, path=original(e["path"])) if "path" in e else e
                                  for e in result["evidence"]]
        return result

    def arguments(self, op):
        preparing = op.tool == "advisor_ops" and op.verb in {"prepare", "prepare-web"}
        args = op.prefix.copy()
        for flag, kind, value in op.options:
            args.append(flag)
            if kind != "!":
                args.append(self.argument(flag, kind, value, preparing))
        return args

    def argument(self, flag, kind, value, preparing):
        if kind == "@":
            return self.freeze(value, flag if flag.endswith("-json") else "file", approval_input=preparing)
        if kind == "*":
            return original(value)
        if kind == ">":
            name = Path(value).name
            if name in {"", ".", ".."}:
                raise Refused("请指定输出文件名。")
            return str(self.outputs / name)
        return value
