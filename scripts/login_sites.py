"""Bind adaptive login profiles and credential variables to trusted HTTPS origins."""
import hashlib
import json
import re
import secrets
import private_trace
import channel_login
from functools import lru_cache
from pathlib import Path

from auth_challenge import AuthChallengeError
import login_permissions as permissions
from login_permissions import origin, official

CONFIG = Path(__file__).resolve().parent.parent / "config" / "portal_logins.json"
REFUSAL = "请核对登录页面。"


def site_name(url, title=""):
    host = origin(url)[8:]
    known = _config()["known_hosts"].get(host, {}).get("name")
    title = re.sub(r"^(?:用户)?登录[ |_-]*|[ |_-]*(?:用户)?登录$", "", str(title)).strip()
    return known or (title if re.fullmatch(r"[一-龥A-Za-z0-9 ·（）()_-]{3,45}", title) else host)


def profile(url, name=""):
    """Reuse the session of a built-in channel on its own site. Every other site gets one of its own."""
    value = origin(url)
    sites = _config()["credential_sites"]
    builtin = [key for key, rule in sites.items() if rule["origins"][0] == value]
    if builtin:
        return max(builtin, key=len)
    if value in _regional_profiles():
        return _regional_profiles()[value]
    if name in sites and supports_builtin(name, url):
        return name
    if value and permissions.permitted(value):
        return "site_" + hashlib.sha256(value.encode()).hexdigest()[:40]
    return manual_profile()


@lru_cache(maxsize=1)
def _regional_profiles():
    try:
        import personal_profile  # noqa: PLC0415

        cfg = personal_profile.load_merged_config("channels", CONFIG.with_name("channels.json"))
    except Exception:
        cfg = json.loads(CONFIG.with_name("channels.json").read_text(encoding="utf-8"))
    portals = cfg.get("petition_portals") or {}
    return {origin(rule["portal_url"]): rule["session_group"] for rule in portals.values() if origin(rule["portal_url"])}


def configured(value):
    return next((k for k, rule in _config()["credential_sites"].items() if value in rule["origins"]), "")


def allowed(value, entries):
    """Match an exact origin, or a subdomain of an official parent written as https://*.example."""
    return bool(value) and any(
        value == entry or (entry.startswith("https://*.") and value.endswith(entry[9:]))
        for entry in entries
    )


def manual_profile():
    return "manual_" + secrets.token_hex(16)


@lru_cache(maxsize=1)
def _config():
    try:
        import personal_profile  # noqa: PLC0415

        return personal_profile.load_merged_config("portal_logins", CONFIG)
    except Exception:
        return json.loads(CONFIG.read_text(encoding="utf-8"))


def clear_cache():
    _config.cache_clear()
    _regional_profiles.cache_clear()


def _rules(channel, url=""):
    config = _config()
    sites = config["credential_sites"]
    if channel == "petition":
        for regional in ("petition_national", "petition_chengdu", "petition_shenzhen"):
            if origin(url) == sites[regional]["origins"][0]:
                channel = regional
                break
    site = sites.get(channel, {})
    defaults = config["sites"].get(channel, {})
    group = config.get("credential_sets", {}).get(site.get("credentials"), {})
    return defaults | group | site


def supports_builtin(channel, url):
    return allowed(origin(url), _rules(channel).get("origins", ()))


def fill_builtin(channel, page, locator, value, kind="user", *, typing_delay=None, click_wait=0, timeout=None):
    rules = _rules(channel)
    entries = rules.get("origins", ())
    if kind == "account_or_phone":
        kind = "user" if rules.get("user_env") else "phone"
    if not rules.get(kind + "_env") or not allowed(origin(page.url), entries):
        raise ValueError(REFUSAL)
    _fill(page, locator, value, rules.get("fill_origins", entries), typing_delay, click_wait, timeout)


def _check_element(page, element, origins):
    frame = element.owner_frame() if element is not None else None
    if not (frame and allowed(origin(page.url), origins) and allowed(origin(frame.url), origins)):
        raise ValueError(REFUSAL)


