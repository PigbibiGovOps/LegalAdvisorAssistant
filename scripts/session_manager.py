#!/usr/bin/env python3
"""Persistent browser profile manager & 1A ephemeral public-HTTPS live-takeover controller.

Responsibilities:
  - Isolate per-channel persistent Playwright browser profiles (`chmod 700`).
  - Record sanitized session metadata (`*.session.json`, zero cookies/tokens) for Watchdog.
  - For interactive verification challenges that still need a human (QR scan, slider,
    facial verification):
    1. Graphic/arithmetic CAPTCHAs are read separately by `captcha_solver.py`; this module
       only handles the remaining human-only checks.
    2. Offer QR or an owner-requested temporary takeover.
"""
from __future__ import annotations
import channel_login
import private_trace
import contextlib
import hashlib
import ipaddress
import json
import os
import re
import secrets
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Mapping

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))
from broker_notice import generated_artifacts
import io_utils  # noqa: E402
import modal_resolver  # noqa: E402
import takeover_http
import takeover_jobs
import takeover_live
from login_sites import poll_login, profile as web_profile
from submission_evidence import (
    classify_submit_response, page_body, receipt_code, responses_since,
    submission_text_evidence, summarize_submit_responses, verified_receipt, require_petition_receipt,
    watch_submit_responses, _submit_endpoint_kind,
)

_SAFE_CHANNEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def _safe_channel(channel: str) -> str:
    val = str(channel or "").strip()
    if not val or ".." in val or "/" in val or "\\" in val or not _SAFE_CHANNEL_RE.fullmatch(val):
        raise ValueError(f"非法渠道名称（仅允许字母/数字/_.-）：{channel!r}")
    return val


DESKTOP_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)
DESKTOP_CHROMIUM_ARGS = ["--disable-blink-features=AutomationControlled"]


