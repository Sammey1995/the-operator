"""Browser-login credentials + settings for The Operator (Sammey1995's
change order, Dec 1, 2026).

THE FILE: one master credentials file for all three AIs, in the plain
assignment-line style Sammey1995 asked for — he reads and edits it by hand:

    GeminiLogin='sam@example.com'
    GeminiPass='secret'
    GeminiUseAPI=true
    GeminiUse2FAGoogle=0

One file (not three) for the same reason the operator has one config file:
one place to edit, one `chmod 600`, one gitignore line, one lookup story.
The parser below reads the lines itself — the file is NEVER executed as
shell, imported, or eval'd.

Lookup order mirrors load_config() in operator/panel.py:
  1. $PANEL_CREDENTIALS
  2. operator/credentials.conf            (next to this file)
  3. ~/.config/the-operator/credentials.conf

The repo ships only the template, operator/credentials.example.conf, with
EMPTY Login/Pass values. Sammey1995 fills the real values in himself, on each
machine. This module never logs or prints a password anywhere; the only
place a password goes is the login flow that fills the sign-in form. It
never reads any other credential store (the Gemini API key FILE stays
the vendored gemini.py's own business, untouched here — GeminiAPIKey
below is a separate, optional first-precedence source that lives in
this file).

Keys (prefix per AI: Gemini / ChatGPT / Perplexity):
  <AI>Login / <AI>Pass          the account credentials for that AI's
                                browser login (single-quoted values)
  <AI>UseLoginWithGoogle        'Use Login with Google' (true/false):
                                sign in through Google instead of the
                                service's own email+password form
  <AI>Use2FAGoogle              'Use2FAGoogle' (integer):
                                  0 = OFF
                                  1 = Text Message 2FA Code
                                  2 = Google Authenticator/6 Digit Code
  <AI>TotpCommand               mode 2 only: the command that prints a
                                fresh 6-digit code on this machine
                                (default 'oauthgen Google' — the Mint VM
                                route). Codes are generated at runtime and
                                used immediately; TOTP keys are never
                                read, copied, or stored by this code.
  GeminiUseAPI                  (boolean, Gemini only; default true)
                                true  = ask_gemini uses the API route —
                                        even when browser credentials are
                                        filled in — UNLESS the API fails
                                        to AUTHENTICATE, in which case it
                                        falls back to the browser route
                                        automatically and the result's
                                        'route' field says which route
                                        served it.
                                false = ask_gemini uses the browser route
                                        directly; the API is never tried.
  GeminiRoute                   (string, Gemini only; default 'api-first')
                                Which routing strategy ask_gemini uses
                                when GeminiUseAPI is true (with
                                GeminiUseAPI=false the browser route
                                serves directly and this setting is not
                                consulted — GeminiUseAPI keeps its exact
                                meaning either way):
                                  'api-first'     = today's behavior:
                                        the API route serves, with the
                                        automatic browser fallback on
                                        authentication failure only.
                                  'browser-first' = the browser route
                                        serves first; if it fails (no
                                        answer, sign-in failure, engine
                                        error) the same ask falls back
                                        to the API route, and the
                                        result carries 'browser_error'.
                                  'both'          = the same question
                                        is put to BOTH routes; the
                                        result's 'answer' carries both
                                        answers, labeled by route, plus
                                        a per-route breakdown in
                                        'answers_by_route'. If one route
                                        fails, the other's answer is
                                        returned with a plain note that
                                        the failed route produced none.
                                Absent or empty = 'api-first', so a
                                config written before this setting
                                existed behaves exactly as it always did.
  GeminiAPIKey                  (string, Gemini only; default '')
                                The API key used by the API route. When
                                non-empty it is checked FIRST, ahead of
                                the vendored gemini.py's own sources
                                (env GEMINI_API_KEY / GOOGLE_API_KEY,
                                then ~/.config/custom-gemini/api_key).
                                Empty = those existing sources are used,
                                in their existing order. Handled like a
                                password: never logged or repr'd.
"""

import os
import re
import shlex
import shutil
import subprocess
import time


def _split_command(raw):
    """Split a TotpCommand string into argv.

    POSIX shlex on POSIX. On Windows, POSIX shlex would eat the
    backslashes in a path like C:\\Program Files\\...\\python.exe and
    split it at the space, so use non-POSIX mode (backslashes and
    spaces behave the Windows way) and strip one layer of surrounding
    quotes from each token. Quote the executable path in the setting
    if it contains spaces.
    """
    if os.name == "nt":
        parts = shlex.split(raw, posix=False)
        return [
            p[1:-1]
            if len(p) >= 2 and p[0] == p[-1] and p[0] in "\"'"
            else p
            for p in parts
        ]
    return shlex.split(raw)

