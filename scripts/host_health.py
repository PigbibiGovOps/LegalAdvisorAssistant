"""Problems of the computer itself. Each is told once, after two checks in a row."""
from pathlib import Path
import shutil
import subprocess

import model_choice
import originals
import trusted_files as files
from trusted_runtime import private_dir

MIN_FREE = 1024 ** 3
WORDS = {
    "probe": "我一直查不到定时任务的运行情况，请先核对近期要办的事",
    "clock": "电脑上的时间可能不准，请检查自动校时，以免耽误提醒",
    "disk": "电脑剩下的空间不多了，请腾些空间，以免新文件存不下来",
    "model": "我一直查不到可用的模型列表，请检查网络和模型账号",
    "dropbox-restore-check.service": "我一直没能从云盘试着恢复备份，请先保留电脑上的原件",
}
LISTS = {
    "originals": ("originals_status.json", "skipped", "太大，没能备份到云盘，请单独保存好。"),
    "overdue": ("originals_status.json", "overdue", "已经三天没能备份到云盘了，请单独保存好。"),
    "restore": ("restore_status.json", "missing", "没能从云盘恢复，请先保留电脑上的原件。"),
}
ONCE = {*WORDS, *LISTS}


def clock_wrong():
    try:
        proc = subprocess.run(["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
                              capture_output=True, text=True, timeout=5)
        return proc.stdout.strip() == "no"
    except (OSError, subprocess.TimeoutExpired):
        return False


def disk_full():
    return any(path.exists() and shutil.disk_usage(path).free < MIN_FREE
               for path in (private_dir(), files.cases_dir(), files.workspace_dir()))


def named(key):
    name, field, _ = LISTS[key]
    return originals.cached(private_dir() / name).get(field) or []


def unseen(key, told):
    """Files on this list that the owner has not heard about."""
    return [name for name in named(key) if name not in told] if key in LISTS else []


def file_notice(key, told=()):
    names = unseen(key, told)
    if not names:
        return ""
    text = "、".join(f"“{Path(n).name}”" for n in names[:2])
    if len(names) > 2:
        text += f"和另外{len(names) - 2}个文件"
    return text + LISTS[key][2]


def runner_health() -> dict:
    try:
        import agent_runners  # noqa: PLC0415

        return agent_runners.create_runner().check_health()
    except Exception as exc:
        return {"ok": False, "runner_type": "unknown", "detail": str(exc)}


def issues(now, host, binary, bridge, notify, dry_run):
    if dry_run:
        return {}
    found = []
    if host:
        found += [key for key, bad in (("clock", clock_wrong()), ("disk", disk_full())) if bad]
        found += [key for key in LISTS if named(key)]
    if binary and not model_choice.monitor(binary, bridge, notify):
        found.append("model")
    return dict.fromkeys(found, now)
