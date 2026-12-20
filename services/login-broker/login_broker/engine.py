"""Universal login engine.

One code path for every target. The engine decides for itself which of the
three login shapes it is looking at:

* an HTML form with a password field (router, TV, arbitrary site),
* an HTTP auth challenge (Basic / Bearer / token header),
* an already authorised page (nothing to do).

Credentials come from Windows Credential Manager through ``credentials``.
The plaintext is typed into the page or into a header and is never returned,
logged, or put on a command line.
"""

from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import requests
import urllib3

from . import credentials, hints
from .redact import Redactor, clean_error

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

DEFAULT_TIMEOUT_MS = 20000
DEFAULT_MAX_CHARS = 6000
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_PASSWORD_FIELD = re.compile(r"""type\s*=\s*["']?password""", re.I)
_ERROR_TEXT = re.compile(
    r"(invalid|incorrect|wrong|failed|denied|rejected|неверн|ошибк|не удалось|отказано)", re.I
)
_INPUT_TAG = re.compile(r"<input\b[^>]*>", re.I)
_ATTR = re.compile(r"""([\w:-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+))""")


def _tag_attrs(tag: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for match in _ATTR.finditer(tag):
        attrs[match.group(1).lower()] = match.group(2) or match.group(3) or match.group(4) or ""
    return attrs


def _prefilled_username(html: str) -> str | None:
    """Account the page itself shows in the field before the password input."""
    tags = [match.group(0) for match in _INPUT_TAG.finditer(html or "")]
    password_at = None
    for index, tag in enumerate(tags):
        if (_tag_attrs(tag).get("type") or "").lower() == "password":
            password_at = index
            break
    if password_at is None:
        return None
    for tag in reversed(tags[:password_at]):
        attrs = _tag_attrs(tag)
        kind = (attrs.get("type") or "text").lower()
        value = (attrs.get("value") or "").strip()
        if kind in ("text", "email", "tel", "number", "search") and 0 < len(value) <= 64:
            return value
    return None


# --------------------------------------------------------------------------- #
# in-page detection
# --------------------------------------------------------------------------- #

_DETECT_JS = r"""
(tag) => {
  const visible = (el) => {
    if (!el || el.disabled) return false;
    const rect = el.getBoundingClientRect();
    if (rect.width < 4 || rect.height < 4) return false;
    const st = el.ownerDocument.defaultView.getComputedStyle(el);
    return st.display !== 'none' && st.visibility !== 'hidden' && Number(st.opacity || '1') > 0.05;
  };
  const controls = [];
  const walk = (root) => {
    root.querySelectorAll('input,button,textarea,select').forEach(el => controls.push(el));
    root.querySelectorAll('*').forEach(el => { if (el.shadowRoot) walk(el.shadowRoot); });
  };
  walk(document);
  const shown = controls.filter(visible);
  const passwords = shown.filter(el => el.tagName === 'INPUT' && (el.getAttribute('type') || '').toLowerCase() === 'password');
  const pass = passwords[0] || null;
  const form = pass ? pass.closest('form') : null;
  const scope = (form ? Array.from(form.querySelectorAll('input')).filter(visible) : shown.filter(el => el.tagName === 'INPUT'));
  const userish = scope.filter(el => {
    const t = (el.getAttribute('type') || 'text').toLowerCase();
    return ['text', 'email', 'tel', 'number', 'search'].includes(t) && el !== pass;
  });
  const nameHint = /user|login|email|account|name|usr|логин|почта/i;
  let user = null;
  if (userish.length) {
    const before = pass ? userish.filter(el => el.compareDocumentPosition(pass) & Node.DOCUMENT_POSITION_FOLLOWING) : [];
    const pool = before.length ? before : userish;
    user = pool.find(el => nameHint.test((el.name || '') + (el.id || '') + (el.getAttribute('placeholder') || '') + (el.getAttribute('autocomplete') || ''))) || pool[pool.length - 1] || null;
  }
  const submits = shown.filter(el => {
    const t = (el.getAttribute('type') || '').toLowerCase();
    if (el.tagName === 'BUTTON') return t === 'submit' || t === '' ;
    if (el.tagName === 'INPUT') return t === 'submit';
    return false;
  });
  const submit = submits[0] || null;
  // Script-driven pages (Google, Microsoft, SSO) use <button type="button">Next</button>:
  // not a submit button, but it is what a person clicks.
  const nextWord = /next|continue|sign.?in|log.?in|submit|далее|продолжить|войти|вход|дальше/i;
  const nextBtn = shown.find(el => (el.tagName === 'BUTTON'
        || (el.tagName === 'INPUT' && ['button', 'submit'].includes((el.getAttribute('type') || '').toLowerCase())))
      && nextWord.test(((el.innerText || el.value || el.getAttribute('aria-label') || '') + '').slice(0, 40))) || null;
  // First step of a username-first login (Google, Microsoft, many SSO pages):
  // an account field that is clearly an account field, and no password yet.
  const strictUser = !!user && !pass && (
      (user.getAttribute('type') || '').toLowerCase() === 'email'
      || /^(username|email|tel)/i.test(user.getAttribute('autocomplete') || '')
      || /^(identifier|email|login|username|user|phone)/i.test(user.name || '')
      || /^(identifier|email|login|username|user)/i.test(user.id || ''));
  const otpish = shown.filter(el => el.tagName === 'INPUT'
      && (el.getAttribute('type') || 'text').toLowerCase() !== 'password'
      && ((el.getAttribute('autocomplete') || '').toLowerCase() === 'one-time-code'
          || /otp|2fa|mfa|totp|verif|one-?time/i.test((el.name || '') + (el.id || '') + (el.getAttribute('placeholder') || ''))));
  const frames = Array.from(document.querySelectorAll('iframe')).map(f => f.getAttribute('src') || '');
  const captchaFrame = frames.find(src => /recaptcha|hcaptcha|turnstile|geetest|captcha/i.test(src)) || null;
  const captchaNode = Array.from(document.querySelectorAll('[class*=captcha],[id*=captcha],img[src*=captcha]')).length > 0;
  const textInputs = shown.filter(el => el.tagName === 'INPUT' && ['text', 'tel', 'number', 'email'].includes((el.getAttribute('type') || 'text').toLowerCase()));

  if (tag) {
    document.querySelectorAll('[data-lb]').forEach(el => el.removeAttribute('data-lb'));
    if (pass) pass.setAttribute('data-lb', 'pass');
    if (user) user.setAttribute('data-lb', 'user');
    if (submit) submit.setAttribute('data-lb', 'submit');
    else if (nextBtn) nextBtn.setAttribute('data-lb', 'next');
  }
  const body = (document.body ? document.body.innerText : '') || '';
  return {
    url: location.href,
    title: document.title || '',
    password: !!pass,
    login_step: strictUser,
    password_name: pass ? (pass.name || pass.id || '') : '',
    username: user ? { name: (user.name || user.id || ''), prefilled: !!user.value } : null,
    submit: submit ? ((submit.value || submit.innerText || '').trim().slice(0, 40)) : null,
    otp: otpish.length ? { name: (otpish[0].name || otpish[0].id || ''), count: otpish.length } : null,
    captcha: captchaFrame ? 'iframe' : (captchaNode ? 'node' : null),
    text_inputs: textInputs.length,
    body_head: body.slice(0, 400),
  };
}
"""


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

def _now_ms() -> int:
    return int(time.time() * 1000)


def _data_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.environ.get("XDG_STATE_HOME") or str(Path.home())
    path = Path(base) / "login-broker"
    path.mkdir(parents=True, exist_ok=True)
    return path


_MAX_LOGIN_STEPS = 4
_PROFILE_NAME = re.compile(r"[^A-Za-z0-9._-]+")


def _profile_dir(name: str) -> Path:
    """Browser profile directory for a named profile. The name is reduced to a
    safe file name, so it can never point outside the profiles folder."""
    safe = _PROFILE_NAME.sub("_", name.strip()).strip("._")[:64]
    if not safe:
        raise ValueError("empty profile name")
    path = _data_dir() / "profiles" / safe
    path.mkdir(parents=True, exist_ok=True)
    return path


def _strip_markup(html: str, limit: int) -> str:
    text = re.sub(r"(?is)<(script|style|noscript)[^>]*>.*?</\1>", " ", html)
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


@dataclass
class Probe:
    status: int
    final_url: str
    body: str
    headers: dict[str, str]
    error: str | None = None

    @property
    def has_password_field(self) -> bool:
        return bool(_PASSWORD_FIELD.search(self.body or ""))

    @property
    def challenge(self) -> str | None:
        value = (self.headers.get("www-authenticate") or "").lower()
        for scheme in ("basic", "bearer", "digest", "negotiate", "ntlm"):
            if scheme in value:
                return scheme
        return None


# --------------------------------------------------------------------------- #
# broker
# --------------------------------------------------------------------------- #

class LoginBroker:
    def __init__(self, *, headless: bool = True, timeout_ms: int = DEFAULT_TIMEOUT_MS, log: bool = True) -> None:
        self.headless = headless
        self.timeout_ms = timeout_ms
        self.log_enabled = log
        self.started = _now_ms()
        self.redactor = Redactor()

    # -- public -------------------------------------------------------------

    def open_authenticated(
        self,
        url: str,
        *,
        action: str = "read",
        action_url: str | None = None,
        username: str | None = None,
        credential: str | None = None,
        max_chars: int = DEFAULT_MAX_CHARS,
        session_out: str | None = None,
        use_hints: bool = True,
        profile: str | None = None,
    ) -> dict:
        target = _normalise_url(url)
        hint = hints.for_url(target) if use_hints else {}
        if hint.get("login_url"):
            target = _normalise_url(hint["login_url"]) if "://" in hint["login_url"] else _join(target, hint["login_url"])
        user = username or hint.get("username")
        profile = (profile or hint.get("profile") or "").strip() or None
        report: dict[str, Any] = {
            "target": target,
            "host": credentials.host_of(target),
            "log": [],
        }
        try:
            if profile or hint.get("browser"):
                # The page decides in a real browser: the plain HTTP probe cannot tell a
                # logged-in profile, a script-built form or a username-first login apart.
                form_report = self._form_login(
                    target, None, user, credential, hint, action, action_url, max_chars, session_out, profile
                )
                form_report.update(
                    target=target,
                    host=credentials.host_of(target),
                    login_required=form_report.get("method") not in ("none", "session"),
                )
                if profile:
                    form_report["profile"] = profile
                return self._finish(form_report)

            probe = self._probe(target)
            report["page_status"] = probe.status
            has_form = probe.has_password_field
            challenged = probe.challenge is not None or probe.status in (401, 403)
            report["login_required"] = has_form or challenged

            if probe.error and probe.status == 0:
                return self._finish({
                    **report,
                    "status": "error",
                    "verified": False,
                    "error": {"type": probe.error},
                    "message": f"Страница {target} недоступна с этой машины.",
                })

            if not report["login_required"]:
                report.update(status="ok", method="none", verified=True,
                              message="Авторизация не требуется: страница открывается без входа.")
                report["result"] = self._read_plain(target, action, action_url, max_chars)
                return self._finish(report)

            # A page with a password field is a form target even when it answers 401/403.
            if not has_form:
                http_report = self._http_auth(target, probe, user, credential, hint) or {}
                http_report.update(target=target, host=credentials.host_of(target), login_required=True)
                if http_report.get("status") == "ok":
                    http_report["result"] = self._action_http(
                        target, action, action_url, max_chars, http_report.pop("_session"), login_url=target
                    )
                return self._finish(http_report)

            form_report = self._form_login(target, probe, user, credential, hint, action, action_url, max_chars, session_out)
            form_report.update(target=target, host=credentials.host_of(target), login_required=True)
            return self._finish(form_report)
        except Exception as exc:  # noqa: BLE001 - everything is reported, nothing is raised
            return self._finish({
                **report,
                "status": "error",
                "verified": False,
                "error": clean_error(exc, self.redactor),
                "message": "Вход не выполнен: ошибка брокера.",
            })

    # -- http ---------------------------------------------------------------

    def explain_target(self, url: str, username: str | None = None) -> dict:
        """Which entry login_open would use, resolved the same way, without logging in."""
        target = _normalise_url(url)
        hint = hints.for_url(target)
        probe = self._probe(target)
        page_user = _prefilled_username(probe.body)
        user = username or hint.get("username") or page_user
        plan = credentials.explain(
            target,
            user,
            hint_credential=hint.get("credential"),
        )
        plan.update({
            "page_status": probe.status,
            "login_form": probe.has_password_field,
            "challenge": probe.challenge,
            "page_username": page_user,
            "username_source": (
                "argument" if username else "hint" if hint.get("username") else "page" if page_user else None
            ),
        })
        if not plan["available"]:
            host = credentials.host_of(target)
            plan["message"] = (
                f"Записи под {host} нет. Заведите: Proteus/secret/web/{host}.<пользователь> "
                f"(пользователь proteus)."
            )
            if not user:
                plan["note"] = (
                    "Пользователь неизвестен: при входе брокер дополнительно пробует записи, "
                    "оканчивающиеся на имя пользователя со страницы."
                )
        return plan

    def _probe(self, url: str) -> Probe:
        try:
            response = requests.get(
                url,
                timeout=12,
                allow_redirects=True,
                verify=False,
                headers={"User-Agent": _USER_AGENT},
            )
            return Probe(
                status=response.status_code,
                final_url=response.url,
                body=response.text[:400_000],
                headers={key.lower(): value for key, value in response.headers.items()},
            )
        except requests.RequestException as exc:
            return Probe(status=0, final_url=url, body="", headers={}, error=type(exc).__name__)

    def _http_auth(self, url: str, probe: Probe, username, credential, hint) -> dict | None:
        stored_list = credentials.resolve_all(
            url,
            username,
            credential=credential,
            hint_credential=hint.get("credential"),
            hint_username=hint.get("username"),
            limit=3,
        )
        if not stored_list:
            return {
                "status": "no_credentials",
                "verified": False,
                "method": "unknown",
                "credential": None,
                "message": (
                    f"Сайт требует авторизацию ({probe.status}), но подходящей записи в хранилище нет. "
                    f"Заведите её так: cmdkey /generic:\"Proteus/secret/web/{credentials.host_of(url)}."
                    f"<пользователь>\" /user:proteus /pass:<пароль от {credentials.host_of(url)}>"
                ),
            }
        self.redactor = Redactor([s.password for s in stored_list])

        scheme_order = [hint["auth"]] if hint.get("auth") else ["basic", "bearer", "token"]
        attempts: list[dict] = []
        session = requests.Session()
        for stored in stored_list:
            user = stored.username or username or ""
            for scheme in scheme_order:
                headers = {"User-Agent": _USER_AGENT}
                if scheme == "basic":
                    response = session.get(url, auth=(user, stored.password), timeout=12, verify=False, headers=headers)
                elif scheme == "bearer":
                    headers["Authorization"] = f"Bearer {stored.password}"
                    response = session.get(url, headers=headers, timeout=12, verify=False)
                elif scheme == "token":
                    headers["Authorization"] = f"token {stored.password}"
                    response = session.get(url, headers=headers, timeout=12, verify=False)
                elif str(scheme).startswith("header"):
                    name = str(scheme).partition(":")[2] or "Authorization"
                    headers[name] = stored.password
                    response = session.get(url, headers=headers, timeout=12, verify=False)
                else:
                    continue
                ok = response.status_code < 400 and not _PASSWORD_FIELD.search(response.text or "")
                attempts.append({"scheme": scheme, "entry": stored.target, "status": response.status_code, "accepted": ok})
                if not ok:
                    continue
                # Keep the accepted proof on the session so post-login reads stay authorised.
                if scheme == "basic":
                    session.auth = (user, stored.password)
                elif scheme == "bearer":
                    session.headers["Authorization"] = f"Bearer {stored.password}"
                elif scheme == "token":
                    session.headers["Authorization"] = f"token {stored.password}"
                else:
                    session.headers[str(scheme).partition(":")[2] or "Authorization"] = stored.password
                return {
                    "status": "ok",
                    "method": scheme,
                    "verified": True,
                    "credential": stored.public(),
                    "http_status": response.status_code,
                    "login_attempts": attempts,
                    "_session": session,
                }
        return {
            "status": "login_rejected",
            "verified": False,
            "method": "http",
            "credential": stored_list[0].public(),
            "login_attempts": attempts,
            "message": "Хранилище отдало реквизиты, но сервер их не принял. Проверьте запись в Credential Manager.",
        }

    # -- form ---------------------------------------------------------------

    def _form_login(self, url, probe, user, credential, hint, action, action_url, max_chars, session_out, profile=None) -> dict:
        from playwright.sync_api import sync_playwright

        playwright = sync_playwright().start()
        browser = None
        context = None
        try:
            browser, context = self._open_context(playwright, profile)
            page = context.new_page()
            page.set_default_timeout(self.timeout_ms)
            try:
                page.goto(url, wait_until="domcontentloaded", timeout=self.timeout_ms)
            except Exception:  # noqa: BLE001 - a slow device still renders the form
                pass
            self._settle(page)

            state = self._detect(page, tag=True)
            if not (state.get("password") or state.get("login_step")):
                # Nothing to fill: either already logged in or an unusual page.
                verify = self._verify(context, url)
                if verify["authenticated"]:
                    return self._ok_form(
                        url, None, state, verify, page, action, action_url, max_chars, context, session_out,
                        method="session" if profile else "none",
                    )
                return {
                    "status": "no_login_form",
                    "verified": False,
                    "method": "form",
                    "credential": None,
                    "message": "Форма входа не найдена, а страница не открывается без авторизации. Нужна подсказка selectors в login-hints.json.",
                    "page": {"url": state.get("url"), "title": state.get("title")},
                }

            # The account may be visible on the page itself (a router that pre-fills
            # "root", a panel that remembers the user); that is a better key than a guess.
            page_account = None
            if state.get("username") and state["username"].get("prefilled"):
                page_account = self._prefilled_value(page)
            account = user or hint.get("username") or page_account

            stored_list = credentials.resolve_all(
                url,
                account,
                credential=credential,
                hint_credential=hint.get("credential"),
                hint_username=hint.get("username"),
                limit=3,
            )
            if not stored_list:
                host = credentials.host_of(url)
                shown = f" (на странице аккаунт «{page_account}»)" if page_account else ""
                return {
                    "status": "no_credentials",
                    "verified": False,
                    "method": "form",
                    "credential": None,
                    "message": (
                        f"На странице {host} есть форма входа{shown}, но подходящей записи в хранилище нет. "
                        f"Заведите один раз: cmdkey /generic:\"Proteus/secret/web/{host}.<пользователь>\" "
                        f"/user:proteus /pass:<пароль> — брокер подхватит её сам."
                    ),
                }
            self.redactor = Redactor([item.password for item in stored_list])

            failed: list[dict] = []
            last: dict = {}
            for attempt_index, stored in enumerate(stored_list):
                if attempt_index:
                    # A refused attempt leaves the login page behind: start from it again.
                    try:
                        page.goto(url, wait_until="domcontentloaded", timeout=self.timeout_ms)
                    except Exception:  # noqa: BLE001
                        pass
                    self._settle(page)
                    state = self._detect(page, tag=True)
                    if not (state.get("password") or state.get("login_step")):
                        break

                login_user = stored.username or account
                driven = self._drive_steps(page, state, login_user, stored.password)
                if not driven["submitted"]:
                    # Username-first login that never reached the password step.
                    stalled = driven["state"]
                    human = self._human_step(stalled, page)
                    if human:
                        return {
                            "status": "human_step_required",
                            "verified": False,
                            "method": "form",
                            "credential": stored.public(),
                            "human_step": human,
                            "message": human["ask_owner"],
                            "failed_attempts": failed,
                            "page": {"url": stalled.get("url"), "title": stalled.get("title")},
                        }
                    failed.append({"entry": stored.target, "username": login_user, "step": "username"})
                    last = stalled
                    continue

                outcome = self._wait_outcome(page)
                human = self._human_step(outcome, page)
                if human:
                    return {
                        "status": "human_step_required",
                        "verified": False,
                        "method": "form",
                        "credential": stored.public(),
                        "human_step": human,
                        "message": human["ask_owner"],
                        "failed_attempts": failed,
                        "page": {"url": outcome.get("url"), "title": outcome.get("title")},
                    }

                login_url = state.get("url") or url
                final_url = outcome.get("url") or url
                verify = self._verify(context, final_url)
                rendered_ok = bool(outcome) and not outcome.get("password") and not outcome.get("login_step")
                # A device that answers 403 to a bare GET can still hand over an
                # authorised page in the browser; a changed address without a
                # password field is proof enough.
                render_only = (
                    rendered_ok
                    and not verify.get("authenticated")
                    and verify.get("http_status") in (None, 401, 403, 405)
                    and login_url != final_url
                )
                if rendered_ok and (verify.get("authenticated") or render_only):
                    report = self._ok_form(
                        url, stored, outcome, verify, page, action, action_url,
                        max_chars, context, session_out, method="form", username=login_user,
                    )
                    report["verification"] = "http+render" if verify.get("authenticated") else "render"
                    if failed:
                        report["failed_attempts"] = failed
                    return report

                failed.append({
                    "entry": stored.target,
                    "username": login_user,
                    "http_status": verify.get("http_status"),
                })
                last = outcome

            body_text = (last or {}).get("body_head", "")
            return {
                "status": "login_rejected" if _ERROR_TEXT.search(body_text) else "login_not_confirmed",
                "verified": False,
                "method": "form",
                "credential": stored_list[0].public(),
                "failed_attempts": failed,
                "message": (
                    "Вход остановился на шаге с именем пользователя: поле пароля не появилось "
                    "(аккаунт не принят или нужна проверка). Проверьте имя в записи хранилища."
                    if failed and all(item.get("step") == "username" for item in failed)
                    else "Ни одна запись в хранилище не подошла: сервер вернул страницу отказа. "
                    "Проверьте пароль или заведите запись с другим пользователем."
                ),
                "page": {"url": (last or {}).get("url"), "title": (last or {}).get("title")},
            }
        finally:
            # A persistent context owns its browser; closing it flushes cookies to the profile.
            for handle in (context, browser):
                try:
                    if handle is not None:
                        handle.close()
                except Exception:  # noqa: BLE001
                    pass
            playwright.stop()

    def _launch(self, playwright):
        try:
            return playwright.chromium.launch(channel="chrome", headless=self.headless, timeout=self.timeout_ms)
        except Exception:  # noqa: BLE001 - fall back to the bundled build
            return playwright.chromium.launch(headless=self.headless, timeout=self.timeout_ms)

    def _open_context(self, playwright, profile: str | None):
        """(browser, context). With a profile the context is persistent: cookies,
        storage and the 'trusted device' state live in the profile directory and
        survive between calls; without one the context is fresh and thrown away."""
        if profile:
            path = str(_profile_dir(profile))
            options = dict(headless=self.headless, ignore_https_errors=True, timeout=self.timeout_ms)
            try:
                return None, playwright.chromium.launch_persistent_context(path, channel="chrome", **options)
            except Exception:  # noqa: BLE001 - fall back to the bundled build
                return None, playwright.chromium.launch_persistent_context(path, **options)
        browser = self._launch(playwright)
        return browser, browser.new_context(ignore_https_errors=True, user_agent=_USER_AGENT)

    def _drive_steps(self, page, state: dict, login_user: str | None, password: str) -> dict:
        """Fill whatever login step the page shows: a password page directly, or a
        username-first page followed by the password page it leads to."""
        user_filled = False
        for _ in range(_MAX_LOGIN_STEPS):
            if state.get("password"):
                if state.get("username") and login_user and not user_filled:
                    self._fill(page, "user", login_user)
                self._fill(page, "pass", password)
                self._submit(page, state)
                return {"submitted": True, "state": state}
            if state.get("login_step") and login_user and not user_filled:
                self._fill(page, "user", login_user)
                user_filled = True
                self._submit_user_step(page)
                state = self._wait_next_step(page, state)
                continue
            break
        return {"submitted": False, "state": state}

    def _submit_user_step(self, page) -> None:
        if self._click_forward(page):
            return
        try:
            page.locator('[data-lb="user"]').first.press("Enter", timeout=4000)
        except Exception:  # noqa: BLE001
            pass

    def _wait_next_step(self, page, previous: dict) -> dict:
        """After the username step: wait for the password field, a captcha or code
        prompt, or for the page to settle on something else. Pages animate between
        steps, so a single poll with neither field is not yet an answer."""
        deadline = time.time() + min(self.timeout_ms / 1000, 10)
        last = previous
        empty_polls = 0
        while time.time() < deadline:
            page.wait_for_timeout(300)
            current = self._detect(page, tag=True)
            if not current:
                continue
            last = current
            if current.get("password") or current.get("captcha") or current.get("otp"):
                break
            if current.get("login_step"):
                empty_polls = 0
                continue
            empty_polls += 1
            if empty_polls >= 2:
                break
        return last

    def _settle(self, page) -> None:
        try:
            page.wait_for_load_state("networkidle", timeout=min(self.timeout_ms, 6000))
        except Exception:  # noqa: BLE001
            pass
        page.wait_for_timeout(250)

    def _detect(self, page, *, tag: bool = False) -> dict:
        try:
            return page.evaluate(_DETECT_JS, tag) or {}
        except Exception:  # noqa: BLE001 - context destroyed while navigating
            return {}

    def _prefilled_value(self, page) -> str | None:
        try:
            return page.locator('[data-lb="user"]').first.input_value(timeout=1500) or None
        except Exception:  # noqa: BLE001
            return None

    def _fill(self, page, kind: str, value: str) -> None:
        locator = page.locator(f'[data-lb="{kind}"]').first
        try:
            locator.fill(value, timeout=4000)
            if locator.input_value(timeout=1500) == value:
                return
        except Exception:  # noqa: BLE001 - some panels reject .fill, typing works
            pass
        try:
            locator.click(timeout=3000)
            locator.type(value, delay=15, timeout=6000)
        except Exception:  # noqa: BLE001
            pass

    def _click_forward(self, page) -> bool:
        """Click the page's submit button, or failing that its Next/Sign-in button."""
        for kind in ("submit", "next"):
            try:
                if page.locator(f'[data-lb="{kind}"]').count():
                    page.locator(f'[data-lb="{kind}"]').first.click(timeout=5000)
                    return True
            except Exception:  # noqa: BLE001
                pass
        return False

    def _submit(self, page, state: dict) -> None:
        if self._click_forward(page):
            return
        try:
            page.locator('[data-lb="pass"]').first.press("Enter", timeout=4000)
            return
        except Exception:  # noqa: BLE001
            pass
        try:
            page.locator('[data-lb="pass"]').first.evaluate("el => el.form && el.form.requestSubmit ? el.form.requestSubmit() : el.form && el.form.submit()")
        except Exception:  # noqa: BLE001
            pass

    def _wait_outcome(self, page) -> dict:
        deadline = time.time() + self.timeout_ms / 1000
        last: dict = {}
        while time.time() < deadline:
            last = self._detect(page)
            if last and not last.get("password"):
                break
            page.wait_for_timeout(300)
        self._settle(page)
        return self._detect(page) or last

    def _human_step(self, state: dict, page) -> dict | None:
        if not state:
            return None
        still_password = bool(state.get("password"))
        text_inputs = int(state.get("text_inputs") or 0)
        if state.get("captcha") and (still_password or text_inputs <= 1):
            kind, detail = "captcha", "Страница требует капчу"
            ask = "Пройдите капчу на странице входа — её может решить только человек."
        elif state.get("otp") and (still_password or text_inputs <= 2):
            name = (state.get("otp") or {}).get("name") or "код"
            kind, detail = "one_time_code", f"Страница просит одноразовый код (поле {name})"
            ask = f"Введите одноразовый код из приложения или СМС в поле «{name}» — это делает человек."
        else:
            return None
        return {
            "kind": kind,
            "detail": detail,
            "ask_owner": ask,
            "url": state.get("url"),
            "title": state.get("title"),
        }

    def _verify(self, context, url: str) -> dict:
        try:
            response = context.request.get(url, timeout=self.timeout_ms, max_redirects=5)
            body = response.text()[:400_000]
            return {
                "authenticated": response.status < 400 and not _PASSWORD_FIELD.search(body),
                "http_status": response.status,
                "final_url": response.url,
            }
        except Exception as exc:  # noqa: BLE001
            return {"authenticated": False, "error": type(exc).__name__}

    def _ok_form(self, url, stored, state, verify, page, action, action_url, max_chars, context, session_out, *, method, username=None) -> dict:
        report = {
            "status": "ok",
            "method": method,
            "verified": True,
            "credential": stored.public() if stored else None,
            "username_used": username or (stored.username if stored else None),
            "page": {"url": verify.get("final_url") or state.get("url"), "title": state.get("title")},
            "http_status": verify.get("http_status"),
            "cookies": len(context.cookies()),
            "result": None,
        }
        target = action_url or verify.get("final_url") or state.get("url") or url
        report["result"] = self._action_browser(page, context, action, target, max_chars)
        if session_out:
            path = Path(session_out)
            path.parent.mkdir(parents=True, exist_ok=True)
            context.storage_state(path=str(path))
            report["session_file"] = str(path)
        return report

    # -- post-login actions -------------------------------------------------

    def _read_plain(self, url, action, action_url, max_chars) -> Any:
        session = requests.Session()
        return self._action_http(url, action, action_url, max_chars, session)

    def _action_http(self, url, action, action_url, max_chars, session, login_url=None) -> Any:
        if action in ("none", None, ""):
            return None
        target = action_url or url
        guard = login_url or url
        # Never carry the login proof to another host.
        if urlsplit(target).hostname != urlsplit(guard).hostname:
            session = requests.Session()
        try:
            response = session.get(target, timeout=15, verify=False, headers={"User-Agent": _USER_AGENT})
        except requests.RequestException as exc:
            return {"error": type(exc).__name__}
        if action == "json":
            try:
                return {"status": response.status_code, "url": response.url, "json": response.json()}
            except ValueError:
                return {"status": response.status_code, "url": response.url, "text": _strip_markup(response.text, max_chars)}
        return {
            "status": response.status_code,
            "url": response.url,
            "text": self.redactor(_strip_markup(response.text, max_chars)),
        }

    def _action_browser(self, page, context, action, target, max_chars) -> Any:
        if action in ("none", None, ""):
            return None
        try:
            response = page.goto(target, wait_until="domcontentloaded", timeout=self.timeout_ms)
            self._settle(page)
            if action == "screenshot":
                return {"status": response.status if response else None, "url": page.url, "note": "screenshot not requested here"}
            if action == "json":
                text = page.evaluate("() => document.body ? document.body.innerText : ''")
                try:
                    return {"url": page.url, "json": json.loads(text)}
                except ValueError:
                    return {"url": page.url, "text": self.redactor(text[:max_chars])}
            text = page.evaluate("() => document.body ? document.body.innerText : ''")
            return {
                "status": response.status if response else None,
                "url": page.url,
                "title": page.title(),
                "text": self.redactor(re.sub(r"\n{3,}", "\n\n", text)[:max_chars]),
            }
        except Exception as exc:  # noqa: BLE001
            return {"error": type(exc).__name__}

    # -- plumbing -----------------------------------------------------------

    def _finish(self, report: dict) -> dict:
        self.redactor = self.redactor or Redactor()
        clean = self.redactor.deep(report)
        clean["elapsed_ms"] = _now_ms() - self.started
        if self.log_enabled:
            self._log(clean)
        return clean

    def _log(self, report: dict) -> None:
        try:
            path = _data_dir() / "logs" / "broker.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            event = {
                "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "host": report.get("host"),
                "status": report.get("status"),
                "method": report.get("method"),
                "credential": (report.get("credential") or {}).get("target"),
                "http_status": report.get("http_status"),
                "elapsed_ms": report.get("elapsed_ms"),
                "human_step": (report.get("human_step") or {}).get("kind"),
            }
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(event, ensure_ascii=False) + "\n")
        except OSError:
            pass


def _normalise_url(value: str) -> str:
    value = (value or "").strip()
    if not value:
        raise ValueError("empty url")
    if "://" not in value:
        value = "http://" + value
    return value


def _join(base: str, path: str) -> str:
    parts = urlsplit(base)
    return f"{parts.scheme}://{parts.netloc}{path}"


def open_authenticated(url: str, **kwargs) -> dict:
    return LoginBroker().open_authenticated(url, **kwargs)