_HERE = os.path.dirname(os.path.abspath(__file__))

AI_NAMES = ("perplexity", "chatgpt", "gemini")
_PREFIXES = {"perplexity": "Perplexity", "chatgpt": "ChatGPT", "gemini": "Gemini"}

USE_2FA_OFF = 0
USE_2FA_SMS = 1
USE_2FA_TOTP = 2

GEMINI_ROUTE_API_FIRST = "api-first"
GEMINI_ROUTE_BROWSER_FIRST = "browser-first"
GEMINI_ROUTE_BOTH = "both"
GEMINI_ROUTES = (GEMINI_ROUTE_API_FIRST, GEMINI_ROUTE_BROWSER_FIRST, GEMINI_ROUTE_BOTH)
DEFAULT_GEMINI_ROUTE = GEMINI_ROUTE_API_FIRST

DEFAULT_TOTP_COMMAND = ["oauthgen", "Google"]

# The lookarounds refuse to carve six digits out of a LONGER number:
# a TOTP shim's output can carry timestamps, phone fragments, or other
# long digit runs, and a substring of one of those is not a code.
_CODE_RE = re.compile(r"(?<!\d)(\d{6})(?!\d)")
_TRUE_WORDS = ("true", "yes", "1", "on")
_FALSE_WORDS = ("false", "no", "0", "off")


class CredentialsError(Exception):
    """The credentials file exists but cannot be used as configured."""


class LoginSettings:
    """One AI's browser-login settings. The password is write-only in
    spirit: __repr__ never shows it and nothing in the operator logs it."""

    def __init__(self, name, username="", password="", use_login_with_google=False,
                 use2fa_google=USE_2FA_OFF, totp_command=None, gemini_use_api=True,
                 gemini_api_key="", gemini_route=DEFAULT_GEMINI_ROUTE):
        self.name = name
        self.username = username or ""
        self.password = password or ""
        self.use_login_with_google = bool(use_login_with_google)
        self.use2fa_google = use2fa_google
        self.totp_command = list(totp_command) if totp_command else list(DEFAULT_TOTP_COMMAND)
        # Gemini only (parsed from the Gemini keys; ignored elsewhere).
        self.gemini_use_api = bool(gemini_use_api)
        # Gemini only: the ask_gemini routing strategy (see the module
        # docstring). Normalized here so every consumer sees one of
        # GEMINI_ROUTES exactly.
        route = str(gemini_route or "").strip().lower().replace("_", "-")
        self.gemini_route = route if route in GEMINI_ROUTES else DEFAULT_GEMINI_ROUTE
        # Gemini only, password-style handling: the value is never shown
        # by __repr__ and never logged — only whether it is set.
        self.gemini_api_key = gemini_api_key or ""

    @property
    def has_credentials(self):
        return bool(self.username and self.password)

    def __repr__(self):
        extra = ""
        if self.name == "gemini":
            extra = f", gemini_api_key_set={bool(self.gemini_api_key)}, gemini_route={self.gemini_route!r}"
        return (
            f"LoginSettings({self.name!r}, username_set={bool(self.username)}, "
            f"password_set={bool(self.password)}, "
            f"use_login_with_google={self.use_login_with_google}, "
            f"use2fa_google={self.use2fa_google}{extra})"
        )


def credentials_candidates():
    # Precedence order, first existing file wins: the env override lets a
    # single run (or a test) point at a different file without touching the
    # installed one; the repo-local file is the normal per-machine copy;
    # the per-user config dir is the fallback for installs that keep the
    # repo read-only. Mirrors load_config() so config and credentials are
    # found by the same mental model.
    return [
        os.environ.get("PANEL_CREDENTIALS"),
        os.path.join(_HERE, "credentials.conf"),
        os.path.join(os.path.expanduser("~/.config/the-operator"), "credentials.conf"),
    ]


def find_credentials_file():
    for path in credentials_candidates():
        if path and os.path.isfile(path):
            return path
    return None


def _unquote(raw, source, lineno, key):
    """A value is either 'single-quoted', "double-quoted", or bare.
    For quoted values the content runs from the first quote to the LAST
    matching quote on the line, so a password containing a quote of the
    other kind (or even the same kind mid-value) survives; only a value
    whose very last character is its own quote character is ambiguous."""
    raw = raw.strip()
    if raw[:1] in ("'", '"'):
        quote = raw[0]
        end = raw.rfind(quote)
        if end <= 0:
            raise CredentialsError(f"{source}:{lineno}: unterminated quoted value for {key}")
        return raw[1:end]
    # Bare value: a trailing # comment is allowed on bare values only,
    # but ONLY when the # follows whitespace (the shell convention:
    # `Key=value # note` comments, `Key=pass#word` does not). The old
    # code split on ANY #, so a bare password or key containing a #
    # glued to the value was silently truncated — the login flow then
    # typed a different credential than the owner wrote, and the
    # sign-in failed with no hint why. A # at the very start of a bare
    # value is part of the value too: whole-line comments are handled
    # by the line loop in parse_credentials_text, never here. (Quoted
    # values were never affected — their content runs to the last
    # quote, so a # inside quotes already survived.)
    comment = re.search(r"\s+#", raw)
    if comment:
        return raw[:comment.start()].strip()
    return raw


