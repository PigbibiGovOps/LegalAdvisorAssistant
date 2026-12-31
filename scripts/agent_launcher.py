#!/usr/bin/env python3
"""Build the legacy launch or an allowlisted bubblewrap namespace for an agent."""
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

# The isolated --exec entry point imports only the read-only deployed scripts.
if __name__ == "__main__" and sys.flags.isolated:
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from sandbox_health import enabled, receipt, status
from trusted_runtime import private_dir as private

NOTICE = "隔离环境暂不可用，请稍后再试。"
UNAVAILABLE = 125
INSIDE_SOCKET = "/run/legal-broker/s"
PROTECTED = ("scripts", "config", "skills", ".venv", "AGENTS.md", "SOUL.md", "TOOLS.md")
SETTINGS = Path("antigravity-cli/settings.json")
MCP_CONFIG = Path("config/mcp_config.json")


def workdir():
    return Path(os.environ.get("ADVISOR_WORKSPACE", Path.home() / "legal-advisor")).expanduser()


def ro(path, dest=None):
    return ["--ro-bind", str(path), str(dest or path)]


def system_mounts():
    args = ro("/usr")
    for name in ("bin", "sbin", "lib", "lib64"):
        path = Path("/") / name
        if path.is_symlink():
            args += ["--symlink", os.readlink(path), str(path)]
        elif path.exists():
            args += ro(path)
    for name in ("resolv.conf", "hosts", "nsswitch.conf", "ssl", "ca-certificates", "pki", "fonts",
                 "ld.so.cache", "ld.so.conf", "ld.so.conf.d", "localtime", "passwd", "group",
                 "alternatives", "os-release", "gai.conf"):
        path = Path("/etc") / name
        if path.exists():
            args += ro(path.resolve(), path)
    if Path("/opt").is_dir():
        args += ro("/opt")
    return args


def _mcp_denied_in_cmd(cmd) -> bool:
    """Return True when CLI --settings explicitly denies all MCP tools (e.g. single-step JSON planner)."""
    for idx, tok in enumerate(cmd or ()):
        if tok == "--settings" and idx + 1 < len(cmd):
            try:
                cfg = json.loads(str(cmd[idx + 1]))
            except (TypeError, ValueError):
                continue
            deny = (cfg.get("permissions") or {}).get("deny") if isinstance(cfg, dict) else None
            if isinstance(deny, list) and any(str(x).strip() == "mcp(*)" for x in deny):
                return True
    return False


