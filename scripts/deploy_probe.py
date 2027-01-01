"""Run offline probes in clean processes. Never forward application output to the job."""
import importlib
import json
import os
from pathlib import Path
import sys
import traceback


def offline(event, args):
    if event in ("socket.connect", "socket.getaddrinfo", "subprocess.Popen", "os.system", "os.posix_spawn"):
        raise PermissionError("external operation in offline probe")


def modules(root, report):
    for path in sorted(root.rglob("*.py")):
        if path.is_relative_to(root / "adapters/local") or "__pycache__" in path.parts:
            continue
        name = ".".join(path.relative_to(root).with_suffix("").parts).removesuffix(".__init__")
        try:
            loaded = importlib.import_module(name)
            if Path(loaded.__file__).resolve() != path.resolve():
                raise ImportError("module shadowed")
        except ModuleNotFoundError as exc:
            report.write_text(json.dumps({"reason": "import", "module": exc.name or name}))
            raise
        except BaseException:
            report.write_text(json.dumps({"reason": "import", "module": name}))
            raise


def conversations(root, report):
    from deploy_replay import replay, expand
    rows = (root / "deploy_replay.jsonl").read_text().splitlines()
    if not rows:
        raise ValueError("empty replay")
    for number, line in enumerate(rows, 1):
        try:
            row = json.loads(line)
            if replay(row) != list(map(expand, row["expect"])):
                raise ValueError("message mismatch")
        except BaseException:
            report.write_text(json.dumps(dict(reason="conversation", row=number)))
            raise


def main(root, mode, report, now):
    if not Path(".probe-home").is_file() or Path.cwd() != Path.home():
        return 1
    sys.path.insert(0, str(root))
    if mode == "internal":
        sys.path.append(str(Path(__file__).parent))
    sys.addaudithook(offline)
    result = {}
    if mode == "preflight":
        modules(root, report)
        conversations(root, report)
    elif mode == "internal":
        from deploy_health import internal
        internal()
    else:
        # Use the same collector for both versions, without a fallback import path for missing modules.
        import runpy
        collector = runpy.run_path(str(Path(__file__).with_name("deploy_trial.py")))
        try:
            result = collector["trial"](now)
        except Exception as exc:
            # Code position and type only. The text of an error may quote private records.
            frames = traceback.extract_tb(exc.__traceback__)
            frame = ([f for f in frames if Path(f.filename).is_relative_to(root.resolve())] or frames)[-1]
            where = f"{Path(frame.filename).name}:{frame.lineno} {type(exc).__name__}"
            report.write_text(json.dumps(dict(reason="error", where=where)))
            return 1
    report.write_text(json.dumps(dict(ok=True, **result)))
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]), int(sys.argv[4])))
