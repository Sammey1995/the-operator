"""Standalone headless Chrome CDP launcher for Windows.

Scope, deliberately narrow
--------------------------
This module starts (or recognises) ONE windowless, headless Chrome on a
dedicated, pre-existing profile, proves that the process listening on the
configured loopback CDP port is that Chrome, and can stop the exact process
it started. It opens ``about:blank`` and nothing else.

It does NOT navigate to a service, automate sign-in or consent, read cookies
or profile contents, create/copy a profile, or wire itself into any panel
seat. Those exclusions are the safety boundary, not unfinished work: a
browser process launcher is ordinary local tooling, while driving a
third-party signed-in session is a separate decision with separate rules.

Why the checks are this strict
------------------------------
CDP is full control of a browser. The expensive failures are therefore not
"Chrome did not start" but:

* exposing CDP beyond loopback (``0.0.0.0``, a LAN address, or a name whose
  resolution this code did not prove);
* landing in the owner's everyday/default Chrome profile;
* adopting whichever stranger happened to hold the configured port;
* launching over a GUI Chrome that already holds the dedicated profile;
* killing Chrome by name/tree and taking the owner's browser with it.

Every one of those fails closed here, with a named reason. Identity is
checked from the live Windows process table (netstat names the listening
PID, CIM names its command line), never from a record file this launcher
wrote earlier -- a stale record plus PID reuse is exactly how an innocent
process gets adopted or killed.

Windows only, honestly: the identity proof below is netstat + CIM and the
windowless launch is CREATE_NO_WINDOW. Pretending the same code had been
proven on Linux/macOS would be a false claim, so other platforms are refused
rather than given a weaker, unverified path.
"""

import base64
import json
import os
import platform
import re
import secrets
import socket
import subprocess
import time
import urllib.parse
import urllib.request

from .profile_guard import (
    ProfileGuardError,
    _normalized,
    _user_data_dir_from_command,
    assert_dedicated_profile,
)

# subprocess.CREATE_NO_WINDOW exists only on Windows builds of Python.
# Naming the documented Win32 value keeps this module importable (and its
# offline tests runnable) on Linux while the real launch remains Windows-only.
CREATE_NO_WINDOW = 0x08000000

# Only numeric loopback. "localhost" is refused on purpose: its resolution
# is host-file/DNS dependent and can name a different family or address than
# the one Chrome was told to bind, so the port identity proof would be about
# an endpoint nobody pinned down. 0.0.0.0/:: are wildcard binds, not loopback.
_LOOPBACK_HOSTS = ("127.0.0.1", "::1")


class HeadlessCdpError(RuntimeError):
    """The launcher refused, or Chrome did not come up provably ours.

    One exception type for every refusal so a caller cannot accidentally
    catch "launch failed" and fall through to an unverified browser while
    missing "a foreign process holds the port"."""


def _expand(value):
    # Same spellings the panel config accepts ({HOME}, ~, $VARS / %VARS% via
    # expandvars on the host platform), so a path copied from a panel config
    # means the same thing here.
    return os.path.expandvars(
        os.path.expanduser(str(value).replace("{HOME}", os.path.expanduser("~"))))


def _switch_values(command, name):
    """Every value of ``--name`` / ``--name=value`` in a flat command line.

    The switch must start a token (string start or whitespace, plus the
    opening quote of a Windows whole-token-quoted switch), so text buried in
    a URL or another switch's value is never promoted to a switch. Callers
    refuse differing duplicates instead of guessing Chromium's precedence
    in a string whose original token boundaries are already lost."""
    values = []
    for match in re.finditer(
            r'(?:^|\s)"?--' + re.escape(name) + r'(?:=([^\s"]+))?(?=\s|"|$)',
            str(command)):
        values.append(match.group(1) or "")
    return values


def _single_switch(command, name):
    values = _switch_values(command, name)
    if len(set(values)) != 1:
        return None
    return values[0]


def _command_exe(command):
    """Executable basename of a Windows CIM command line, either slash.

    CIM usually quotes the executable when its path has spaces; unquoted,
    the first token is the only honest reading."""
    text = str(command or "").strip()
    if text.startswith('"'):
        end = text.find('"', 1)
        exe = text[1:end] if end > 0 else ""
    else:
        exe = text.split()[0] if text.split() else ""
    return re.split(r"[\\/]", exe)[-1].casefold()


