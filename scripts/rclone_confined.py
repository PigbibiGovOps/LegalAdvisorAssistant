"""Run one rclone transfer in a namespace that holds only the case folder, the outbox and rclone's config."""
import os
import secrets
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from agent_launcher import ro, system_mounts


def command(binary, cases, outbox, args):
    box = shutil.which("bwrap", path="/usr/bin:/bin")
    if not box:
        raise SystemExit("[sync_cloud] bubblewrap is missing while the sandbox is on")
    config = Path(os.environ.get("RCLONE_CONFIG", Path.home() / ".config/rclone/rclone.conf")).resolve()
    tool = shutil.which(binary) or binary
    # The random directory keeps a planted link from naming the token file.
    private = "/run/" + secrets.token_hex(16)
    cmd = [box, "--unshare-user", "--unshare-pid", "--unshare-ipc", "--unshare-uts", "--die-with-parent",
           "--new-session", "--cap-drop", "ALL", "--clearenv", "--proc", "/proc", "--dev", "/dev",
           "--tmpfs", "/tmp", "--tmpfs", "/run", *system_mounts(), *ro(Path(tool).resolve(), private + "-bin")]
    # rclone rewrites its config when it refreshes the token, so it needs the directory.
    cmd += ["--bind", str(config.parent), private]
    cmd += ["--bind", str(Path(cases).resolve()), str(cases)]
    if Path(outbox).is_dir() and not Path(outbox).is_symlink():
        cmd += ro(outbox)
    return cmd + ["--setenv", "HOME", "/tmp", "--setenv", "LANG", "C.UTF-8", "--chdir", "/", "--",
                  private + "-bin", "--config", f"{private}/{config.name}", *args]


if __name__ == "__main__":
    split = sys.argv.index("--")
    argv = command(*sys.argv[1:split], sys.argv[split + 1:])
    os.execv(argv[0], argv)