def parse_credentials_text(text, source="<credentials>", log=None):
    """Parse assignment lines into {key: value-string}. Raises
    CredentialsError naming the offending line. When log is given,
    a duplicated key is reported through it (see the note in the loop)."""
    values = {}
    for lineno, raw_line in enumerate(text.splitlines(), 1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise CredentialsError(
                f"{source}:{lineno}: expected a Key='value' assignment line, got: {line[:60]!r}"
            )
        key, _, raw_val = line.partition("=")
        key = key.strip()
        if not key:
            raise CredentialsError(f"{source}:{lineno}: empty key")
        if key in values and log:
            # This file is edited by hand, and a duplicated key is the
            # classic copy-paste accident (e.g. rotating a password by
            # adding the new line and forgetting the old one). The old
            # code silently kept the LAST assignment, so the owner
            # could fix the line he was looking at and still sign in
            # with the stale one — or vice versa — with no clue. The
            # last-wins semantics stay (changing which value wins could
            # break a sign-in that works today); only the silence goes.
            # The warning names the KEY only: values in this file are
            # secrets, and this module never logs them anywhere.
            log(
                f"credentials: WARNING {source}:{lineno}: duplicate key {key!r} — "
                "the later assignment wins; the earlier one is ignored"
            )
        values[key] = _unquote(raw_val, source, lineno, key)
    return values


def _parse_bool(values, key, default, source):
    # Strict on purpose: these switches steer sign-in and routing (2FA
    # mode, API-vs-browser). A typo silently coerced to the default could
    # send a login down the wrong path with no visible error, so an
    # unrecognized word is a malformed-file error, not a default.
    raw = values.get(key)
    if raw is None:
        return default
    low = raw.strip().lower()
    if low in _TRUE_WORDS:
        return True
    if low in _FALSE_WORDS:
        return False
    raise CredentialsError(f"{source}: {key} must be true or false, got {raw!r}")


def _parse_gemini_route(values, source):
    """GeminiRoute: absent/empty = 'api-first' (pre-setting configs behave
    exactly as they always did). A present value must name a known route —
    anything else is a malformed file and raises, like a bad boolean."""
    raw = values.get("GeminiRoute")
    if raw is None or raw.strip() == "":
        return DEFAULT_GEMINI_ROUTE
    route = raw.strip().lower().replace("_", "-")
    if route not in GEMINI_ROUTES:
        raise CredentialsError(
            f"{source}: GeminiRoute must be one of "
            f"{', '.join(GEMINI_ROUTES)}, got {raw!r}"
        )
    return route


def _parse_section(name, values, source):
    prefix = _PREFIXES[name]
    use2fa_raw = values.get(f"{prefix}Use2FAGoogle")
    if use2fa_raw is None or use2fa_raw.strip() == "":
        use2fa = USE_2FA_OFF
    else:
        try:
            use2fa = int(use2fa_raw.strip())
        except ValueError:
            use2fa = -1
        if use2fa not in (0, 1, 2):
            raise CredentialsError(
                f"{source}: {prefix}Use2FAGoogle must be an integer — "
                "0 = OFF, 1 = Text Message 2FA Code, 2 = Google Authenticator/6 Digit Code"
            )
    totp_command = None
    totp_raw = values.get(f"{prefix}TotpCommand")
    if totp_raw and totp_raw.strip():
        try:
            totp_command = _split_command(totp_raw)
        except ValueError as exc:
            raise CredentialsError(f"{source}: {prefix}TotpCommand is not a valid command line: {exc}")
    gemini_use_api = True
    gemini_api_key = ""
    gemini_route = DEFAULT_GEMINI_ROUTE
    if name == "gemini":
        gemini_use_api = _parse_bool(values, "GeminiUseAPI", True, source)
        gemini_api_key = values.get("GeminiAPIKey", "")
        gemini_route = _parse_gemini_route(values, source)
    return LoginSettings(
        name,
        username=values.get(f"{prefix}Login", ""),
        password=values.get(f"{prefix}Pass", ""),
        use_login_with_google=_parse_bool(values, f"{prefix}UseLoginWithGoogle", False, source),
        use2fa_google=use2fa,
        totp_command=totp_command,
        gemini_use_api=gemini_use_api,
        gemini_api_key=gemini_api_key,
        gemini_route=gemini_route,
    )


def load_credentials(log=None):
    """Return {ai_name: LoginSettings} for all three AIs. A missing file is
    NOT an error — every AI simply has no registered credentials (sign-in
    stays fully manual, exactly as before this file existed). A present but
    malformed file raises CredentialsError so the caller can say so plainly
    instead of guessing."""
    path = find_credentials_file()
    if path is None:
        if log:
            log("credentials: no credentials.conf found; browser sign-in stays manual")
        return {name: LoginSettings(name) for name in AI_NAMES}
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    except Exception as exc:
        raise CredentialsError(f"credentials file {path} is unreadable: {exc}")
    values = parse_credentials_text(text, source=path, log=log)
    # Permissions are warn-only, never a refusal: this file is the
    # owner's own hand-edited config, and breaking his sign-in over a
    # loose mode would punish him for the risk instead of surfacing
    # it. The warning goes to the log; the panel keeps working.
    if os.name == "posix":
        try:
            mode = os.stat(path).st_mode & 0o777
            if mode & 0o077 and log:
                log(f"credentials: WARNING {path} has mode {oct(mode)} — it should be 600 (it can hold passwords)")
        except OSError:
            pass
    settings = {name: _parse_section(name, values, path) for name in AI_NAMES}
    if log:
        for name in AI_NAMES:
            s = settings[name]
            extra = (
                f", GeminiUseAPI: {s.gemini_use_api}, GeminiRoute: {s.gemini_route}, "
                f"GeminiAPIKey set: {bool(s.gemini_api_key)}"
                if name == "gemini" else ""
            )
            log(
                f"credentials: {name} loaded from {path} "
                f"(username set: {bool(s.username)}, password set: {bool(s.password)}, "
                f"google login: {s.use_login_with_google}, 2FA mode: {s.use2fa_google}{extra})"
            )
    return settings


def _kill_tree(proc):
    """Kill a timed-out TOTP command's whole process tree (an ssh shim's
    ssh must not outlive the call). Best-effort by construction."""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        else:
            import signal

            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _run_totp_command(cmd, timeout_s):
    """Run the TOTP command and return its stdout text, or None.

    The child's stdout goes to a temp FILE, never a pipe: when the command
    is an ssh shim (the Windows route asks the Mint VM for the code) and
    the session stalls, a grandchild holding inherited pipe handles would
    otherwise block the caller's wait forever — subprocess timeouts cannot
    reap a pipe whose writer is a grandchild (verified live on the Windows
    PC, Dec 1 2026: the login flow wedged at the 2FA step for minutes).
    With a file, the wait is bounded by the timeout and _kill_tree."""
    import tempfile

    with tempfile.TemporaryFile() as out:
        try:
            proc = subprocess.Popen(
                cmd,
                stdout=out,
                stderr=subprocess.DEVNULL,
                stdin=subprocess.DEVNULL,
                start_new_session=(os.name != "nt"),
            )
        except Exception:
            return None
        try:
            rc = proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            _kill_tree(proc)
            try:
                proc.wait(timeout=5)
            except Exception:
                pass
            return None
        if rc != 0:
            return None
        out.seek(0)
        return out.read().decode("utf-8", "replace")


def generate_totp_code(command=None, timeout_s=15):
    """Run the machine's TOTP command (default `oauthgen Google`) and return
    the 6-digit code it prints, or None when it cannot be produced. The code
    is generated at runtime and returned to the caller for immediate use;
    it is never logged or stored here, and the TOTP keys behind the command
    are never read by this code."""
    cmd = list(command) if command else list(DEFAULT_TOTP_COMMAND)
    if os.name == "nt" and cmd:
        # CreateProcess cannot launch a .cmd/.bat directly, and the Windows
        # form of a machine TOTP route is exactly that (e.g. an oauthgen.cmd
        # shim that asks the Mint VM for the code). Route batch shims
        # through cmd /c; real executables run as before.
        resolved = shutil.which(cmd[0])
        if resolved and resolved.lower().endswith((".cmd", ".bat")):
            cmd = ["cmd", "/c", *cmd]
    # One retry: the route to the code (e.g. the PC -> VM ssh path) can
    # flap for a few seconds at a time, and a single stall should not fail
    # a whole sign-in.
    for attempt in range(2):
        text = _run_totp_command(cmd, timeout_s)
        if text:
            matches = _CODE_RE.findall(text)
            if matches:
                # The LAST match: the command prints a label line
                # ("Name: CODE"), and any earlier digit groups in its
                # output (account names, years, counters) are not the
                # code — the code is what the command ends with.
                return matches[-1]
        if attempt == 0:
            time.sleep(3)
    return None