def resolve_cloudflared_bin() -> str | None:
    env_bin = os.environ.get("CLOUDFLARED_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin
    local_bin = Path.home() / ".local/bin/cloudflared"
    if local_bin.is_file():
        return str(local_bin)
    return shutil.which("cloudflared")


def resolve_tailscale_bin() -> str | None:
    env_bin = os.environ.get("TAILSCALE_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin
    local_bin = Path.home() / ".local/bin/tailscale"
    if local_bin.is_file():
        return str(local_bin)
    return shutil.which("tailscale")


class TailscaleFunnelTunnel:
    """Ephemeral public HTTPS tunnel via `tailscale funnel` (zero domain, zero 429, phone needs no Tailscale)."""

    ENABLE_URL_RE = re.compile(r"https://login\.tailscale\.com/[^\s]+")

    def __init__(self, local_port: int, tailscale_bin: str, https_port: int = 443) -> None:
        self.local_port = int(local_port)
        self.tailscale_bin = tailscale_bin
        self.https_port = int(https_port)
        self._active = False
        self.public_origin: str = ""
        self._lease_file = Path(os.environ.get("ADVISOR_CONFIG_DIR", str(Path.home() / ".config/legal-advisor"))).expanduser() / "ops" / f"tailscale_funnel_{self.https_port}.json"

    def _resolve_dns_name(self) -> str:
        res = subprocess.run(
            [self.tailscale_bin, "status", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode != 0:
            raise RuntimeError(f"tailscale status failed (rc={res.returncode})")
        data = json.loads(res.stdout or "{}")
        dns_name = str((data.get("Self") or {}).get("DNSName") or "").strip().rstrip(".")
        if not dns_name:
            raise RuntimeError("tailscale Self.DNSName unavailable")
        return dns_name

    def start(self, timeout_seconds: float = 12.0) -> str:
        dns_name = self._resolve_dns_name()
        cmd = [
            self.tailscale_bin,
            "funnel",
            "--bg",
            f"--https={self.https_port}",
            f"http://127.0.0.1:{self.local_port}",
        ]
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        lines: list[str] = []
        not_enabled_ev = threading.Event()
        done_ev = threading.Event()

        def _reader() -> None:
            assert proc.stdout is not None
            for line in proc.stdout:
                stripped = line.strip()
                if stripped:
                    lines.append(stripped)
                low = stripped.lower()
                if "funnel is not enabled" in low or "login.tailscale.com/f/funnel" in low:
                    not_enabled_ev.set()
            done_ev.set()

        t = threading.Thread(target=_reader, daemon=True)
        t.start()

        deadline = time.time() + max(2.0, float(timeout_seconds))
        while time.time() < deadline:
            if not_enabled_ev.is_set():
                time.sleep(0.25)
                try:
                    proc.terminate()
                    proc.wait(timeout=2)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                joined = " ".join(lines)
                m = self.ENABLE_URL_RE.search(joined)
                hint = f"（点此开启一次即可：{m.group(0)}）" if m else ""
                raise RuntimeError(f"Tailscale Funnel 未在 tailnet 启用{hint}")
            if proc.poll() is not None:
                done_ev.wait(timeout=1.0)
                break
            time.sleep(0.1)

        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            raise RuntimeError("tailscale funnel start timed out")

        if proc.returncode != 0:
            snippet = " | ".join(lines[-3:])[:220]
            raise RuntimeError(f"tailscale funnel failed (rc={proc.returncode}): {snippet}")

        self._active = True
        try:
            import atexit
            self._lease_file.parent.mkdir(parents=True, exist_ok=True)
            io_utils.atomic_write_json(
                self._lease_file,
                {
                    "pid": os.getpid(),
                    "https_port": self.https_port,
                    "local_port": self.local_port,
                    "tailscale_bin": self.tailscale_bin,
                    "expires_at": int(time.time()) + 1860,
                },
                mode=0o600,
            )
            atexit.register(self.stop)
        except Exception:
            pass
        self.public_origin = f"https://{dns_name}" if self.https_port == 443 else f"https://{dns_name}:{self.https_port}"
        return self.public_origin

    def stop(self) -> None:
        if not self._active:
            return
        try:
            subprocess.run(
                [self.tailscale_bin, "funnel", f"--https={self.https_port}", "off"],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=10,
            )
        except Exception:
            pass
        try:
            self._lease_file.unlink(missing_ok=True)
        except Exception:
            pass
        self._active = False


def reap_orphan_tailscale_funnels(config_dir: Path | None = None) -> list[int]:
    """Turn off any leftover `tailscale funnel --bg` ports whose owning process died or lease expired."""
    ops_dir = (config_dir or Path(os.environ.get("ADVISOR_CONFIG_DIR", str(Path.home() / ".config/legal-advisor"))).expanduser()) / "ops"
    if not ops_dir.is_dir():
        return []
    reaped: list[int] = []
    now = int(time.time())
    for lease_path in sorted(ops_dir.glob("tailscale_funnel_*.json")):
        try:
            info = json.loads(lease_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        pid = int(info.get("pid") or 0)
        exp = int(info.get("expires_at") or 0)
        alive = False
        if pid > 0:
            try:
                os.kill(pid, 0)
                alive = True
            except ProcessLookupError:
                alive = False
            except PermissionError:
                alive = False
        if alive and exp > now:
            continue
        ts_bin = str(info.get("tailscale_bin") or "") or resolve_tailscale_bin()
        https_port = int(info.get("https_port") or 443)
        if ts_bin:
            try:
                subprocess.run(
                    [ts_bin, "funnel", f"--https={https_port}", "off"],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
            except Exception:
                pass
        try:
            lease_path.unlink(missing_ok=True)
        except OSError:
            pass
        reaped.append(https_port)
    return reaped


class CloudflareQuickTunnel:
    """Ephemeral zero-config HTTPS quick tunnel (`trycloudflare.com`) for phone access without Tailscale."""

    URL_RE = re.compile(r"https://[a-z0-9-]+\.trycloudflare\.com")

    def __init__(self, local_port: int, cloudflared_bin: str) -> None:
        self.local_port = local_port
        self.cloudflared_bin = cloudflared_bin
        self._proc: subprocess.Popen[str] | None = None
        self.public_origin: str = ""

    def start(self, timeout_seconds: float = 15.0) -> str:
        cmd = [
            self.cloudflared_bin,
            "tunnel",
            "--no-autoupdate",
            "--url",
            f"http://127.0.0.1:{self.local_port}",
        ]
        self._proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        found: list[str] = []
        last_lines: list[str] = []
        ready_ev = threading.Event()
        exited_ev = threading.Event()

        def _reader() -> None:
            assert self._proc is not None and self._proc.stdout is not None
            for line in self._proc.stdout:
                stripped = line.strip()
                if stripped:
                    last_lines.append(stripped)
                    if len(last_lines) > 8:
                        last_lines.pop(0)
                m = self.URL_RE.search(line)
                if m and not found:
                    found.append(m.group(0))
                    ready_ev.set()
            exited_ev.set()

        t = threading.Thread(target=_reader, daemon=True)
        t.start()
        deadline = time.time() + max(2.0, float(timeout_seconds))
        while time.time() < deadline:
            if ready_ev.is_set() and found:
                self.public_origin = found[0]
                return self.public_origin
            if exited_ev.is_set():
                break
            time.sleep(0.1)

        self.stop()
        reason = last_lines[-1][:180] if last_lines else "did not emit a public URL within timeout"
        raise RuntimeError(f"cloudflared quick tunnel failed: {reason}")

    def stop(self) -> None:
        if self._proc is not None:
            try:
                self._proc.terminate()
                self._proc.wait(timeout=5)
            except Exception:
                try:
                    self._proc.kill()
                except Exception:
                    pass
            self._proc = None


def resolve_chromium_bin() -> str | None:
    env_bin = os.environ.get("CHROME_BIN", "").strip()
    if env_bin and Path(env_bin).is_file():
        return env_bin
    for cand in (
        Path.home() / ".local/bin/chromium",
        Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
        Path("/Applications/Chromium.app/Contents/MacOS/Chromium"),
    ):
        if cand.is_file():
            return str(cand)
    for name in ("chromium", "google-chrome", "chromium-browser"):
        found = shutil.which(name)
        if found:
            return found
    return None


def cleanup_stale_profile_locks(profile_dir: Path) -> list[str]:
    """Remove Chromium SingletonLock/Cookie/Socket only when the owning PID is no longer alive."""
    removed: list[str] = []
    lock_p = profile_dir / "SingletonLock"
    if not (lock_p.exists() or lock_p.is_symlink()):
        return removed
    pid_alive = False
    if lock_p.is_symlink():
        try:
            target = os.readlink(lock_p)
            pid_str = target.rsplit("-", 1)[-1]
            pid = int(pid_str)
            if pid > 0:
                os.kill(pid, 0)
                pid_alive = True
        except ProcessLookupError:
            pid_alive = False
        except PermissionError:
            pid_alive = True
        except Exception:
            pid_alive = False
    if pid_alive:
        return removed
    for stale in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        sp = profile_dir / stale
        try:
            if sp.exists() or sp.is_symlink():
                sp.unlink()
                removed.append(stale)
        except OSError:
            pass
    return removed


class SessionManager:
    def __init__(self, base_dir: Path | None = None) -> None:
        self.base_dir = base_dir or Path(
            os.environ.get("ADVISOR_SESSION_DIR", str(Path.home() / ".config/legal-advisor/sessions"))
        ).expanduser()
        self.profiles_dir = self.base_dir / "profiles"
        self.artifacts_dir = self.base_dir / "artifacts"
        self.states_dir = self.base_dir / "states"
        for d in (self.base_dir, self.profiles_dir, self.artifacts_dir, self.states_dir):
            d.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(d, 0o700)
            except OSError:
                pass

    def storage_path(self, channel: str) -> Path:
        return self.states_dir / f"{_safe_channel(channel)}.storage.json"

    def save_browser_storage(self, ctx: Any, page: Any, channel: str) -> Path:
        """Persist cookies + localStorage + sessionStorage (chmod 600) so logins survive restarts."""
        ch = _safe_channel(channel)
        data: dict[str, Any] = {"cookies": [], "local": {}, "session": {}, "saved_at": int(time.time())}
        try:
            data["cookies"] = ctx.cookies()
        except Exception:
            pass
        try:
            data.update(page.evaluate("""() => ({origin: location.origin,
                local: Object.fromEntries(Object.entries(localStorage)),
                session: Object.fromEntries(Object.entries(sessionStorage))})"""))
        except Exception:
            pass
        path = self.storage_path(ch)
        with io_utils.file_lock(path):
            io_utils.atomic_write_json(path, data, mode=0o600)
        return path

    def apply_browser_storage(self, ctx: Any, channel: str) -> bool:
        """Inject saved cookies and storage before the SPA boots."""
        path = self.storage_path(channel)
        if not path.is_file():
            return False
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return False
        cookies = data.get("cookies") or []
        if cookies:
            try:
                ctx.add_cookies(cookies)
            except Exception:
                pass
        local = data.get("local") or {}
        session = data.get("session") or {}
        if data.get("origin") not in (None, "", "null") and (local or session):
            script = (
                f"(() => {{ try {{ if (location.origin !== {json.dumps(data['origin'])}) return;"
                " if (typeof sessionStorage.getItem === 'function') {"
                " if (sessionStorage.getItem('__advisor_restored')) return;"
                " sessionStorage.setItem('__advisor_restored', '1'); }"
                " const d = "
                + json.dumps({"local": local, "session": session}, ensure_ascii=False)
                + "; for (const [k, v] of Object.entries(d.local || {})) localStorage.setItem(k, v);"
                " for (const [k, v] of Object.entries(d.session || {})) sessionStorage.setItem(k, v);"
                " } catch (e) {} })();"
            )
            try:
                ctx.add_init_script(script)
            except Exception:
                pass
        return True

    def state_path(self, channel: str) -> Path:
        return self.states_dir / f"{_safe_channel(channel)}.state.json"

    def save_session_state(self, channel: str, ctx: Any, landing_url: str = "") -> None:
        """Persist browser cookies (including session cookies with expires=-1) & post-login URL under chmod 600."""
        ch = _safe_channel(channel)
        try:
            cookies = ctx.cookies()
        except Exception:
            return
        payload = {"landing_url": landing_url, "cookies": cookies, "saved_at": int(time.time())}
        p = self.state_path(ch)
        with io_utils.file_lock(p):
            io_utils.atomic_write_json(p, payload, mode=0o600)

    def restore_browser(self, ctx, channel):
        """Restore the same two snapshots written by persist_authenticated_context."""
        self.apply_browser_storage(ctx, channel)
        return self.restore_session_state(channel, ctx)

    def restore_session_state(self, channel: str, ctx: Any) -> str:
        """Restore saved session cookies (e.g. Coremail.sid / WSXFSESSION) before navigation and return saved landing URL."""
        p = self.state_path(channel)
        if not p.is_file():
            return ""
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            cookies = data.get("cookies") or []
            if cookies:
                ctx.add_cookies(cookies)
            return str(data.get("landing_url") or "")
        except Exception:
            return ""

    def clear_session(self, channel: str) -> dict[str, Any]:
        """Safely reset saved session metadata, state cookies, and browser profile for a single channel."""
        removed: list[str] = []
        for fp in (self.metadata_path(channel), self.state_path(channel), self.storage_path(channel)):
            if fp.is_file():
                try:
                    fp.unlink()
                    removed.append(fp.name)
                except OSError:
                    pass
        ch = _safe_channel(channel)
        prof = self.profiles_dir / ch
        if prof.is_dir():
            try:
                shutil.rmtree(prof)
                removed.append(f"profiles/{ch}")
            except OSError:
                pass
        return {"ok": True, "channel": ch, "removed": removed}

    def profile_dir(self, channel: str) -> Path:
        ch = _safe_channel(channel)
        p = self.profiles_dir / ch
        p.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(p, 0o700)
        except OSError:
            pass
        cleanup_stale_profile_locks(p)
        return p

    @contextlib.contextmanager
    def profile_lock(self, channel: str, *, timeout_seconds: float | None = 120.0) -> Any:
        """Acquire a cross-process exclusive lock for a channel's Chromium profile and purge orphan SingletonLock."""
        prof = self.profile_dir(channel)
        lock_target = self.profiles_dir / f"{_safe_channel(channel)}.profile"
        with io_utils.file_lock(lock_target, timeout_seconds=timeout_seconds):
            for stale in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
                sp = prof / stale
                try:
                    if sp.exists() or sp.is_symlink():
                        sp.unlink()
                except OSError:
                    pass
            yield prof

    def persist_authenticated_context(self, channel: str, ctx: Any, page: Any) -> None:
        """Save both cookie state (.state.json) and full browser storage (.storage.json) atomically."""
        try:
            self.save_session_state(channel, ctx, str(getattr(page, "url", "") or ""))
        except Exception:
            pass
        try:
            self.save_browser_storage(ctx, page, channel)
        except Exception:
            pass

    @contextlib.contextmanager
    def case_lock(self, channel: str, case_key: str = "", *, timeout_seconds: float | None = 120.0) -> Any:
        """Acquire a per-case exclusive lock so parallel contexts never edit the same draft simultaneously."""
        key = str(case_key or "").strip()
        if not key:
            yield
            return
        ch = _safe_channel(channel)
        digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:12]
        lock_target = self.profiles_dir / f"{ch}.case.{digest}.lock"
        with io_utils.file_lock(lock_target, timeout_seconds=timeout_seconds):
            yield

    def allows_concurrent_context(self, channel: str) -> bool:
        """Return True when channel is allowlisted for isolated read-only-seeded concurrent contexts."""
        ch = _safe_channel(channel)
        raw = os.environ.get("ADVISOR_CONCURRENT_BROWSER_CHANNELS", "court_online").strip().lower()
        if raw in {"0", "off", "false", "none", "disabled"}:
            return False
        allowed = {x.strip() for x in raw.split(",") if x.strip()}
        if ch not in allowed:
            return False
        return self.storage_path(ch).is_file() or self.state_path(ch).is_file()

    @contextlib.contextmanager
    def open_isolated_context(
        self,
        channel: str,
        *,
        headless: bool = True,
        viewport: dict[str, int] | None = None,
        user_agent: str | None = None,
        args: list[str] | None = None,
        restore_state: bool = True,
        case_key: str = "",
    ) -> Any:
        """Launch an ephemeral Chromium BrowserContext seeded read-only from saved session snapshots (no profile_lock)."""
        from playwright.sync_api import sync_playwright

        chrome_bin = resolve_chromium_bin()
        vp = viewport or {"width": 1366, "height": 900}
        with self.case_lock(channel, case_key), sync_playwright() as pw:
            browser = pw.chromium.launch(
                executable_path=chrome_bin,
                headless=headless,
                args=list(DESKTOP_CHROMIUM_ARGS if args is None else args),
            )
            try:
                ctx = browser.new_context(
                    viewport=vp,
                    user_agent=user_agent or DESKTOP_USER_AGENT,
                )
                try:
                    landing = ""
                    if restore_state:
                        landing = self.restore_browser(ctx, channel)
                    page = ctx.new_page()
                    yield ctx, page, landing
                finally:
                    ctx.close()
            finally:
                browser.close()

    @contextlib.contextmanager
    def open_task_context(
        self,
        channel: str,
        *,
        headless: bool = True,
        viewport: dict[str, int] | None = None,
        user_agent: str | None = None,
        args: list[str] | None = None,
        restore_state: bool = True,
        case_key: str = "",
        allow_concurrent: bool = True,
    ) -> Any:
        """Use an isolated concurrent context when allowlisted & seeded, otherwise fall back to persistent profile_lock."""
        if allow_concurrent and self.allows_concurrent_context(channel):
            with self.open_isolated_context(
                channel,
                headless=headless,
                viewport=viewport,
                user_agent=user_agent,
                args=args,
                restore_state=restore_state,
                case_key=case_key,
            ) as bundle:
                yield bundle
            return
        case_guard = self.case_lock(channel, case_key) if case_key else contextlib.nullcontext()
        with case_guard, self.open_persistent_context(
            channel,
            headless=headless,
            viewport=viewport,
            user_agent=user_agent,
            args=args,
            restore_state=restore_state,
        ) as bundle:
            yield bundle

    @contextlib.contextmanager
    def open_persistent_context(
        self,
        channel: str,
        *,
        headless: bool = True,
        viewport: dict[str, int] | None = None,
        user_agent: str | None = None,
        args: list[str] | None = None,
        restore_state: bool = True,
    ) -> Any:
        """Unified locked persistent Chromium context with automatic storage/cookie restoration."""
        from playwright.sync_api import sync_playwright

        chrome_bin = resolve_chromium_bin()
        vp = viewport or {"width": 1366, "height": 900}
        with self.profile_lock(channel) as prof, sync_playwright() as pw:
            ctx = pw.chromium.launch_persistent_context(
                user_data_dir=str(prof),
                executable_path=chrome_bin,
                headless=headless,
                viewport=vp,
                user_agent=user_agent or DESKTOP_USER_AGENT,
                args=list(DESKTOP_CHROMIUM_ARGS if args is None else args),
            )
            try:
                landing = ""
                if restore_state:
                    landing = self.restore_browser(ctx, channel)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                yield ctx, page, landing
            finally:
                ctx.close()

    def metadata_path(self, channel: str) -> Path:
        return self.base_dir / f"{_safe_channel(channel)}.session.json"

    def artifact_path(self, channel: str, kind: str, ext: str = "png") -> Path:
        safe_kind = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(kind or "artifact"))[:48]
        safe_ext = re.sub(r"[^A-Za-z0-9]+", "", str(ext or "png"))[:12] or "png"
        return generated_artifacts(self.artifacts_dir, kind) / f"{_safe_channel(channel)}_{safe_kind}_{int(time.time())}_{secrets.token_hex(2)}.{safe_ext}"

    def read_metadata(self, channel: str) -> dict[str, Any]:
        p = self.metadata_path(channel)
        if p.is_file():
            try:
                return json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                pass
        return {"channel": channel, "status": "UNKNOWN", "last_checked_at": 0, "note": "尚未探测"}

    def _clear_deadline_auth_expired(self, channel: str) -> None:
        """Reset deadline_watch auth_expired & reauth_backoff as soon as any channel authenticates."""
        ch_low = str(channel or "").strip().lower()
        if ch_low == "court_online":
            exp_key = "court_online"
        elif ch_low == "petition" or ch_low.startswith("petition_"):
            exp_key = "petition"
        elif ch_low == "12315":
            exp_key = "12315"
        elif ch_low == "womail":
            exp_key = "womail"
        else:
            return
        state_path = Path(
            os.environ.get(
                "DEADLINE_NOTIFY_STATE_FILE",
                str(Path.home() / ".config/legal-advisor/deadline_notify_state.json"),
            )
        ).expanduser()
        if not state_path.is_file():
            return
        try:
            preview = json.loads(state_path.read_text(encoding="utf-8"))
            if not isinstance(preview, dict) or not any(
                isinstance(preview.get(b), dict) and exp_key in preview.get(b, {})
                for b in ("auth_expired", "reauth_backoff")
            ):
                return
            with io_utils.file_lock(state_path, timeout_seconds=2.0):
                data = json.loads(state_path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    return
                changed = False
                for bucket_name in ("auth_expired", "reauth_backoff"):
                    bucket = data.get(bucket_name)
                    if isinstance(bucket, dict) and exp_key in bucket:
                        bucket.pop(exp_key, None)
                        changed = True
                if changed:
                    io_utils.atomic_write_json(state_path, data, mode=0o600)
        except Exception:
            pass

    def write_metadata(
        self,
        channel: str,
        *,
        status: str,
        auth_method: str = "",
        note: str = "",
    ) -> dict[str, Any]:
        ch = _safe_channel(channel)
        data = {
            "channel": ch,
            "status": status,
            "auth_method": auth_method,
            "note": note,
            "last_checked_at": int(time.time()),
        }
        p = self.metadata_path(ch)
        with io_utils.file_lock(p):
            io_utils.atomic_write_json(p, data, mode=0o600)
        if status == "AUTH_OK" and not private_trace.background():
            self._clear_deadline_auth_expired(ch)
        return data


class EphemeralTakeoverServer:
    """Private-network, single-use-token, auto-expiring live browser takeover server (Plan 1A).

    Binds ONLY to `bind_host` (default `127.0.0.1`, or explicit private Tailscale IP via
    `TAKEOVER_BIND_HOST`). Never binds `0.0.0.0`. Shuts down automatically after `ttl_seconds`
    or as soon as `is_authenticated_fn()` returns True.
    """

    def __init__(
        self,
        *,
        channel: str,
        screenshot_fn: Callable[[], bytes],
        click_fn: Callable[[float, float], None],
        type_fn: Callable[[str], None],
        is_authenticated_fn: Callable[[], bool],
        scroll_fn: Callable[[int], None] | None = None,
        key_fn: Callable[[str], None] | None = None,
        finish_fn: Callable[[], None] | None = None,
        pointer_fn=None,
        frame_info=dict,
        bind_host: str | None = None,
        advertise_host: str | None = None,
        ttl_seconds: int = 900,
        use_quick_tunnel: bool | None = None,
    ) -> None:
        tunnel_mode = os.environ.get("TAKEOVER_TUNNEL_MODE", "auto").strip().lower()
        public_base_url = os.environ.get("TAKEOVER_PUBLIC_BASE_URL", "").strip().rstrip("/")
        static_port_raw = os.environ.get("TAKEOVER_STATIC_PORT", "").strip()
        funnel_port_raw = os.environ.get("TAKEOVER_FUNNEL_PORT", "443").strip()
        self._static_port = int(static_port_raw) if static_port_raw.isdigit() else 0
        self._funnel_port = int(funnel_port_raw) if funnel_port_raw.isdigit() else 443
        self._public_base_url = public_base_url if public_base_url.startswith("https://") else ""

        fallback_host = (bind_host or os.environ.get("TAKEOVER_BIND_HOST", "127.0.0.1")).strip() or "127.0.0.1"
        if ipaddress.ip_address(fallback_host).is_unspecified:
            raise ValueError("安全红线：实时接管窗口禁止绑定 0.0.0.0，请仅绑定 127.0.0.1 或私有 Tailscale 内网 IP")
        self._fallback_bind_host = fallback_host

        if use_quick_tunnel is False or tunnel_mode in {"none", "off", "private", "tailscale"}:
            self._tunnel_chain: list[str] = []
        elif use_quick_tunnel is True:
            self._tunnel_chain = ["cloudflared"] if resolve_cloudflared_bin() else []
        elif tunnel_mode in {"public_base_url", "static"}:
            self._tunnel_chain = ["public_base_url"] if self._public_base_url else []
        elif tunnel_mode in {"tailscale_funnel", "funnel"}:
            self._tunnel_chain = ["tailscale_funnel"]
        elif tunnel_mode == "cloudflared":
            self._tunnel_chain = ["cloudflared"]
        else:
            chain: list[str] = []
            if self._public_base_url:
                chain.append("public_base_url")
            # Quick tunnel first: it needs no account or tailnet console setup. Funnel is a
            # fallback for hosts that already enabled it (one-time admin console action).
            if resolve_cloudflared_bin():
                chain.append("cloudflared")
            if resolve_tailscale_bin():
                chain.append("tailscale_funnel")
            self._tunnel_chain = chain

        self._want_tunnel = bool(self._tunnel_chain)
        host = "127.0.0.1" if self._want_tunnel else fallback_host
        self.channel = channel
        self.bind_host = host
        self.advertise_host = (advertise_host or os.environ.get("TAKEOVER_ADVERTISE_HOST", fallback_host)).strip() or fallback_host
        self.ttl_seconds = max(1, int(ttl_seconds))
        self.token = secrets.token_urlsafe(24)
        self.expires_at = time.time() + self.ttl_seconds
        self._screenshot_fn = screenshot_fn
        self._click_fn = click_fn
        self._type_fn = type_fn
        self._is_authenticated_fn = is_authenticated_fn
        self._scroll_fn = scroll_fn
        self._key_fn = key_fn
        self._finish_fn = finish_fn
        self.pointer_fn = pointer_fn
        self.frame_info = frame_info
        self.admission = takeover_http.Admission(self)
        self._done_event = threading.Event()
        self._authenticated = False
        self._httpd: socketserver.TCPServer | None = None
        self._thread: threading.Thread | None = None
        self._tunnel: TailscaleFunnelTunnel | CloudflareQuickTunnel | None = None
        self._public_origin: str = ""
        self.tunnel_mode_used: str = "private_bind"
        self.tunnel_error: str = ""
        self._port = 0

    @property
    def url(self) -> str:
        if self._public_origin:
            return f"{self._public_origin}/?token={self.token}"
        return f"http://{self.advertise_host}:{self._port}/?token={self.token}"

    @property
    def is_public_https(self) -> bool:
        return bool(self._public_origin)

    @property
    def authenticated(self) -> bool:
        return self._authenticated

    def start(self) -> str:
        class ReusableTCPServer(socketserver.ThreadingTCPServer):
            allow_reuse_address = True
            daemon_threads = True
            owner = self

            def handle_error(self, request, client_address):
                # In particular, never dump a browser request on disconnect.
                pass

        Handler = takeover_http.PhoneHandler
        bind_port = self._static_port if ("public_base_url" in self._tunnel_chain and self._static_port > 0) else 0
        self._httpd = ReusableTCPServer((self.bind_host, bind_port), Handler)
        self._port = int(self._httpd.server_address[1])
        self._thread = threading.Thread(target=self._httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()

        errors: list[str] = []
        for mode in self._tunnel_chain:
            if mode == "public_base_url" and self._public_base_url:
                self._public_origin = self._public_base_url
                self.tunnel_mode_used = "public_base_url"
                break
            if mode == "tailscale_funnel":
                ts_bin = resolve_tailscale_bin()
                if not ts_bin:
                    errors.append("tailscale_funnel: tailscale binary not found")
                    continue
                try:
                    tunnel = TailscaleFunnelTunnel(self._port, ts_bin, https_port=self._funnel_port)
                    self._public_origin = tunnel.start()
                    self._tunnel = tunnel
                    self.tunnel_mode_used = "tailscale_funnel"
                    break
                except Exception as exc:
                    errors.append(f"tailscale_funnel: {exc}")
            elif mode == "cloudflared":
                cf_bin = resolve_cloudflared_bin()
                if not cf_bin:
                    errors.append("cloudflared: cloudflared binary not found")
                    continue
                try:
                    tunnel = CloudflareQuickTunnel(self._port, cf_bin)
                    self._public_origin = tunnel.start()
                    self._tunnel = tunnel
                    self.tunnel_mode_used = "cloudflared"
                    break
                except Exception as exc:
                    errors.append(f"cloudflared: {exc}")

        if not self._public_origin:
            self.tunnel_mode_used = "private_bind"
            self.tunnel_error = "；".join(errors)
            # Rebind from 127.0.0.1 to fallback private bind host if that address is actually assignable.
            if self._fallback_bind_host != self.bind_host:
                try:
                    new_httpd = ReusableTCPServer((self._fallback_bind_host, 0), Handler)
                except OSError as exc:
                    self.tunnel_error = "；".join(
                        [e for e in (self.tunnel_error, f"private_bind({self._fallback_bind_host}): {exc}") if e]
                    )
                    self.advertise_host = self.bind_host
                else:
                    old_httpd = self._httpd
                    self._httpd = new_httpd
                    self.bind_host = self._fallback_bind_host
                    self._port = int(self._httpd.server_address[1])
                    self._thread = threading.Thread(target=self._httpd.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
                    self._thread.start()
                    if old_httpd is not None:
                        try:
                            old_httpd.shutdown()
                            old_httpd.server_close()
                        except Exception:
                            pass
        return self.url

    def wait_until_authenticated_or_timeout(self) -> bool:
        while time.time() < self.expires_at and not self._done_event.wait(timeout=1):
            pass
        self.stop()
        return self._authenticated

    def stop(self) -> None:
        self.expires_at = 0
        if self._tunnel is not None:
            self._tunnel.stop()
            self._tunnel = None
        if self._httpd is not None:
            try:
                self._httpd.shutdown()
                self._httpd.server_close()
            except Exception:
                pass
            self._httpd = None


DEFAULT_QR_SELECTORS: tuple[str, ...] = (
    "img[src*='qr' i]:visible",
    "img[id*='qr' i]:visible",
    "img[alt*='二维码']:visible",
    "canvas#qrcode:visible",
    "#qrcode:visible",
    ".qrcode:visible",
    ".qr-code:visible",
)


def capture_qr_code(page: Any, *, channel: str, session_mgr: SessionManager) -> Path | None:
    """Screenshot the first visible login QR so it can be scanned straight from Telegram."""
    for sel in DEFAULT_QR_SELECTORS:
        try:
            loc = page.locator(sel).first
            if loc.count() == 0:
                continue
            box = loc.bounding_box() or {}
            # Login QRs are large (>=120px); footer "follow us" codes are small.
            if box.get("width", 0) < 120 or box.get("height", 0) < 120:
                continue
            path = session_mgr.artifact_path(channel, "qr_login")
            loc.screenshot(path=str(path))
            return path
        except Exception:
            continue
    return None


@takeover_jobs.resumable
def run_playwright_takeover(
    *,
    live_page=None, passwords=(),
    session_mgr: SessionManager,
    channel: str,
    portal_url: str,
    is_logged_in_fn: Callable[[Any], bool],
    validate_page: Callable[[Any], None] | None = None,
    before_capture_fn: Callable[[Any], None] | None = None,
    on_ready_fn: takeover_jobs.Delivery | None = None,
    on_qr_fn: Callable[[Path], None] | None = None,
    ttl_seconds: int = 300,
    viewport: dict[str, int] | None = None,
    allow_web_takeover: bool = True,
) -> dict[str, Any]:
    """Use a caller's live login page or open and prepare the registered entry point."""
    delivery = on_ready_fn if allow_web_takeover else None
    check = validate_page or takeover_live.checker(portal_url, channel)

    def run(page):
        return takeover_live.login(page, channel, portal_url, session_mgr, is_logged_in_fn,
                                   delivery, qr=on_qr_fn, ttl=ttl_seconds, check=check, passwords=passwords)

    if live_page is not None:
        return run(live_page)
    with session_mgr.open_persistent_context(channel, viewport=viewport) as (_, page, _):
        page.goto(portal_url, wait_until="domcontentloaded", timeout=30000)
        page.wait_for_timeout(1500)
        check(page)
        if before_capture_fn and not poll_login(is_logged_in_fn, page):
            before_capture_fn(page)
            check(page)
        return run(page)


PREFILL_ALLOWED_ACTIONS = frozenset(
    {"goto", "wait", "click", "click_at", "check", "select", "fill", "upload", "verify_text", "scroll_to"}
)
PREFILL_FORBIDDEN_CLICK_KEYWORDS: tuple[str, ...] = (
    "提交",
    "发送",
    "立即发送",
    "确认提交",
    "确认发送",
    "缴费",
    "支付",
    "立即支付",
    "删除",
    "撤诉",
    "submit",
    "send",
    "pay",
)


def _contains_forbidden_click_kw(text: str) -> str | None:
    low = str(text or "").strip().lower()
    for kw in PREFILL_FORBIDDEN_CLICK_KEYWORDS:
        if kw in low:
            return kw
    return None


def validate_prefill_spec(spec: dict[str, Any]) -> dict[str, Any]:
    """Validate declarative prefill-and-handover spec before launching Playwright.

    Enforces fail-closed boundaries:
      - only http/https portal URLs;
      - only whitelisted prefill step actions;
      - click steps cannot target submit/send/pay/delete controls (the final submit belongs to the
        approved auto-submit path or to a human in the 1A takeover view);
      - upload files must exist and be non-empty local files.
    """
    if not isinstance(spec, dict):
        raise ValueError("prefill spec 必须是 JSON 对象")
    portal_url = str(spec.get("portal_url") or "").strip()
    if not (portal_url.startswith("http://") or portal_url.startswith("https://")):
        raise ValueError("prefill spec 缺少合法的 http/https portal_url")
    from trusted_runtime import validate_public_portal_url
    validate_public_portal_url(portal_url)
    channel = re.sub(r"[^a-zA-Z0-9_.-]+", "_", str(spec.get("channel") or "generic_web").strip()) or "generic_web"
    display_name = str(spec.get("display_name") or channel).strip()
    raw_steps = spec.get("steps")
    if raw_steps is None:
        raw_steps = []
    if not isinstance(raw_steps, list):
        raise ValueError("prefill spec 的 steps 必须是列表")

    normalized_steps: list[dict[str, Any]] = []
    for idx, step in enumerate(raw_steps):
        if not isinstance(step, dict):
            raise ValueError(f"steps[{idx}] 必须是对象")
        action = str(step.get("action") or "").strip().lower()
        if action not in PREFILL_ALLOWED_ACTIONS:
            raise ValueError(f"steps[{idx}] 不支持的动作：{action!r}")
        item = dict(step)
        item["action"] = action
        if action == "goto":
            target_url = str(item.get("url") or "").strip()
            if not re.match(r"^https?://", target_url):
                raise ValueError(f"steps[{idx}] goto 缺少合法 http/https url")
            validate_public_portal_url(target_url)
            if urllib.parse.urlsplit(target_url).hostname != urllib.parse.urlsplit(portal_url).hostname:
                raise ValueError(f"安全红线：steps[{idx}] goto 只允许跳转与 portal_url 同主机的地址")
        elif action in ("click", "click_at"):
            for field in ("selector", "text", "label"):
                hit = _contains_forbidden_click_kw(str(item.get(field) or ""))
                if hit:
                    raise ValueError(f"安全红线：prefill 步骤 steps[{idx}] 禁止自动点击含「{hit}」的提交/发送/支付按钮")
        elif action == "upload":
            raw_files = item.get("files")
            if isinstance(raw_files, str):
                raw_files = [raw_files]
            if not isinstance(raw_files, list) or not raw_files:
                raise ValueError(f"steps[{idx}] upload 缺少 files 列表")
            resolved_files: list[str] = []
            for fp in raw_files:
                p = Path(str(fp)).expanduser()
                if not p.is_file() or p.stat().st_size <= 0:
                    raise ValueError(f"steps[{idx}] 待上传文件不存在或为空：{p}")
                resolved_files.append(str(p.resolve()))
            item["files"] = resolved_files
        if action != "upload" and item.get("files"):
            raise ValueError(f"安全红线：steps[{idx}] 仅 upload 动作允许携带 files 字段")
        normalized_steps.append(item)

    receipt_keywords = [
        str(k).strip()
        for k in (spec.get("receipt_keywords") or ["提交成功", "查询码", "受理编号", "信访编号", "反映成功"])
        if str(k).strip()
    ]
    sms_submit_norm: dict[str, Any] | None = None
    raw_sms = spec.get("sms_submit")
    if raw_sms is not None:
        if not isinstance(raw_sms, dict):
            raise ValueError("prefill spec 的 sms_submit 必须是对象")
        send_sel = str(raw_sms.get("send_button_selector") or "").strip()
        code_sel = str(raw_sms.get("code_input_selector") or "").strip()
        submit_sel = str(raw_sms.get("submit_button_selector") or "").strip()
        if not (send_sel and code_sel and submit_sel):
            raise ValueError("sms_submit 必须同时提供 send_button_selector、code_input_selector、submit_button_selector")
        sms_preset = str(raw_sms.get("sms_preset") or "petition-sms").strip()
        if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{1,63}", sms_preset):
            raise ValueError(f"sms_submit.sms_preset 非法：{sms_preset!r}")
        raw_kws = raw_sms.get("sms_keywords") or ["信访", "网上信访", "政务短信", "统一身份认证"]
        sms_kws = [str(k).strip() for k in raw_kws if str(k).strip()]
        raw_cap = raw_sms.get("captcha_selectors") or []
        cap_sels = [str(s).strip() for s in raw_cap if str(s).strip()]
        sms_submit_norm = {
            "send_button_selector": send_sel,
            "code_input_selector": code_sel,
            "submit_button_selector": submit_sel,
            "sms_preset": sms_preset,
            "sms_keywords": sms_kws,
            "sms_timeout_seconds": max(15, min(120, int(raw_sms.get("sms_timeout_seconds") or 45))),
            "captcha_selectors": cap_sels,
        }
    captcha_norm = _normalize_captcha_spec(spec.get("captcha"))
    if captcha_norm is None and sms_submit_norm and sms_submit_norm.get("captcha_selectors"):
        captcha_norm = _normalize_captcha_spec({"image_selectors": sms_submit_norm["captcha_selectors"]})
    elif captcha_norm is not None and sms_submit_norm and sms_submit_norm.get("captcha_selectors"):
        captcha_norm["image_selectors"] = list(
            dict.fromkeys(captcha_norm["image_selectors"] + sms_submit_norm["captcha_selectors"])
        )

    submit_norm: dict[str, Any] | None = None
    raw_submit = spec.get("submit")
    if raw_submit is not None:
        if not isinstance(raw_submit, dict):
            raise ValueError("prefill spec 的 submit 必须是对象")
        submit_sel = str(raw_submit.get("submit_button_selector") or "").strip()
        if not submit_sel:
            raise ValueError("submit 必须提供 submit_button_selector")
        submit_norm = {"submit_button_selector": submit_sel}

    return {
        "portal_url": portal_url,
        "channel": channel,
        "display_name": display_name,
        "steps": normalized_steps,
        "receipt_keywords": receipt_keywords,
        "sms_submit": sms_submit_norm,
        "captcha": captcha_norm,
        "submit": submit_norm,
    }


def _normalize_captcha_spec(raw: Any) -> dict[str, Any] | None:
    """Normalize the optional `captcha` block: selectors, kind, length and retry budget."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("prefill spec 的 captcha 必须是对象")
    raw_sels = raw.get("image_selectors") or []
    if isinstance(raw_sels, str):
        raw_sels = [raw_sels]
    if not isinstance(raw_sels, list):
        raise ValueError("captcha.image_selectors 必须是字符串或字符串列表")
    image_sels = [str(s).strip() for s in raw_sels if str(s).strip()]
    kind = str(raw.get("kind") or "alnum").strip().lower()
    if kind not in {"alnum", "arithmetic"}:
        raise ValueError(f"captcha.kind 仅支持 alnum 或 arithmetic：{kind!r}")
    default_len = 4
    try:
        min_len = max(1, int(raw.get("min_length") or default_len))
        max_len = max(min_len, int(raw.get("max_length") or default_len))
        attempts = max(1, min(5, int(raw.get("max_attempts") or 2)))
    except (TypeError, ValueError) as exc:
        raise ValueError("captcha.min_length/max_length/max_attempts 必须是整数") from exc
    try:
        confirm_wait = max(0, min(15000, int(raw.get("confirm_wait_ms") or 1500)))
    except (TypeError, ValueError) as exc:
        raise ValueError("captcha.confirm_wait_ms 必须是整数") from exc
    return {
        "image_selectors": image_sels,
        "input_selector": str(raw.get("input_selector") or "").strip(),
        "refresh_selector": str(raw.get("refresh_selector") or "").strip(),
        "confirm_selector": str(raw.get("confirm_selector") or "").strip(),
        "confirm_wait_ms": confirm_wait,
        "kind": kind,
        "min_length": min_len,
        "max_length": max_len,
        "max_attempts": attempts,
    }


@channel_login.operation
def execute_prefill_steps(
    page: Any,
    steps: list[dict[str, Any]],
    *,
    channel: str = "",
    ai_fallback_runner: Any | None = None,
) -> dict[str, Any]:
    """Execute validated declarative prefill steps on an open Playwright page (never clicks submit).

    When `ai_fallback_runner` (`WebAgentRunner`) is supplied and a static step fails (e.g., an
    unexpected announcement/confirmation modal blocks the control or a selector drifted), hands
    the live page to the visual agent to clear the blocker and retries the step once.
    """
    uploaded_files: list[str] = []
    verified_uploads: list[str] = []
    warnings: list[str] = []
    ai_recoveries: list[dict[str, Any]] = []
    steps_run = 0
    import form_job
    import form_review
    job = form_review.static_job(page, ai_fallback_runner, steps)

    def _run_single_step(idx: int, step: dict[str, Any]) -> None:
        action = step["action"]
        selector = str(step.get("selector") or "").strip()
        timeout_ms = max(1000, min(65000, int(step.get("timeout_ms") or 15000)))
        handled = form_job.static_step(job, step, idx)
        if handled and action != "upload":
            return
        if action == "goto":
            job.url = str(step.get("url") or "")
            page.goto(str(step.get("url") or ""), wait_until="domcontentloaded", timeout=timeout_ms)
            page.wait_for_timeout(min(5000, int(step.get("post_wait_ms") or 1200)))
        elif action == "wait":
            if selector:
                state = str(step.get("state") or "visible")
                page.locator(selector).first.wait_for(state=state, timeout=timeout_ms)
            ms = int(step.get("ms") or 0)
            if ms > 0:
                page.wait_for_timeout(min(65000, ms))
        elif action == "click":
            loc = page.locator(selector).first
            loc.wait_for(state="visible", timeout=timeout_ms)
            form_job.legacy_check(loc)
            loc.click(timeout=timeout_ms)
        elif action == "check":
            loc = page.locator(selector).first
            loc.check(force=bool(step.get("force")), timeout=timeout_ms)
        elif action == "select":
            loc = page.locator(selector).first
            loc.wait_for(state="visible", timeout=timeout_ms)
            if "label" in step and step["label"] is not None:
                loc.select_option(label=str(step["label"]), timeout=timeout_ms)
            else:
                loc.select_option(value=str(step.get("value") or ""), timeout=timeout_ms)
        elif action == "fill":
            loc = page.locator(selector).first
            loc.wait_for(state="visible", timeout=timeout_ms)
            loc.fill(str(step.get("value") or ""), timeout=timeout_ms)
        elif action == "upload":
            files = [str(f) for f in (step.get("files") or [])]
            loc = job.upload_node if handled else page.locator(selector).first
            if not handled:
                ok, message = form_review.upload(page, loc, files, timeout_ms)
                if not ok:
                    raise ValueError(message)
            uploaded_files.extend(Path(fp).name for fp in files)
            verified_uploads.extend(Path(fp).name for fp in files)
        elif action == "verify_text":
            expected = str(step.get("expected") or "")
            target_text = (page.locator(selector).first.inner_text(timeout=timeout_ms) if selector else page.inner_text("body")) or ""
            if expected and expected not in target_text:
                warnings.append(f"steps[{idx}] 页面未检测到预期文本：{expected[:40]}")
        elif action == "scroll_to":
            loc = page.locator(selector).first
            loc.scroll_into_view_if_needed(timeout=timeout_ms)

    for idx, step in enumerate(steps):
        try:
            _run_single_step(idx, step)
        except Exception as exc:
            if form_job.stop_static(exc, ai_fallback_runner):
                raise
            # Seamless L0/L1 -> L2 recovery on the live page (clear unexpected modal / self-heal step)
            goal_desc = f"解决当前页面遮挡弹窗或定位漂移，完成预填步骤 {step['action']}（选择器 {step.get('selector', '')}）"
            rec_res = ai_fallback_runner.run(
                page,
                goal=goal_desc,
                field_values={"step_value": str(step.get("value") or "")} if step.get("value") else None,
                upload_map={"step_upload": list(step.get("files") or [])} if (step["action"] == "upload" and step.get("files")) else None,
                allow_final_submit=False,
                max_steps=4,
            )
            ai_recoveries.append({"step_idx": idx, "action": step["action"], "status": rec_res.get("status")})
            # Only skip retrying the original step if the agent actually executed that intended
            # step target (a modal-dismiss click must NOT be treated as completing a form click).
            step_sel = str(step.get("selector") or "").strip()
            already_done_by_agent = False
            for t in rec_res.get("trajectory") or []:
                if not isinstance(t, dict) or not t.get("ok") or t.get("action") != step["action"]:
                    continue
                if step["action"] == "click":
                    if not t.get("in_modal") and step_sel and t.get("selector") == step_sel:
                        already_done_by_agent = True
                        break
                else:
                    already_done_by_agent = True
                    break
            if already_done_by_agent:
                warnings.append(f"steps[{idx}] 已由 L2 视觉代理直接自愈完成（{step['action']}）")
            else:
                _run_single_step(idx, step)
        form_review.remember_static(job, step, idx)
        steps_run += 1
    form_job.static_finish(job)
    verified_uploads = form_review.static_notes(job, verified_uploads, warnings)

    out: dict[str, Any] = {
        "ok": True,
        "steps_run": steps_run, "pages": job.metrics,
        "uploaded_files": uploaded_files,
        "verified_uploads": verified_uploads,
        "warnings": warnings,
    }
    if ai_recoveries:
        out["ai_recoveries"] = ai_recoveries
    return out


@require_petition_receipt
@takeover_jobs.resumable
def run_prefill_takeover(
    *,
    session_mgr: SessionManager,
    spec: dict[str, Any],
    on_ready_fn: takeover_jobs.Delivery | None = None,
    ttl_seconds: int = 300,
    viewport: dict[str, int] | None = None,
    challenge_store: Any = None,
    notify_photo_fn: Callable[[Path, str], None] | None = None,
    notify_text_fn: Callable[[str], None] | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Prefill a web form + upload attachments in Playwright, read any image CAPTCHA, then hand
    over the live browser via Plan 1A so the owner only finishes slider/face/QR and clicks Submit.
    """
    norm = validate_prefill_spec(spec)
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError("当前环境未安装 Playwright，请使用 uv run --with playwright 启动") from exc

    vp = viewport or {"width": 1280, "height": 900}
    chrome_bin = resolve_chromium_bin()
    channel = web_profile(norm["portal_url"], norm["channel"])

    with session_mgr.profile_lock(channel) as locked_profile, sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            user_data_dir=str(locked_profile),
            executable_path=chrome_bin,
            headless=True,
            user_agent=DESKTOP_USER_AGENT,
            args=DESKTOP_CHROMIUM_ARGS,
            viewport=vp,
        )
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            session_mgr.restore_browser(ctx, channel)
            page.goto(norm["portal_url"], wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(1500)

            import web_agent_runner as war
            eff_env = env if env is not None else os.environ
            live_agent = war.WebAgentRunner(
                channel=channel, require_receipt=spec.get("petition_receipt_required", False),
                artifact_dir=session_mgr.artifacts_dir, session_mgr=session_mgr,
                challenge_store=challenge_store,
                notify_photo_fn=notify_photo_fn,
                notify_text_fn=notify_text_fn,
                env=eff_env,
            )

            prefill_report = execute_prefill_steps(
                page,
                norm["steps"],
                channel=channel,
                ai_fallback_runner=live_agent if str(eff_env.get("WEB_AGENT_FALLBACK", "on")).strip().lower() not in {"0", "false", "off", "no"} else None,
            )
            prefill_shot = session_mgr.artifact_path(channel, "prefill_ready")
            try:
                prefill_shot.write_bytes(page.screenshot(full_page=True))
            except Exception:
                prefill_shot.write_bytes(page.screenshot(full_page=False))

            # Read the image CAPTCHA before handing over, so the owner only clicks Submit when OCR
            # worked; slider/face/QR challenges stay for the human takeover path.
            captcha_outcome = auto_solve_page_captcha(
                page,
                channel=channel,
                session_mgr=session_mgr,
                cfg=norm.get("captcha"),
                challenge_store=challenge_store, notify_photo_fn=notify_photo_fn, env=eff_env,
            )
            if captcha_outcome.get("status") == "unanswered":
                return dict(ok=False, status="NEEDS_USER_INPUT", note="还没有收到图片验证码。")
            prefill_report["captcha"] = {k: v for k, v in captcha_outcome.items() if k != "code"}

            return takeover_live.form(page, on_ready_fn, session_mgr, norm, channel, prefill_shot, prefill_report)
        finally:
            ctx.close()


DEFAULT_CAPTCHA_DETECT_SELECTORS: tuple[str, ...] = (
    "img[src*='captcha' i]:visible",
    "img[src*='verify' i]:visible",
    "img[src*='yzm' i]:visible",
    "img[id*='captcha' i]:visible",
    "img[id*='yzm' i]:visible",
    ".geetest_holder:visible",
    ".nc_wrapper:visible",
    ".tcaptcha-transform:visible",
    "iframe[src*='captcha' i]:visible",
)


def _has_visible_captcha(page: Any, extra_selectors: list[str] | None = None) -> str:
    """Return matching CSS selector if a visible graphic/slider CAPTCHA challenge is present."""
    for sel in tuple(extra_selectors or ()) + DEFAULT_CAPTCHA_DETECT_SELECTORS:
        try:
            if page.locator(sel).count() > 0:
                return sel
        except Exception:
            continue
    return ""


DEFAULT_CAPTCHA_INPUT_SELECTORS: tuple[str, ...] = (
    "input[placeholder*='验证码']:visible",
    "input[placeholder*='图形码']:visible",
    "input[name*='captcha' i]:visible",
    "input[id*='captcha' i]:visible",
    "input[name*='yzm' i]:visible",
    "input[id*='yzm' i]:visible",
)
_CAPTCHA_OCR_TAGS = frozenset({"IMG", "CANVAS", "SVG"})


def _first_visible_selector(page: Any, selectors: tuple[str, ...] | list[str]) -> str:
    for sel in tuple(selectors):
        try:
            if page.locator(sel).count() > 0:
                return sel
        except Exception:
            continue
    return ""


def _captcha_tag(page: Any, selector: str) -> str:
    try:
        return str(page.locator(selector).first.evaluate("el => el.tagName") or "").upper()
    except Exception:
        return ""


_PORTAL_TIP_SELECTORS: tuple[str, ...] = (
    "[class*='TipMsg']",
    ".tip-msg",
    ".msgtip",
    ".layui-layer-content",
    ".el-message__content",
)


def extend_page_ajax_timeout(page: Any, *, min_ms: int = 60000) -> None:
    """Raise the page's jQuery AJAX timeout before submit.

    Several gov portals hard-code `timeout: 10000`; the server needs longer, so the browser
    aborts the submit and shows nothing at all. This wraps `$.ajax` once so slow submissions
    still return their `{status,msg}` receipt instead of silently failing.
    """
    try:
        page.evaluate(
            """(minMs) => {
              try {
                const jq = window.jQuery || window.$;
                if (!jq || !jq.ajax || jq.__dshTimeoutPatched) return;
                const original = jq.ajax;
                jq.ajax = function (options) {
                  if (options && typeof options === "object" && typeof options.timeout === "number" && options.timeout < minMs) {
                    options.timeout = minMs;
                  }
                  return original.apply(this, arguments);
                };
                jq.__dshTimeoutPatched = true;
              } catch (e) {}
            }""",
            int(min_ms),
        )
    except Exception:
        pass


def visible_tip_text(page: Any) -> str:
    for sel in _PORTAL_TIP_SELECTORS:
        try:
            loc = page.locator(sel).first
            if loc.count() == 0:
                continue
            text = re.sub(r"\s+", " ", loc.inner_text(timeout=800) or "").strip()
            if text and text not in {"确定", "取消"}:
                return text[:200]
        except Exception:
            continue
    return ""


def _install_dialog_capture(page: Any, target: dict[str, str] | None = None) -> dict[str, str]:
    """Accept and remember JS alert/confirm text into `target` (gov portals announce receipts this way)."""
    captured: dict[str, str] = target if target is not None else {}

    def _on_dialog(dialog: Any) -> None:
        try:
            captured["message"] = re.sub(r"\s+", " ", str(dialog.message or "")).strip()[:500]
        except Exception:
            captured["message"] = ""
        try:
            dialog.accept()
        except Exception:
            pass

    try:
        page.on("dialog", _on_dialog)
    except Exception:
        pass
    return captured


def _receipt_text(page: Any, captured: dict, keywords: list, before: str | None) -> str:
    text = (page_body(page) or "") + "\n" + str(captured.get("message") or "")
    return submission_text_evidence(text, before, keywords)[0]


def auto_solve_page_captcha(
    page: Any,
    *,
    channel: str,
    session_mgr: SessionManager,
    cfg: dict[str, Any] | None = None,
    challenge_store: Any | None = None,
    notify_photo_fn: Callable[[Path, str], None] | None = None,
    human_fallback: bool = True,
    solver_fn: Callable[..., Any] | None = None,
    env: Mapping[str, str] = os.environ,
) -> dict[str, Any]:
    """Read a visible *image/arithmetic* CAPTCHA on an already-open page and fill its input.

    Order: Gemini / local OCR (bounded retries with a refresh click) -> Telegram human relay
    (send the cropped image, owner replies the characters) -> give up so the caller can fall
    back to a live takeover. Slider / face / QR widgets are never guessed: the page element is
    checked first and non-image challenges return `unresolved` immediately.

    The recognized code stays in memory only; this function never logs it.
    """
    cfg = cfg or {}
    image_selectors = tuple(cfg.get("image_selectors") or ()) + DEFAULT_CAPTCHA_DETECT_SELECTORS
    image_sel = _first_visible_selector(page, image_selectors)
    if not image_sel:
        return {"status": "no_captcha"}
    if _captcha_tag(page, image_sel) not in _CAPTCHA_OCR_TAGS:
        # Slider / drag puzzles: estimate the gap with the vision model and drag the handle.
        # Face and QR remain human checks (QR is delivered separately as a scannable image).
        import slider_solver

        slider = slider_solver.solve_slider(page, session_mgr=session_mgr, channel=channel, env=env)
        if slider.get("status") == "solved":
            return {
                "status": "solved_slider",
                "attempts": slider.get("attempts"),
                "ratio": slider.get("ratio"),
                "selector": image_sel,
            }
        return {
            "status": "unresolved",
            "reason": "非图片验证，请在页面上完成。",
            "selector": image_sel,
            "slider": slider,
        }

    input_sel = str(cfg.get("input_selector") or "").strip() or _first_visible_selector(
        page, DEFAULT_CAPTCHA_INPUT_SELECTORS
    )
    if not input_sel:
        return {"status": "unresolved", "reason": "未找到验证码输入框", "selector": image_sel}

    import captcha_solver as cs

    kind = str(cfg.get("kind") or "alnum")
    spec = cs.CaptchaSpec(
        kind=kind if kind in {"alnum", "arithmetic"} else "alnum",
        min_length=int(cfg.get("min_length") or 4),
        max_length=int(cfg.get("max_length") or 4),
        charset=cs.DEFAULT_ALNUM if kind != "arithmetic" else "0123456789",
    )
    policy = cs.CaptchaPolicy.load(env=env)
    solver = solver_fn or cs.solve_captcha

    confirm_sel = str(cfg.get("confirm_selector") or "").strip()
    confirm_wait = int(cfg.get("confirm_wait_ms") or 1500)

    def _confirm() -> None:
        """Click the dialog's 确定 after filling, which is what actually triggers the SMS."""
        if not confirm_sel:
            return
        try:
            page.locator(confirm_sel).first.click(timeout=8000)
        except Exception:
            return
        if confirm_wait > 0:
            page.wait_for_timeout(confirm_wait)

    shots: list[str] = []
    attempts = max(1, min(5, int(cfg.get("max_attempts") or policy.max_auto_attempts or 2)))
    refresh_sel = str(cfg.get("refresh_selector") or "").strip()
    last_shot = ""
    for attempt in range(1, attempts + 1):
        shot = session_mgr.artifact_path(channel, f"captcha_auto_{attempt}")
        try:
            page.locator(image_sel).first.screenshot(path=str(shot))
        except Exception:
            return {"status": "unresolved", "reason": "验证码截图失败", "selector": image_sel}
        shots.append(str(shot))
        last_shot = str(shot)
        result = solver(shot, spec, policy=policy, env=env) if policy.enabled else None
        if result is not None:
            try:
                page.locator(input_sel).first.fill(str(result.code), timeout=8000)
            except Exception:
                return {"status": "unresolved", "reason": "验证码输入框不可填", "selector": image_sel}
            _confirm()
            return {
                "status": "solved",
                "backend": getattr(result, "backend", ""),
                "attempts": attempt,
                "screenshot": last_shot,
                "shots": shots,
                "selector": image_sel,
            }
        if attempt < attempts:
            try:
                page.locator(refresh_sel or image_sel).first.click(timeout=5000)
            except Exception:
                pass
            page.wait_for_timeout(900)

    if not (human_fallback and challenge_store is not None):
        return {"status": "unresolved", "reason": "自动识码未成功", "selector": image_sel, "shots": shots}

    if notify_photo_fn is None:
        # A text-only prompt without the cropped image would force the owner to guess; hand over
        # to the live view instead so the page stays usable.
        return {"status": "unresolved", "reason": "自动识码未成功且未配置 Telegram 图片回传", "selector": image_sel}

    challenge = challenge_store.create_challenge(channel=channel, kind="captcha", ttl_seconds=300)
    chl_id = str(challenge.get("challenge_id") or "")
    caption = "请把这张图里的验证码回给我。"
    try:
        notify_photo_fn(Path(last_shot), caption)
        code = challenge_store.wait_for_code(chl_id, timeout_seconds=300)
        page.locator(input_sel).first.fill(str(code), timeout=8000)
        _confirm()
        return {
            "status": "human",
            "attempts": attempts,
            "screenshot": last_shot,
            "shots": shots,
            "selector": image_sel,
        }
    except Exception:
        return {"status": "unanswered", "selector": image_sel, "shots": shots}
    finally:
        try:
            challenge_store.clear()
        except Exception:
            pass


@require_petition_receipt
@takeover_jobs.resumable
def run_prefill_auto_submit(
    *,
    session_mgr: SessionManager,
    spec: dict[str, Any],
    approval_verified: bool,
    on_takeover_ready_fn: takeover_jobs.Delivery | None = None,
    notify_text_fn: Callable[[str], None] | None = None,
    notify_photo_fn: Callable[[Path, str], None] | None = None,
    challenge_store: Any | None = None,
    ttl_seconds: int = 300,
    viewport: dict[str, int] | None = None,
    env: dict[str, str] | os._Environ[str] = os.environ,
    sms_opener: Callable[..., Any] | None = None,
    override_code_fn: Callable[[], str | None] | None = None,
    solver_fn: Callable[..., Any] | None = None,
    isolated_session: bool = False,
    pre_submit_hook: Callable[[Any], None] | None = None,
) -> dict[str, Any]:
    """Prefill a form, clear its image CAPTCHA and submit after ApprovalStore verification.

    Safety invariants:
      - Fails closed unless `approval_verified=True` (caller must verify ApprovalStore first).
      - Graphic/arithmetic CAPTCHAs are read automatically (Gemini/local OCR, refresh + retry),
        then relayed to Telegram for a one-line reply if OCR fails; SMS OTP uses the silent
        relay or a Telegram reply. No browser handover link is sent for these cases.
      - Slider/face/QR checks are never guessed or auto-submitted: the already-filled page is
        handed over through EphemeralTakeoverServer (public HTTPS tunnel).
    """
    if not approval_verified:
        raise RuntimeError("安全红线：prefill-submit 必须先通过 ApprovalStore 审批闸门核验")
    norm = validate_prefill_spec(spec)
    sms_cfg = norm.get("sms_submit")
    submit_cfg = norm.get("submit")
    if not sms_cfg and not submit_cfg:
        raise ValueError("prefill spec 缺少 submit 或 sms_submit 配置，无法执行自动提交")

    import sms_relay as sr

    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise RuntimeError("当前环境未安装 Playwright，请使用 uv run --with playwright 启动") from exc

    vp = viewport or {"width": 1280, "height": 900}
    chrome_bin = resolve_chromium_bin()
    channel = web_profile(norm["portal_url"], norm["channel"])

    dialog_text: dict[str, str] = {}
    extra_pages: list[Any] = []
    submit_responses: list[dict[str, str]] = []

    before_click = None
    response_offset = 0
    clicked_at = 0.0

    def _begin_submit(page: Any) -> None:
        nonlocal before_click, response_offset, clicked_at
        baseline = click_window.body(page)
        if clicked_at and baseline is not None:
            baseline = before_click + "\n" + baseline if before_click is not None else None
        before_click = baseline
        response_offset = len(submit_responses)
        clicked_at = time.time()

    def _response_verdict() -> dict:
        return classify_submit_response(responses_since(submit_responses, response_offset, clicked_at), norm["receipt_keywords"], before_click)

    def _on_new_page(new_page: Any) -> None:
        extra_pages.append(new_page)
        _install_dialog_capture(new_page, dialog_text)

    receipt_page: list[Any] = []

    def _detect_receipt(page: Any) -> str:
        for candidate in [page] + extra_pages:
            try:
                kw = _receipt_text(candidate, dialog_text, norm["receipt_keywords"], before_click)
            except Exception:
                kw = ""
            if kw:
                receipt_page[:] = [candidate]
                return kw
        return ""

    def _handover_live_page(page: Any, prefill_shot: Path, prefill_report: dict[str, Any], reason: str) -> dict[str, Any]:
        return takeover_live.form(page, on_takeover_ready_fn, session_mgr, norm, channel, prefill_shot,
                                  prefill_report, begin=_begin_submit, detect=_detect_receipt, reason=reason)

    from trusted_runtime import install_public_url_guard
    with session_mgr.profile_lock(channel) as locked_profile, tempfile.TemporaryDirectory(prefix="prefill-anon-") as anon_prof, sync_playwright() as pw:
        eff_profile = Path(anon_prof) if isolated_session else locked_profile
        ctx = pw.chromium.launch_persistent_context(
            user_data_dir=str(eff_profile),
            executable_path=chrome_bin,
            headless=True,
            user_agent=DESKTOP_USER_AGENT,
            args=DESKTOP_CHROMIUM_ARGS,
            viewport=vp,
        )
        try:
            install_public_url_guard(ctx)
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.set_default_timeout(30000)
            if not isolated_session:
                session_mgr.restore_browser(ctx, channel)
            try:
                ctx.on("page", _on_new_page)
            except Exception:
                pass
            import web_agent_runner as war
            click_window = war.FinalClickWindow(page, dialog_text)
            _install_dialog_capture(page, dialog_text)
            try:
                watch_submit_responses(ctx, submit_responses, ignore_pages=click_window.other_pages)
            except Exception:
                pass
            page.goto(norm["portal_url"], wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(1500)

            eff_env = env if env is not None else os.environ
            live_agent = war.WebAgentRunner(
                channel=channel, require_receipt=spec.get("petition_receipt_required", False),
                artifact_dir=session_mgr.artifacts_dir, session_mgr=session_mgr,
                challenge_store=challenge_store,
                notify_photo_fn=notify_photo_fn,
                notify_text_fn=notify_text_fn,
                env=eff_env,
            )

            prefill_report = execute_prefill_steps(
                page,
                norm["steps"],
                channel=channel,
                ai_fallback_runner=live_agent if str(eff_env.get("WEB_AGENT_FALLBACK", "on")).strip().lower() not in {"0", "false", "off", "no"} else None,
            )
            prefill_shot = session_mgr.artifact_path(channel, "prefill_ready")
            try:
                prefill_shot.write_bytes(page.screenshot(full_page=True))
            except Exception:
                prefill_shot.write_bytes(page.screenshot(full_page=False))

            captcha_cfg = norm.get("captcha") or {}
            captcha_outcome = auto_solve_page_captcha(
                page,
                channel=channel,
                session_mgr=session_mgr,
                cfg=captcha_cfg,
                challenge_store=challenge_store,
                notify_photo_fn=notify_photo_fn,
                solver_fn=solver_fn,
                env=env,
            )
            prefill_report["captcha"] = {k: v for k, v in captcha_outcome.items() if k != "code"}

            def _remaining_verification(status):
                if status == "unanswered":
                    return dict(ok=False, status="NEEDS_USER_INPUT", note="还没有收到图片验证码。")
                if status == "unresolved":
                    return _handover_live_page(page, prefill_shot, prefill_report, "需要你完成验证。")

            if pending := _remaining_verification(captcha_outcome.get("status")):
                return pending

            def _captcha_after_send() -> dict[str, Any] | None:
                """Re-check the challenge that only appears after clicking "获取验证码"."""
                outcome = auto_solve_page_captcha(
                    page,
                    channel=channel,
                    session_mgr=session_mgr,
                    cfg=captcha_cfg,
                    challenge_store=challenge_store,
                    notify_photo_fn=notify_photo_fn,
                    solver_fn=solver_fn,
                    env=env,
                )
                if outcome.get("status") == "unanswered":
                    return dict(ok=False, status="NEEDS_USER_INPUT", note="还没有收到图片验证码。")
                prefill_report["captcha_after_send"] = {k: v for k, v in outcome.items() if k != "code"}
                if outcome.get("status") == "unresolved":
                    return _handover_live_page(
                        page,
                        prefill_shot,
                        prefill_report,
                        f"点击获取验证码后弹出人机验证（{outcome.get('reason') or '需人工'}）",
                    )
                return None

            def _receipt_result(status_ok: str, unknown_note: str) -> dict[str, Any]:
                # Observe before any modal resolver can click a signature or confirmation.
                # Poll at 500ms intervals so brief 2-3s toast errors are captured & screenshotted immediately.
                matched_kw = ""
                verdict: dict[str, Any] = {}
                flashed_tip = ""
                flashed_is_error = False
                flashed_shot: Path | None = None
                for _ in range(40):
                    page.wait_for_timeout(500)
                    matched_kw = _detect_receipt(page)
                    verdict = _response_verdict()
                    if matched_kw or verdict:
                        break
                    # Capture transient toast tips or JS alert text immediately before they auto-dismiss.
                    live_tip = str(dialog_text.get("message") or "").strip()
                    tip_page = page
                    if not live_tip:
                        for cand_tip in [page, *extra_pages]:
                            t_txt = visible_tip_text(cand_tip)
                            if t_txt and (before_click is None or t_txt not in before_click):
                                live_tip = t_txt
                                tip_page = cand_tip
                                break
                    if live_tip and not flashed_tip and (before_click is None or live_tip not in before_click):
                        flashed_tip = live_tip[:220]
                        try:
                            flashed_shot = session_mgr.artifact_path(channel, "submit_flash")
                            flashed_shot.write_bytes(tip_page.screenshot(full_page=False))
                            os.chmod(flashed_shot, 0o600)
                        except Exception:
                            flashed_shot = None
                        if any(
                            err in flashed_tip and (before_click is None or err not in before_click)
                            for err in war.DEFAULT_ERROR_KEYWORDS
                        ):
                            flashed_is_error = True
                            break
                    for candidate in [page, *extra_pages]:
                        snap = modal_resolver.extract_visible_modal_snapshot(candidate)
                        if snap["has_modal"]:
                            break
                    kind, _ = war._detect_receipt_or_error(snap["text"], (), war.DEFAULT_ERROR_KEYWORDS, before=before_click)
                    intercepted = click_window.observe(
                        candidate, {**snap, "modal_text": snap["text"], "modal_buttons": snap["buttons"]}, kind,
                        baseline_known=before_click is not None and click_window.body(page) is not None
                    )
                    if snap["has_modal"]:
                        if str(eff_env.get("WEB_AGENT_FALLBACK", "on")).strip().lower() in {"0", "false", "off", "no"}:
                            live_agent.planner_fn = lambda **_: None
                        result = live_agent.run(
                            candidate,
                            goal=f"处理 {norm['display_name']} 提交后弹出的窗口并完成最终提交与回执核验",
                            portal_url=norm["portal_url"],
                            allow_final_submit=True,
                            approval_id="verified_prefill_submit",
                            already_clicked_final_submit=not intercepted,
                            click_window=click_window,
                            pre_click_body=before_click,
                            prior_response_offset=response_offset,
                            prior_clicked_at=clicked_at,
                            max_steps=6,
                            ask_user_timeout=min(180.0, float(ttl_seconds)),
                            receipt_keywords=tuple(norm["receipt_keywords"]),
                            submit_responses=submit_responses,
                        )
                        modals = result.get("modals_handled") or []
                        prefill_report["post_submit_modals"] = modals
                        prefill_report["web_agent_handoff"] = {
                            "status": result["status"],
                            "steps": len(result.get("trajectory") or []),
                            "learned_playbook": bool(result.get("learned_playbook")),
                        }
                        if result["status"] == "PRE_SUBMIT_READY":
                            result = {**result, "status": "NEEDS_USER_INPUT"}
                        return {**result, "ok": result["status"] == "SUBMITTED", "channel": channel, "display_name": norm["display_name"],
                                "prefill_screenshot": str(prefill_shot), "prefill_report": prefill_report,
                                "modal_resolutions": modals}

                recent_resps = responses_since(submit_responses, response_offset, clicked_at)
                net_summary = summarize_submit_responses(recent_resps)
                receipt_shot = session_mgr.artifact_path(channel, "submit_receipt")
                receipt_target = receipt_page[0] if receipt_page else page
                if flashed_shot is not None and flashed_shot.is_file() and not matched_kw and verdict.get("status") != "1":
                    receipt_shot = flashed_shot
                else:
                    try:
                        receipt_shot.write_bytes(receipt_target.screenshot(full_page=True))
                    except Exception:
                        receipt_shot.write_bytes(receipt_target.screenshot(full_page=False))
                    try:
                        os.chmod(receipt_shot, 0o600)
                    except OSError:
                        pass
                try:
                    receipt_excerpt = re.sub(r"\s+", " ", (receipt_target.inner_text("body") or "")).strip()[:500]
                except Exception:
                    receipt_excerpt = ""
                if dialog_text.get("message"):
                    receipt_excerpt = f"[弹窗] {dialog_text['message']} | {receipt_excerpt}"[:600]
                tip = flashed_tip or visible_tip_text(receipt_target)
                if tip:
                    receipt_excerpt = f"[提示] {tip} | {receipt_excerpt}"[:700]
                base = {
                    "channel": channel,
                    "display_name": norm["display_name"],
                    "prefill_screenshot": str(prefill_shot),
                    "receipt_screenshot": str(receipt_shot),
                    "receipt_excerpt": receipt_excerpt,
                    "prefill_report": prefill_report,
                    "submit_response": verdict,
                    "submit_network_summary": net_summary,
                    "flashed_tip": flashed_tip,
                }
                if verdict.get("status") == "0":
                    # The portal answered with a validation error: nothing was submitted, so this
                    # is retryable input, not an unknown-and-locked outcome.
                    return {
                        "ok": False,
                        "status": "NEEDS_USER_INPUT",
                        "not_submitted": True,
                        "note": f"网站明确拒绝提交：{verdict['msg'][:160] or '网站未提供原因'}",
                        **base,
                    }
                if matched_kw:
                    return {
                        "ok": True,
                        "status": status_ok,
                        "completed_by": f"receipt_keyword:{matched_kw}",
                        "receipt_no": submission_text_evidence(matched_kw, before_click, norm["receipt_keywords"])[1],
                        **base,
                    }
                if verdict.get("status") == "1":
                    return {
                        "ok": True,
                        "status": status_ok,
                        "completed_by": "portal_json:status=1",
                        "receipt_no": verdict.get("receipt_no", ""),
                        **base,
                    }
                if flashed_is_error and flashed_tip and (click_window.requests or 0) == 0:
                    return {
                        "ok": False,
                        "status": "NEEDS_USER_INPUT",
                        "not_submitted": True,
                        "modal_text": flashed_tip[:200],
                        "note": f"提交后页面闪现明确报错（确认未提交）：{flashed_tip[:160]}",
                        **base,
                    }
                # Final L2 semantic vision verification before locking SUBMISSION_UNKNOWN
                try:
                    import ai_page_helper as aph_ver

                    with tempfile.TemporaryDirectory() as image_dir:
                        ai_ver = aph_ver.verify_submission_outcome_with_ai(
                            receipt_excerpt,
                            channel=channel,
                            action_desc=f"{norm['display_name']} 在线提交",
                            screenshot_path=war._model_screenshot(receipt_target, [], Path(image_dir) / "verify.png"),
                            env=env,
                        )
                    quote = str(ai_ver.get("evidence") or "")
                    evidence, code = verified_receipt(quote, receipt_excerpt, before_click)
                    quoted = bool(quote and quote in receipt_excerpt and before_click is not None and quote not in before_click)
                    if ai_ver.get("verdict") == "confirmed_submitted" and quoted and evidence:
                        return {
                            "ok": True,
                            "status": status_ok,
                            "receipt_no": code,
                            "completed_by": f"ai_vision:{ai_ver.get('evidence') or ai_ver.get('reason') or 'ok'}",
                            **base,
                        }
                    if (ai_ver.get("verdict") == "confirmed_not_submitted" and quoted
                            and any(err in quote and err not in before_click for err in war.DEFAULT_ERROR_KEYWORDS)):
                        return {
                            "ok": False,
                            "status": "NEEDS_USER_INPUT",
                            "not_submitted": True,
                            "modal_text": str(ai_ver.get("evidence") or "")[:200],
                            "note": str(ai_ver.get("reason") or "AI 视觉核验确认尚未提交"),
                            **base,
                        }
                except Exception:
                    pass
                diag_suffix = f"｜后台接口实况：{net_summary}"
                if flashed_tip:
                    diag_suffix += f"｜页面闪现提示：{flashed_tip[:100]}"
                return {
                    "ok": False,
                    "status": "SUBMISSION_UNKNOWN",
                    "note": f"{unknown_note}{diag_suffix}",
                    **base,
                }

            if pre_submit_hook is not None:
                pre_submit_hook(page)

            if not sms_cfg:
                if submit_cfg is None:  # defensive: validation already guarantees one of the two
                    raise ValueError("prefill spec 缺少 submit 配置")
                extend_page_ajax_timeout(page)
                click_window.begin(page)
                _begin_submit(page)
                page.locator(submit_cfg["submit_button_selector"]).first.click(timeout=15000)
                return _receipt_result(
                    "SUBMITTED",
                    "已自动填入验证码并点击提交，但页面暂未识别到明确回执关键词，请核对回执截图",
                )

            has_relay = sr.is_sms_relay_configured(env)
            if not has_relay and override_code_fn is None and challenge_store is None:
                return dict(ok=False, status="NEEDS_USER_INPUT", note="还需要短信验证码，请在聊天里回复。")

            since_ms = int(time.time() * 1000) - 5000
            opener_kw = {"opener": sms_opener} if sms_opener is not None else {}
            challenge_id = ""
            if challenge_store is not None:
                chl = challenge_store.create_challenge(
                    channel=channel,
                    kind="sms",
                    ttl_seconds=max(120, min(300, int(ttl_seconds))),
                    initial_status="POLLING_SMS" if has_relay else "WAITING_USER_CODE",
                )
                challenge_id = str(chl.get("challenge_id") or "")

            def _combined_override() -> str | None:
                if override_code_fn is not None:
                    v = override_code_fn()
                    if v:
                        return v
                if challenge_store is not None and challenge_id:
                    return challenge_store.try_consume_code(challenge_id)
                return None

            otp, lease_info = None, None
            try:
                with contextlib.ExitStack() as stack:
                    if has_relay:
                        try:
                            lease_info = stack.enter_context(sr.silent_sms_lease(channel, preset=sms_cfg["sms_preset"], env=env, keywords=tuple(sms_cfg["sms_keywords"]), **opener_kw))
                        except Exception as exc:
                            # Degrade to a Telegram reply when the relay rejects the preset or is unreachable.
                            has_relay = False
                            prefill_report["sms_relay_error"] = str(exc)[:120]
                    since_ms = int(time.time() * 1000) - 2000
                    page.locator(sms_cfg["send_button_selector"]).first.click(timeout=15000)
                    page.wait_for_timeout(1500)
                    early = _captcha_after_send()
                    if early is not None:
                        return early
                    if has_relay:
                        otp = sr.poll_sms_otp(
                            channel,
                            since_ms=since_ms,
                            keywords=tuple(sms_cfg["sms_keywords"]),
                            timeout_seconds=float(sms_cfg["sms_timeout_seconds"]),
                            env=env,
                            override_code_fn=_combined_override,
                            **opener_kw,
                        )
                        sr.mark_lease_code_read(lease_info, otp)
                    else:
                        otp = _combined_override()

                if not otp and challenge_store is not None and challenge_id:
                    challenge_store.promote_to_waiting_user(challenge_id)
                    if notify_text_fn is not None:
                        notify_text_fn("请把刚收到的短信验证码回给我。")
                    try:
                        otp = challenge_store.wait_for_code(
                            challenge_id,
                            timeout_seconds=float(max(60, min(240, int(ttl_seconds)))),
                        )
                    except Exception:
                        otp = None
            finally:
                if challenge_store is not None and challenge_id:
                    try:
                        challenge_store.clear()
                    except Exception:
                        pass

            if not otp:
                # Never force a live-takeover link for an SMS timeout: the form stays filled, no
                # submit happened, and the owner can simply reply with the code in Telegram.
                timeout_shot = session_mgr.artifact_path(channel, "sms_timeout")
                try:
                    timeout_shot.write_bytes(page.screenshot(full_page=True))
                except Exception:
                    try:
                        timeout_shot.write_bytes(page.screenshot(full_page=False))
                    except Exception:
                        pass
                return {
                    "ok": False,
                    "status": "NEEDS_USER_INPUT",
                    "channel": channel,
                    "display_name": norm["display_name"],
                    "prefill_screenshot": str(prefill_shot),
                    "receipt_screenshot": str(timeout_shot),
                    "prefill_report": prefill_report,
                    "note": "短信验证码未到达或超时，表单已填好但未提交；直接回复收到的短信码即可继续，无需打开任何链接",
                }

            page.locator(sms_cfg["code_input_selector"]).first.fill(otp, timeout=10000)
            extend_page_ajax_timeout(page)
            click_window.begin(page)
            _begin_submit(page)
            page.locator(sms_cfg["submit_button_selector"]).first.click(timeout=15000)
            return _receipt_result(
                "SUBMITTED_VIA_SMS",
                "已自动填入短信码并点击提交，但页面暂未识别到明确回执关键词，请核对回执截图",
            )

        finally:
            ctx.close()


def run_prefill_sms_submit(**kwargs: Any) -> dict[str, Any]:
    """Backward-compatible alias: SMS-only specs and captcha-only specs share one path."""
    return run_prefill_auto_submit(**kwargs)
