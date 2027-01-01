"""Working directory, public URL guards, and arguments for trusted command-line tools."""
import ipaddress
import os
from pathlib import Path
import socket
from urllib.parse import urlsplit

# RFC 6598 Shared Address Space (100.64/10, used by CGNAT/Tailscale/cloud metadata)
_CGNAT_NET = ipaddress.IPv4Network((int.from_bytes(bytes((100, 64, 0, 0)), "big"), 10))
_TAILSCALE_V6_NET = ipaddress.ip_network("fd7a:115c:a1e0::/48")
_FORBIDDEN_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".ts.net", ".home.arpa")
_FORBIDDEN_HOSTS = {"localhost", "metadata", "metadata.google.internal", "instance-data"}


def _is_forbidden_ip(ip_obj) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    if (
        ip_obj.is_loopback
        or ip_obj.is_private
        or ip_obj.is_link_local
        or ip_obj.is_unspecified
        or ip_obj.is_multicast
        or ip_obj.is_reserved
    ):
        return True
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NET:
        return True
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj in _TAILSCALE_V6_NET:
        return True
    return False


def validate_public_portal_url(url: str) -> str:
    """Enforce http/https public portal targets, rejecting file://, loopback, RFC1918, CGNAT/Tailscale, and metadata IPs."""
    raw = str(url or "").strip()
    parsed = urlsplit(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("仅允许打开公网 http/https 网页地址。")
    if parsed.username or parsed.password:
        raise ValueError("网页地址不得内嵌账号或密码。")
    host = parsed.hostname.strip().lower().rstrip(".")
    if not host or host in _FORBIDDEN_HOSTS or any(host.endswith(suf) for suf in _FORBIDDEN_HOST_SUFFIXES):
        raise ValueError("安全红线：禁止访问本机环回或内网保留主机地址。")
    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None
    if literal_ip is not None:
        if _is_forbidden_ip(literal_ip):
            raise ValueError("安全红线：禁止访问本机环回、内网或云元数据 IP 地址。")
        return raw
    if "." not in host:
        raise ValueError("安全红线：禁止访问无公网域名的内网主机名。")
    if host.endswith((".invalid", ".test", ".example")):
        return raw
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        return raw
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        try:
            resolved_ip = ipaddress.ip_address(sockaddr[0].split("%", 1)[0])
        except ValueError:
            continue
        if _is_forbidden_ip(resolved_ip):
            raise ValueError("安全红线：目标域名解析指向本机或内网私有地址，已拦截访问。")
    return raw


def install_public_url_guard(ctx) -> None:
    """Attach a Playwright context route guard blocking runtime redirects/subrequests to loopback, private, or file:// URLs."""
    def _guard_route(route):
        req_url = str(route.request.url or "")
        if req_url.startswith(("data:", "blob:", "about:blank")):
            if route.request.is_navigation_request() and not req_url.startswith("about:blank"):
                route.abort("accessdenied")
                return
            route.fallback()
            return
        try:
            validate_public_portal_url(req_url)
        except ValueError:
            route.abort("accessdenied")
            return
        route.fallback()

    try:
        ctx.route("**/*", _guard_route)
    except Exception:
        pass


def private_dir():
    raw = str(os.environ.get("ADVISOR_CONFIG_DIR") or os.environ.get("LEGAL_ADVISOR_CONFIG_DIR") or "").strip()
    return Path(raw).expanduser() if raw else (Path.home() / ".config/legal-advisor")


def private_cwd():
    path = private_dir() / "ops"
    path.mkdir(mode=0o700, exist_ok=True, parents=True)
    path.chmod(0o700)
    return str(path)


def child_env(**paths):
    env = dict(os.environ, **paths)
    path_vars = ("ADVISOR_WORKSPACE", "ADVISOR_SESSION_DIR", "ADVISOR_CONFIG_DIR", "ADVISOR_OUTBOUND_DIR",
                 "APPROVAL_STORE_DIR", "AUTH_CHALLENGE_DIR", "AUTH_CHALLENGE_FILE", "LEGAL_CASES_DIR",
                 "COURT_WATCH_CURSOR_FILE", "LEGAL_LEDGER_PATH", "LEGAL_CASE_STATE_DIR", "AUTONOMY_POLICY_FILE", "RECORDING_ARCHIVE_DIR",
                 "POST_LOGIN_RESUME_FILE", "PORTAL_PLAYBOOK_FILE", "PORTAL_PREFERENCES_FILE")
    for key in path_vars:
        if env.get(key):
            env[key] = str(Path(env[key]).expanduser().absolute())
    return env


def recording_command(uv, project, query, limit):
    cli = ["recording-archive", "search", query, "--limit", str(limit)]
    if uv.is_file() and (project / "pyproject.toml").is_file():
        return [str(uv), "run", "--no-config", "--project", str(project.absolute()), *cli]
    return cli