def _empty_mcp_config() -> Path:
    path = private() / "sandbox-config" / "config" / "mcp_empty.json"
    want = '{"mcpServers": {}}\n'
    try:
        if path.is_file() and path.read_text(encoding="utf-8") == want:
            return path
    except OSError:
        pass
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    import uuid
    tmp = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    try:
        tmp.write_text(want, encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    return path


def gemini_mounts(*, disable_mcp=False):
    from sandbox_gemini import seed
    gemini = Path.home() / ".gemini"
    args = ["--bind", str(seed((SETTINGS, MCP_CONFIG))), str(gemini)]
    args += ro(private() / "sandbox-config" / SETTINGS, gemini / SETTINGS)
    mcp_src = _empty_mcp_config() if disable_mcp else (private() / "sandbox-config" / MCP_CONFIG)
    args += ro(mcp_src, gemini / MCP_CONFIG)
    return args


def user_mounts(ws, binary):
    from sandbox_browser import installation
    home = Path.home()
    args = ["--tmpfs", str(home)]
    for rel in (".local/bin", ".local/lib", ".local/share/uv", ".cache/ms-playwright", ".agents/skills", ".nvm"):
        if (home / rel).is_dir():
            args += ro(home / rel)
    browser = installation()
    if browser:
        args += ro(browser[0])
    for tool in (binary, home / ".local/bin/uv", home / ".local/bin/chromium"):
        if tool.is_absolute() and home in tool.resolve().parents and tool.is_file():
            args += ro(tool.resolve())
    cases = Path(os.environ.get("LEGAL_CASES_DIR", home / "LegalCases")).expanduser()
    mounts = case_state_mount(ws, cases)
    if cases.is_dir():
        args += ["--bind", str(cases.resolve()), str(cases)]
        if (home / "Dropbox").resolve() == cases.resolve() and cases != home / "Dropbox":
            args += ["--symlink", str(cases), str(home / "Dropbox")]
    args += ["--bind", str(ws), str(ws)]
    for name in PROTECTED:
        path = ws / name
        if path.is_symlink() or not path.exists():
            raise OSError(NOTICE)
        args += ro(path)
    return args + mounts


def configured_state():
    value = os.environ.get("LEGAL_CASE_STATE_DIR")
    return Path(value).expanduser().absolute() if value else None


def case_state_mount(ws, cases):
    from trusted_files import ensure_directory, local_path
    state = configured_state()
    if state is None:
        return []
    ensure_directory(state)
    if state.is_relative_to(ws) or state.is_relative_to(cases):
        return []
    return ["--bind", str(local_path(state)), str(state)]


def state_mounts(*, disable_mcp=False):
    state = private() / "sandbox-state"
    args = gemini_mounts(disable_mcp=disable_mcp)
    args += ["--dir", "/tmp/mcp-browser"]
    mounts = {"npm": Path.home() / ".npm", "uv": Path.home() / ".cache/uv"}
    for name, dest in mounts.items():
        path = state / name
        path.mkdir(mode=0o700, exist_ok=True)
        args += ["--bind", str(path), str(dest)]
    return args + ro(private() / "broker-socket", "/run/legal-broker")


def sandbox_env(ws):
    return {"HOME": str(Path.home()), "PATH": f"{ws}/.venv/bin:{Path.home()}/.local/bin:/usr/local/bin:/usr/bin:/bin",
            "LANG": "C.UTF-8", "TERM": "dumb", "TZ": os.environ.get("TZ", "Asia/Shanghai"),
            **({"LEGAL_CASE_STATE_DIR": str(configured_state())} if configured_state() else {}),
            "LEGAL_CASES_DIR": str(Path(os.getenv("LEGAL_CASES_DIR", Path.home() / "LegalCases")).expanduser()),
            "ADVISOR_WORKSPACE": str(ws), "ADVISOR_BROKER_SOCKET": INSIDE_SOCKET}


def secret_values():
    # Account names and phone numbers are not secrets here: pleadings need them unaltered.
    names = r"TOKEN|SECRET|AUTH_CODE|PWD|PASSW|API_KEY"
    return sorted({v for k, v in os.environ.items()
                   if len(v) >= 6 and k not in {"PWD", "OLDPWD"} and re.search(names, k)},
                  key=len, reverse=True)


def agent_args(cmd, ws, *, sandboxed=True):
    # Keep private host add-dir paths and accidentally echoed service secrets out of argv.
    allowed = {str(ws), str(Path(os.environ.get("LEGAL_CASES_DIR", Path.home() / "LegalCases")).expanduser())}
    forbidden_host = {private().resolve(), (private() / "sessions").resolve()}
    args = []
    pos = 0
    while pos < len(cmd):
        word = cmd[pos]
        if word == "--add-dir" and pos + 1 < len(cmd):
            cand = cmd[pos + 1]
            keep = (cand in allowed) if sandboxed else (Path(cand).expanduser().resolve() not in forbidden_host)
            if keep:
                args.extend(cmd[pos:pos + 2])
            pos += 2
        elif word == "-p" and pos + 1 < len(cmd):
            prompt = cmd[pos + 1]
            for value in secret_values():
                prompt = prompt.replace(value, "[已隐藏]")
            args.extend([word, prompt])
            pos += 2
        else:
            args.append(word)
            pos += 1
    return args


def build_launch(cmd, cwd, *, reminder=False, check_dir=None, background=False, disable_mcp=False):
    from model_choice import routed
    cmd = routed(cmd)
    skip_mcp = bool(disable_mcp or _mcp_denied_in_cmd(cmd))
    if not enabled():
        ws_host = workdir()
        clean_cmd = agent_args(cmd, ws_host, sandboxed=False)
        launch = {"args": clean_cmd} if cwd is None else {"args": clean_cmd, "cwd": cwd}
        if background or reminder:
            launch["env"] = dict(os.environ, ADVISOR_AUTONOMOUS_MODE="1")
        return launch
    if check_dir is None and receipt()["result"] != "passed":
        raise OSError(NOTICE)
    ws = workdir()
    box = shutil.which("bwrap", path="/usr/bin:/bin")
    if not box:
        raise OSError(NOTICE)
    args = [box, "--unshare-user", "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--unshare-cgroup-try",
            "--die-with-parent", "--new-session", "--cap-drop", "ALL", "--clearenv", "--proc", "/proc",
            "--dev", "/dev", "--tmpfs", "/tmp", "--tmpfs", "/dev/shm", "--tmpfs", "/run"]
    args += system_mounts() + user_mounts(ws, Path(cmd[0])) + state_mounts(disable_mcp=skip_mcp)
    if check_dir:
        args += ["--bind", str(check_dir), "/tmp/activation",
                 "--bind", str(check_dir), str(ws / "outbound/mcp-browser")]
    inside_cwd = str(ws)
    if reminder:
        inside_cwd = "/tmp/reminder"
        args += ["--dir", inside_cwd]
    env = sandbox_env(ws)
    if background or reminder:
        env["ADVISOR_AUTONOMOUS_MODE"] = "1"
    for key, value in env.items():
        args += ["--setenv", key, value]
    # The readiness check and exec share the actual mount and PID namespace.
    args += ["--chdir", inside_cwd, "--", "/usr/bin/python3", "-I",
             str(ws / "scripts/agent_launcher.py"), "--exec", *agent_args(cmd, ws)]
    return {"args": args, "cwd": "/", "env": env}


def enter(cmd):
    from broker_client import request
    try:
        gemini = Path.home() / ".gemini"
        for path in (gemini / SETTINGS, gemini / MCP_CONFIG):
            if path.resolve() != path or not os.statvfs(path).f_flag & os.ST_RDONLY:
                return UNAVAILABLE
        reply = request(INSIDE_SOCKET, "advisor_ops", ["list-approvals", "--limit", "1"], timeout=10)
        if reply["rc"] == 0 and isinstance(json.loads(reply["stdout"]), list):
            os.execvpe(cmd[0], cmd, os.environ)
    except (OSError, KeyError, ValueError, TypeError):
        pass
    return UNAVAILABLE


def normalized(rc, stdout, stderr):
    if enabled() and (rc == UNAVAILABLE or stderr.startswith("bwrap:")):
        return UNAVAILABLE, "", NOTICE
    return rc, stdout, stderr


def start_failure():
    if enabled():
        return UNAVAILABLE, "", NOTICE
    raise


def owner_error(stderr, default):
    return NOTICE if enabled() and stderr == NOTICE else default


def notify_unavailable(stderr, notify):
    if notify and enabled() and stderr == NOTICE:
        notify(NOTICE)


def capture(cmd, **kwargs):
    launch = build_launch(cmd, None)
    args = launch.pop("args")
    return subprocess.run(args, **launch, **kwargs)


def run(cmd, cwd, timeout, *, reminder=False, background=False):
    try:
        proc = subprocess.run(**build_launch(cmd, cwd, reminder=reminder, background=background), capture_output=True,
                              text=True, timeout=timeout)
    except OSError:
        if enabled():
            return UNAVAILABLE, "", NOTICE
        raise
    return normalized(proc.returncode, proc.stdout or "", proc.stderr or "")


def main():
    if sys.argv[1:2] == ["--exec"]:
        return enter(sys.argv[2:])
    if sys.argv[1:] == ["--status"]:
        return status()
    if sys.argv[1:] in (["--check"], ["--recheck"]):
        from sandbox_check import check
        return check(recheck=sys.argv[1] == "--recheck")
    return 2


if __name__ == "__main__":
    sys.exit(main())