class HeadlessCdpLauncher:
    """One dedicated-profile headless Chrome, owned or verified-adopted.

    ``profile_dir`` is required and must already be a Chrome user-data
    directory (see _validate_profile). ``cdp_url`` must be numeric loopback
    HTTP with an explicit unprivileged port. The underscore arguments are
    test seams only -- production callers leave them alone, because an
    injected process table is, by definition, not proof of anything.
    """

    def __init__(self, profile_dir, cdp_url="http://127.0.0.1:9222",
                 chrome_path=None, startup_timeout_s=30, log=None,
                 allow_fresh_profile=False,
                 _platform=None, _popen=None, _runner=None, _probe=None,
                 _sleep=None, _monotonic=None, _browser_close=None):
        self.log = log or (lambda _msg: None)
        self._platform = _platform or platform.system()
        if self._platform != "Windows":
            raise HeadlessCdpError(
                f"headless CDP launcher is Windows-only (netstat/CIM identity "
                f"proof + CREATE_NO_WINDOW); refusing on {self._platform!r} "
                f"rather than running an unverified equivalent")
        self.host, self.port = self._parse_cdp_url(cdp_url)
        self.cdp_url = (f"http://[{self.host}]:{self.port}"
                        if ":" in self.host else
                        f"http://{self.host}:{self.port}")
        self.profile_dir, self._fresh_profile = self._validate_profile(
            profile_dir, allow_fresh_profile)
        self.chrome_path = self._validate_chrome(chrome_path)
        if isinstance(startup_timeout_s, bool) or \
                not isinstance(startup_timeout_s, (int, float)) or \
                not 1 <= startup_timeout_s <= 120:
            # Bounded on both ends: an unbounded wait hangs a panel run
            # forever, and a sub-second budget only manufactures failures.
            raise HeadlessCdpError(
                f"startup_timeout_s must be a number in [1, 120], got "
                f"{startup_timeout_s!r}")
        self.startup_timeout_s = float(startup_timeout_s)
        self._popen = _popen or subprocess.Popen
        self._runner = _runner or self._run_quiet
        self._probe = _probe or self._probe_version
        self._sleep = _sleep or time.sleep
        self._monotonic = _monotonic or time.monotonic
        self._browser_close = _browser_close or self._send_browser_close
        self._proc = None          # set ONLY for a process we started
        self._ws_url = None
        # True only after the live process table proved the listener is the
        # PID we started. Browser.close is gated on it: on a port race the
        # answering endpoint is a STRANGER, and cleanup that politely closed
        # their browser would be the exact harm this module exists to avoid.
        self._owned_verified = False
        self._info = None

    # -- configuration validation -----------------------------------------
    @staticmethod
    def _parse_cdp_url(cdp_url):
        parsed = urllib.parse.urlparse(str(cdp_url).strip())
        try:
            port = parsed.port
        except ValueError:
            port = None
        if parsed.scheme != "http" or parsed.hostname not in _LOOPBACK_HOSTS \
                or not port or not 1024 <= port <= 65535 \
                or parsed.username or parsed.password \
                or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            # Path/query/credentials are refused rather than trimmed: a URL
            # carrying them was probably pasted from somewhere else, and
            # silently launching a debug port from a misread URL is worse
            # than one loud configuration error.
            raise HeadlessCdpError(
                f"CDP URL {cdp_url!r} refused: it must be plain "
                f"http://127.0.0.1:<1024-65535> or http://[::1]:<port> with "
                f"no credentials, path or query. Remote, wildcard and "
                f"'localhost' CDP are never launched or adopted")
        return parsed.hostname, port

    @staticmethod
    def _validate_profile(profile_dir, allow_fresh_profile=False):
        if not profile_dir or not str(profile_dir).strip():
            raise HeadlessCdpError(
                "a configured dedicated profile_dir is required; this "
                "launcher never guesses one and never uses Chrome's default")
        try:
            # Reuse the panel guard instead of copying its rules: default
            # locations, symlinks into them, and home/config roots must mean
            # exactly the same thing here as everywhere else in the panel.
            path = assert_dedicated_profile(_expand(profile_dir))
        except ProfileGuardError as exc:
            raise HeadlessCdpError(str(exc)) from exc
        if os.path.isfile(os.path.join(path, "Local State")):
            # "Local State" is the file Chrome itself writes in a user-data
            # directory. Its presence (never its contents -- nothing in the
            # profile is read) distinguishes a real Chrome profile from an
            # empty folder or a wrong directory named by mistake.
            return path, False
        # A brand-new seat has a chicken-and-egg problem the first version
        # missed (live, Dec 18, 2026: no ChatGPT profile existed on either
        # Windows machine, so the launcher could never start the very
        # browser whose first run creates the profile). The narrow escape
        # is explicit and fresh-only: the caller must ask for it, the path
        # must be absent or a genuinely empty directory, and Chrome itself
        # creates every profile file locally on first launch. Nothing is
        # copied in from anywhere, and a non-empty directory without
        # "Local State" still refuses -- that shape is a wrong directory,
        # not a new profile, and launching Chrome into it would scribble
        # over whatever it actually is.
        fresh = not os.path.exists(path) or (
            os.path.isdir(path) and not os.listdir(path))
        if allow_fresh_profile is True and fresh:
            os.makedirs(path, exist_ok=True)
            return path, True
        if not os.path.isdir(path):
            raise HeadlessCdpError(
                f"dedicated profile {path} does not exist; refusing to "
                f"create it without allow_fresh_profile=True")
        raise HeadlessCdpError(
            f"{path} has no Chrome 'Local State' file, so it is not a "
            f"proven Chrome user-data directory; refusing to launch "
            f"Chrome into an unproven directory")

    @staticmethod
    def _validate_chrome(chrome_path):
        candidates = []
        if chrome_path:
            candidates = [_expand(chrome_path)]
        else:
            # The three standard Chrome install locations, in order. No PATH
            # search: a bare "chrome" resolves through whatever PATH the
            # calling service inherited, which is not an identity.
            for root in (os.environ.get("ProgramFiles"),
                         os.environ.get("ProgramFiles(x86)"),
                         os.environ.get("LOCALAPPDATA")):
                if root:
                    candidates.append(os.path.join(
                        root, "Google", "Chrome", "Application", "chrome.exe"))
        for candidate in candidates:
            if os.path.isfile(candidate) and \
                    re.split(r"[\\/]", candidate)[-1].casefold() == "chrome.exe":
                return os.path.abspath(candidate)
        raise HeadlessCdpError(
            f"no chrome.exe found at {candidates or 'any standard location'}; "
            f"configure chrome_path explicitly")

    # -- live Windows process table ----------------------------------------
    @staticmethod
    def _run_quiet(argv, timeout=15):
        """Bounded, windowless helper command; None on any failure.

        None means "unverifiable", and every caller treats unverifiable as a
        refusal -- a helper that timed out must never read as "port free"."""
        try:
            result = subprocess.run(
                argv, capture_output=True, text=True, timeout=timeout,
                creationflags=CREATE_NO_WINDOW, stdin=subprocess.DEVNULL)
        except Exception:
            return None
        return result.stdout if result.returncode == 0 else None

    def _listeners(self):
        """[(local_address, pid)] for every TCP listener on our port.

        Both families are asked: a v6 squatter on the same port is still a
        process a connect could land on, so checking only the family we
        plan to bind would leave the other one unexamined."""
        found = []
        for family in ("tcp", "tcpv6"):
            out = self._runner(["netstat", "-ano", "-p", family])
            if out is None:
                raise HeadlessCdpError(
                    f"netstat ({family}) could not be read, so who holds CDP "
                    f"port {self.port} is unverifiable; refusing")
            for line in out.splitlines():
                fields = line.split()
                if len(fields) >= 5 and fields[0].upper() == "TCP" \
                        and fields[3].upper() == "LISTENING" \
                        and fields[4].isdigit():
                    address, _, port = fields[1].rpartition(":")
                    if port == str(self.port):
                        found.append((address.strip("[]"), int(fields[4])))
        return found

    def _chrome_processes(self):
        """{pid: command_line or None} for every chrome.exe, via CIM."""
        out = self._runner([
            "powershell.exe", "-NoProfile", "-NonInteractive", "-Command",
            "Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
            "Select-Object ProcessId,CommandLine | ConvertTo-Json -Compress"])
        if out is None:
            raise HeadlessCdpError(
                "the Windows process table (CIM) could not be read, so no "
                "Chrome identity can be proven; refusing")
        if not out.strip():
            return {}
        try:
            rows = json.loads(out)
        except ValueError as exc:
            raise HeadlessCdpError(
                f"CIM process table was not readable JSON ({exc}); refusing")
        # ConvertTo-Json emits a bare object for one process, a list for many.
        if isinstance(rows, dict):
            rows = [rows]
        processes = {}
        for row in rows if isinstance(rows, list) else []:
            if isinstance(row, dict) and isinstance(row.get("ProcessId"), int):
                command = row.get("CommandLine")
                processes[row["ProcessId"]] = \
                    command if isinstance(command, str) and command.strip() else None
        return processes

    def _identity_problem(self, pid, command):
        """None when `command` provably is our headless Chrome, else why not."""
        if not command:
            return f"pid {pid}: command line unreadable (another user, or no rights)"
        if _command_exe(command) != "chrome.exe":
            return f"pid {pid}: listener is {_command_exe(command) or 'unknown'}, not chrome.exe"
        if _switch_values(command, "type"):
            return f"pid {pid}: a Chrome child process (--type=), not the browser"
        # The panel guard's flat-command parser, reused: it already refuses
        # differing duplicates and unbalanced quoting instead of guessing.
        data_dir = _user_data_dir_from_command(command)
        if not data_dir:
            return f"pid {pid}: no single readable --user-data-dir (default profile, or ambiguous)"
        if _normalized(data_dir) != _normalized(self.profile_dir):
            return f"pid {pid}: --user-data-dir {data_dir} is not the configured dedicated profile"
        if _single_switch(command, "remote-debugging-port") != str(self.port):
            return f"pid {pid}: --remote-debugging-port is not exactly {self.port}"
        if _single_switch(command, "remote-debugging-address") != self.host:
            # Required, not optional: without it the bind Chrome chose is
            # not the bind this configuration named, even if netstat happens
            # to show loopback right now.
            return f"pid {pid}: --remote-debugging-address is not exactly {self.host}"
        headless = _single_switch(command, "headless")
        if headless not in ("", "new", "old"):
            # A GUI Chrome on this profile may be a human mid-session.
            # Adopting it would drive their visible window; launching over
            # it would fight Chromium's singleton. Both are refusals.
            return f"pid {pid}: Chrome on this profile is not headless"
        return None

    def _check_existing(self):
        """Verified listener info, None when the port/profile are free.

        Raises for every other shape: foreign listener, wildcard bind,
        unverifiable Chrome, or a Chrome holding the profile without the
        port. 'Free' is the only outcome that may launch."""
        processes = self._chrome_processes()
        listeners = self._listeners()
        listener_pids = {pid for _addr, pid in listeners}
        for address, pid in listeners:
            if address != self.host:
                raise HeadlessCdpError(
                    f"CDP port {self.port} is bound on {address!r} (pid {pid}), "
                    f"not only {self.host}; refusing a possibly remote-exposed "
                    f"debug port. Nothing was adopted, killed, or launched")
            problem = self._identity_problem(pid, processes.get(pid))
            if problem:
                raise HeadlessCdpError(
                    f"refusing the process on CDP port {self.port}: {problem}. "
                    f"It was not adopted, not killed, and no second Chrome "
                    f"was launched over it")
        for pid, command in processes.items():
            if pid in listener_pids:
                continue
            if command is None:
                raise HeadlessCdpError(
                    f"chrome.exe pid {pid} has an unreadable command line, so "
                    f"whether it holds {self.profile_dir} cannot be proven; "
                    f"refusing rather than launching on a guess")
            if _switch_values(command, "type"):
                continue        # renderer/GPU child; its main process decides
            data_dir = _user_data_dir_from_command(command)
            if data_dir and _normalized(data_dir) == _normalized(self.profile_dir):
                raise HeadlessCdpError(
                    f"Chrome pid {pid} already holds the dedicated profile "
                    f"{self.profile_dir} without serving the verified CDP "
                    f"endpoint (a GUI session, or an orphan); refusing to "
                    f"launch over it or kill it")
        if not listeners:
            return None
        return {"pid": sorted(listener_pids)[0], "owned": False,
                "profile_dir": self.profile_dir, "cdp_url": self.cdp_url}

    # -- CDP HTTP probe ------------------------------------------------------
    def _probe_version(self):
        """GET /json/version, or None when it does not answer cleanly.

        No proxy, ever: this is a loopback identity probe, and an inherited
        HTTP_PROXY would send it (and the trust placed in its answer)
        somewhere else entirely. Bounded read, short timeout."""
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(f"{self.cdp_url}/json/version", timeout=3) as fh:
                data = json.loads(fh.read(65536).decode("utf-8", "replace"))
        except Exception:
            return None
        return data if isinstance(data, dict) else None

    def _accept_version(self, version):
        """Validate /json/version and pin the browser websocket URL.

        The websocket must be the browser target on the very host:port being
        verified. Following an answer that points elsewhere is how a local
        squatter hands the caller a different browser than the one checked."""
        ws = urllib.parse.urlparse(str((version or {}).get("webSocketDebuggerUrl") or ""))
        try:
            ws_port = ws.port
        except ValueError:
            ws_port = None
        if ws.scheme != "ws" or ws.hostname != self.host or ws_port != self.port \
                or not re.fullmatch(r"/devtools/browser/[^/]+", ws.path or ""):
            raise HeadlessCdpError(
                "CDP /json/version did not name this endpoint's own browser "
                "websocket; refusing to trust or follow it")
        self._ws_url = str(version["webSocketDebuggerUrl"])
        return str(version.get("Browser") or "Chrome")

    # -- launch / stop -------------------------------------------------------
    def _argv(self):
        # Minimal flag set, on purpose. No --no-sandbox (the sandbox is a
        # real boundary on a profile a human signed into), no automation-
        # hiding or web-security flags, no extensions/sync surgery: a
        # launcher that needs those to work is telling you something about
        # the route, and the answer is to stop, not to add flags.
        # --user-data-dir MUST be the single-token = form: Chromium's parser
        # reads a bare --user-data-dir as empty, which silently means the
        # DEFAULT profile (proven live in this repo, Dec 11, 2026).
        return [
            self.chrome_path,
            "--headless=new",
            f"--remote-debugging-address={self.host}",
            f"--remote-debugging-port={self.port}",
            f"--user-data-dir={self.profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            # A previous hard stop must not turn the next headless start into
            # a restore prompt nobody can see or answer.
            "--hide-crash-restore-bubble",
            "--window-size=1280,800",
            "about:blank",
        ]

    def ensure(self):
        """Return verified info for the headless Chrome on the CDP port.

        Adopts an already-running Chrome only when the live process table
        proves it is this exact headless/profile/loopback configuration
        (and then never stops it -- it is not ours). Otherwise launches,
        waits a bounded time, and re-proves identity against the PID we
        actually started, because the port could have been taken between
        the pre-check and the bind."""
        if self._info is not None and (self._proc is None or self._proc.poll() is None):
            return dict(self._info)
        self._info = None
        existing = self._check_existing()
        if existing is not None:
            version = self._probe()
            if version is None:
                raise HeadlessCdpError(
                    f"a verified-profile Chrome holds port {self.port} but "
                    f"CDP does not answer; refusing to launch over it")
            existing["browser"] = self._accept_version(version)
            self._info = existing
            self.log(f"headless CDP: adopted verified Chrome pid "
                     f"{existing['pid']} on {self.cdp_url} (not owned)")
            return dict(existing)

        self._proc = self._popen(
            self._argv(), stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            # Windowless as well as headless: headless Chrome has no browser
            # window, and CREATE_NO_WINDOW keeps any console it might spawn
            # off the owner's desktop and taskbar too.
            creationflags=CREATE_NO_WINDOW, close_fds=True)
        deadline = self._monotonic() + self.startup_timeout_s
        try:
            while True:
                if self._proc.poll() is not None:
                    raise HeadlessCdpError(
                        f"headless Chrome (pid {self._proc.pid}) exited with "
                        f"{self._proc.poll()} before CDP answered; the profile "
                        f"may be locked or Chrome may have refused the launch")
                version = self._probe()
                if version is not None:
                    # Identity BEFORE trusting the answer's websocket URL:
                    # until the listener is proven to be our PID, everything
                    # the endpoint says is a stranger's claim.
                    self._verify_own_listener()
                    self._owned_verified = True
                    browser = self._accept_version(version)
                    if self._fresh_profile and not os.path.isfile(
                            os.path.join(self.profile_dir, "Local State")):
                        # Chrome answered CDP but wrote no profile: it ran
                        # somewhere else, or not at all in the way claimed.
                        # Refusing here (stop() runs in the handler below)
                        # keeps a fresh-profile launch from reporting a
                        # seat that would vanish on the next start.
                        raise HeadlessCdpError(
                            "fresh-profile Chrome answered CDP but created "
                            "no 'Local State' in the dedicated profile; "
                            "refusing an unproven profile")
                    self._info = {"pid": self._proc.pid, "owned": True,
                                  "profile_dir": self.profile_dir,
                                  "cdp_url": self.cdp_url, "browser": browser}
                    self.log(f"headless CDP: launched Chrome pid "
                             f"{self._proc.pid} on {self.cdp_url}")
                    return dict(self._info)
                remaining = deadline - self._monotonic()
                if remaining <= 0:
                    raise HeadlessCdpError(
                        f"headless Chrome did not answer CDP on {self.cdp_url} "
                        f"within {self.startup_timeout_s:g}s; stopping only "
                        f"the process this launcher started")
                self._sleep(min(0.2, remaining))
        except BaseException:
            # Any failure after Popen stops OUR process before propagating:
            # a half-proven Chrome left holding the profile and port would
            # poison every later run. stop() touches no other PID.
            self.stop()
            raise

    def _verify_own_listener(self):
        listeners = self._listeners()
        if not listeners:
            raise HeadlessCdpError(
                "CDP answered but netstat shows no listener to identify; "
                "refusing an unidentifiable browser")
        processes = self._chrome_processes()
        for address, pid in listeners:
            if address != self.host or pid != self._proc.pid:
                raise HeadlessCdpError(
                    f"CDP port {self.port} listener is {address} pid {pid}, "
                    f"not the Chrome this launcher started (pid "
                    f"{self._proc.pid}); the port was taken in between. "
                    f"Stopping only our process")
            problem = self._identity_problem(pid, processes.get(pid))
            if problem:
                raise HeadlessCdpError(
                    f"launched Chrome failed its own identity check: {problem}")

    def stop(self):
        """Stop only the Popen object this launcher started. Idempotent.

        An adopted browser is never stopped, Chrome is never killed by name
        or process tree, and a PID number is never signalled from a record:
        the live Popen handle is the only ownership proof used. Browser.close
        is tried first so Chrome flushes its profile cleanly; terminate/kill
        of that same handle are the bounded fallbacks."""
        proc, self._proc, self._info = self._proc, None, None
        verified, self._owned_verified = self._owned_verified, False
        if proc is None or proc.poll() is not None:
            self._ws_url = None
            return
        if verified and self._ws_url:
            try:
                self._browser_close(self._ws_url)
                proc.wait(timeout=5)
                return
            except Exception:
                pass            # fall through to the handle, still only ours
        self._ws_url = None
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
                return
            except Exception:
                pass
        if proc.poll() is None:
            proc.kill()
            try:
                proc.wait(timeout=5)
            except Exception:
                self.log(f"headless CDP: Chrome pid {proc.pid} did not exit "
                         f"even after kill; leaving it named, not hunting "
                         f"other processes")

    @staticmethod
    def _send_browser_close(ws_url, timeout=3):
        """One CDP Browser.close over a dependency-free websocket.

        Exactly one method is ever sent by this module, and it is the one
        that closes the browser we started -- no target, page, navigation
        or content method exists here. The URL was already pinned to our
        loopback endpoint by _accept_version; it is re-checked anyway,
        because a close sent to the wrong browser is still harm."""
        parsed = urllib.parse.urlparse(ws_url)
        if parsed.scheme != "ws" or parsed.hostname not in _LOOPBACK_HOSTS \
                or not parsed.port \
                or not re.fullmatch(r"/devtools/browser/[^/]+", parsed.path or ""):
            raise HeadlessCdpError(f"refusing Browser.close to {ws_url!r}")
        host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
        key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
        with socket.create_connection((parsed.hostname, parsed.port),
                                      timeout=timeout) as sock:
            sock.settimeout(timeout)
            sock.sendall((
                f"GET {parsed.path} HTTP/1.1\r\nHost: {host}:{parsed.port}\r\n"
                f"Upgrade: websocket\r\nConnection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n"
            ).encode("ascii"))
            reply = b""
            while b"\r\n\r\n" not in reply and len(reply) < 16384:
                chunk = sock.recv(4096)
                if not chunk:
                    break
                reply += chunk
            if b" 101 " not in reply.split(b"\r\n", 1)[0]:
                raise HeadlessCdpError("CDP websocket upgrade was refused")
            payload = json.dumps(
                {"id": 1, "method": "Browser.close"}).encode("utf-8")
            # Client frames must be masked (RFC 6455); payload is <126 bytes
            # by construction, so the short length form is the only one needed.
            mask = secrets.token_bytes(4)
            frame = bytes([0x81, 0x80 | len(payload)]) + mask + bytes(
                b ^ mask[i % 4] for i, b in enumerate(payload))
            sock.sendall(frame)