def _fill(page, locator, value, origins, typing_delay=None, click_wait=0, timeout=None):
    # Pin the located element to the document whose origin we checked.
    fill_options = {} if timeout is None else {"timeout": timeout}
    element = locator.element_handle(**fill_options)
    _check_element(page, element, origins)
    if typing_delay is None:
        element.fill(value, **fill_options)
        return
    element.click()
    if click_wait:
        page.wait_for_timeout(click_wait)
    # A placeholder may reveal and focus a different input in the same document.
    active = element.evaluate_handle("el => el.ownerDocument.activeElement").as_element()
    _check_active_input(page, active, origins)
    page.keyboard.press("Control+A")
    page.keyboard.press("Backspace")
    _check_active_input(page, active, origins)
    page.keyboard.type(value, delay=typing_delay)


def _check_active_input(page, active, origins):
    _check_element(page, active, origins)
    if not active.evaluate("el => el instanceof HTMLInputElement && el.ownerDocument.hasFocus() && el.matches(':focus')"):
        raise ValueError(REFUSAL)


def _site_aliases(channel, kind, rules):
    prefix = channel.upper().replace("-", "_").replace(".", "_")
    suffixes = {"user_env": ("USER",), "pwd_env": ("PWD", "PASSWORD"), "phone_env": ("PHONE",)}
    return [*(f"{prefix}_{suffix}" for suffix in suffixes[kind]), *rules.get(kind, ())]


def owner_phone(env):
    numbers = (env.get(name, "").strip() for name in _config()["owner_phone_env"])
    return next((n for n in numbers if re.fullmatch(r"1[3-9][0-9]{9}", n)), "")


class LoginSite:
    def __init__(self, channel, url, requested, env, notify, *, interactive=False, timeout=240):
        value = origin(url)
        self.requested_url = url
        self.registration_choices = {}
        self.login_spec = f"web:{channel}|{url}"
        if channel not in _config()["credential_sites"]:
            channel = configured(value)
        if channel == "petition" and configured(value).startswith("petition_"):
            channel = configured(value)
        self.rules = _rules(channel, url)
        self.entries = self.rules.get("origins", ())
        self.fills = self.rules.get("fill_origins", self.entries)
        self.interactive = interactive
        self.timeout = timeout
        self.mode = "auto"
        self.account = channel
        self.env = env
        self.notify = notify
        self.phone = owner_phone(env)
        self.need_picture = False
        self.last_page = self.ended = ""
        self.navigation_retry = False
        self.loop_steps = 0
        self.loop_rejected = 0
        self.loop_seconds = 180.0
        self.saved = tuple(self._value(key, names, env) for key, names in
                           zip(("user_env", "pwd_env", "phone_env"), requested))
        self.trusted = self.authorize(value)
        self.channel = profile(url, channel)
        self.budget = channel_login.attempts(self.channel, interactive)
        self.values = self.credentials(value) if self.trusted else ("", "", "")

    def _value(self, key, names, env):
        if not self.account:
            return ""
        aliases = _site_aliases(self.account, key, self.rules)
        if any(n not in aliases for n in names):
            return ""
        for name in names or aliases:
            if value := env.get(name, ""):
                return value if key == "pwd_env" else value.strip()
        return ""

    def bound(self, value):
        return (allowed(value, self.entries) and allowed(value, self.fills)) or permissions.granted(value, self.account)

    def vault_bound(self, value):
        if not official(value):
            return False
        import site_credentials
        return site_credentials.has_saved_credentials(value)

    def authorize(self, value):
        if not value:
            return False
        name = self.rules.get("display_name") or _config()["account_names"].get(self.account)
        account = self.account if all(self.saved[:2]) else ""
        if permissions.permitted(value, account, bound=bool(account and self.bound(value))):
            return True
        return self.interactive and permissions.request(value, account, name, self.timeout, self.login_spec)

    def adopt(self, value):
        """A portal may hand over to a sign-in host whose account is saved under another entry."""
        owner = configured(value)
        if not owner or (self.account and self.bound(value)):
            return
        self.account, self.rules = owner, _rules(owner)
        self.entries = self.rules.get("origins", ())
        self.fills = self.rules.get("fill_origins", self.entries)
        self.saved = tuple(self._value(key, (), self.env) for key in ("user_env", "pwd_env", "phone_env"))

    def credentials(self, value):
        self.adopt(value)
        if self.account and self.bound(value):
            user, pwd, phone = self.saved
            if user and pwd:
                return user, pwd, phone or self.phone
        if official(value):
            import site_credentials
            v_user, v_pwd, v_phone = site_credentials.get_active_credentials(value)
            if v_user and v_pwd:
                return v_user, v_pwd, v_phone or self.phone
        if self.account and self.bound(value):
            user, pwd, phone = self.saved
            return user, pwd, phone or self.phone
        return "", "", self.phone

    @property
    def remaining_sms(self):
        return self.budget.sms

    @remaining_sms.setter
    def remaining_sms(self, value):
        self.budget.sms = value

    @property
    def password_attempted(self):
        return self.budget.stopped or self.budget.passwords >= self.budget.limit

    @password_attempted.setter
    def password_attempted(self, value):
        self.budget.stopped = value

    @property
    def ambiguous_retry(self):
        return self.budget.ambiguous

    @property
    def password_sms(self):
        return self.channel == "womail" or self.rules.get("credentials") == "gd_sso"

    def submitted_password(self, *, quick=False):
        if self.password_attempted or (self.password_sms and not self.remaining_sms):
            self.ended = "password_limit"
            raise AuthChallengeError("这次先不再尝试密码了。")
        # Both can dispatch a second factor on password submission, before a prompt appears.
        if self.password_sms:
            self.request_sms()
        # General login owns the remaining retries and its own feedback latch.
        self.password_attempted = not quick
        self.need_picture = False
        self.budget.passwords += 1

    def request_sms(self):
        if self.remaining_sms <= 0 or self.budget.account_error:
            raise AuthChallengeError("本次登录已结束。")
        self.remaining_sms -= 1

    def stop_password(self):
        self.budget.account_error = self.budget.stopped = True

    def retry_password(self, issue):
        if issue == "account":
            self.stop_password()
        if self.budget.account_error or self.budget.passwords >= self.budget.limit or self.ambiguous_retry or issue not in ("wrong", "ambiguous", "silent"):
            private_trace.login("click", "password", refused="attempt_limit")
            return False
        self.budget.ambiguous = issue in ("ambiguous", "silent")
        self.need_picture = issue in ("wrong", "silent")
        self.password_attempted = False
        return True

    def recover(self, page):
        if self.navigation_retry or not hasattr(page, "goto"):
            return
        self.navigation_retry = True
        private_trace.login("reload", issue="navigation")
        try:
            page.goto(self.requested_url, wait_until="domcontentloaded", timeout=15000)
            page.wait_for_timeout(750)
        except Exception:
            private_trace.login("reload", refused="navigation")

    def return_to_form(self, page):
        # A broken redirect may have left a usable login form in the browser history.
        if getattr(self, "went_back", False) or not hasattr(page, "go_back"):
            raise NavigationFailure()
        self.went_back = True
        private_trace.login("back", issue="navigation")
        try:
            page.go_back(wait_until="domcontentloaded", timeout=8000)
        except Exception:
            raise NavigationFailure() from None
        if not origin(page.url):
            raise NavigationFailure()
        self.password_attempted = True

    def check_page(self, page):
        if str(page.url).startswith(("chrome-error://", "about:blank")):
            self.recover(page)
            if str(page.url).startswith(("chrome-error://", "about:blank")):
                self.return_to_form(page)
        value = origin(page.url)
        if not self.authorize(value):
            self.ended = "origin"
            private_trace.login("click", refused="origin")
            raise AuthChallengeError("这次先不登录。")
        return value

    def fill(self, page, locator, value, *, password=False, expected=""):
        checked = self.check_page(page)
        element = locator.element_handle(timeout=3000)
        self.fill_element(page, element, value, checked=checked, password=password, expected=expected)

    def fill_element(self, page, element, value, *, checked, password, expected):
        frame = element.owner_frame()
        target = self.check_page(frame)
        if expected and expected != target:
            raise UntrustedRedirect(frame.url)
        if password and not (
            (self.bound(checked) and self.bound(target))
            or (checked == target and self.vault_bound(target))
        ):
            raise UntrustedRedirect(frame.url)
        if origin(page.url) != checked or origin(frame.url) != target:
            raise UntrustedRedirect(page.url)
        element.fill(value, timeout=3000)


class NavigationFailure(RuntimeError):
    """No document on which to try an alternate form."""


class UntrustedRedirect(ValueError):
    """The inspected document changed during authentication."""


def poll_login(check, page):
    try:
        return bool(check(page))
    except (UntrustedRedirect, AuthChallengeError):
        raise
    except Exception:
        return False
