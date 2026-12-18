"""Dedicated-profile resolution + guard for every browser the panel launches.

Samuel's rule (Dec 6, 2026, stated twice — the second time as "program
that into the script"): the Chrome a panel seat uses must NEVER affect
the browser's main default profile. A panel browser that ran on the
owner's real profile would share cookies, history and locks with the
browser the owner actually uses — and a second Chrome pointed at a
profile that is already open mostly just hands its URL to the running
browser and exits, so automation would silently land in the owner's own
window. Every panel seat therefore runs on its own dedicated profile.

Resolution order (Samuel, Dec 6, 2026, 19:54 CST):
  1. A profile the panel previously made for that seat — the seat's
     configured dedicated path, or an existing panel-area profile —
     is used as-is.
  2. If none is found, the panel creates one.
  3. A profile the panel creates fresh is named "muse" and lives in
     the panel's own area (~/.config/the-operator/muse).

Fail closed: a resolved profile that is empty, or that IS (or sits
inside) a known browser default-profile location, is refused with
ProfileGuardError instead of ever falling back to the default profile.
FIX-065 (Dec 17, 2026) made that a check of LOCATIONS, not spellings:
symlinks are resolved, defaults are matched as path-suffix patterns
(so another user's home, a shared Windows/macOS config, Brave/Edge/
snap/flatpak/beta/Firefox defaults, and home/config roots are all
seen), and the ChatGPT CDP attach path verifies the listening
browser's --user-data-dir before adopting it (vendored controller).
Scope, honestly: the Gemini session asserts on construction and
every resolution of a config value goes through
resolve_dedicated_profile(); the Perplexity MCP server's Chromium
launch lives in upstream node_modules, outside this repo, so that
seat's profile cannot be audited from this tree.

The vendored ChatGPT server cannot import this module (it is a
standalone install), so it carries a self-contained copy of the same
rule in its browser_controller.py — the two implementations are kept
semantically identical on purpose.
"""

import os
import re
import sys

# The name every panel-created profile carries (Samuel's rule, step 3).
CREATED_PROFILE_NAME = "muse"


class ProfileGuardError(RuntimeError):
    """A panel browser launch was refused: the profile it would use is
    not a panel-dedicated one. Raised instead of launching, always —
    falling back to the browser's default profile is exactly the
    failure this guard exists to prevent."""


def panel_area():
    """The panel's own per-user area — where its profiles and config
    live on every platform the panel supports."""
    return os.path.join(os.path.expanduser("~"), ".config", "the-operator")


# FIX-065 (Dec 17, 2026): default locations as COMPONENT PATTERNS, not
# paths built from the panel process's own HOME. The old list could not
# see the cases that actually occur: the Gemini su_user route validates
# in the panel process a profile a worker running as ANOTHER user will
# use (that user's .config/google-chrome was allowed); a Windows
# default in a verbatim-shared config was allowed on Linux (and read
# as a relative path); macOS case-folding was claimed but
# posixpath.normcase is a no-op; and Brave/Edge/snap/flatpak/beta/
# Firefox defaults were absent entirely. A pattern matches as a
# contiguous run of components anywhere in the path — the default dir
# itself or anything inside it, under anyone's home, in either slash
# spelling, case-folded (a Linux dir literally named Google-Chrome
# being refused is the cheap side of this trade). The vendored ChatGPT
# copy carries the same tuple; a test pins the two identical.
DEFAULT_PROFILE_PATTERNS = (
    (".config", "google-chrome"),
    (".config", "google-chrome-beta"),
    (".config", "google-chrome-unstable"),
    (".config", "chromium"),
    (".config", "bravesoftware", "brave-browser"),
    (".config", "microsoft-edge"),
    (".config", "microsoft-edge-beta"),
    (".config", "microsoft-edge-dev"),
    (".mozilla", "firefox"),
    ("snap", "chromium", "common", "chromium"),
    ("snap", "firefox", "common"),
    (".var", "app", "org.chromium.chromium"),
    (".var", "app", "com.google.chrome"),
    (".var", "app", "com.brave.browser"),
    (".var", "app", "org.mozilla.firefox"),
    ("library", "application support", "google", "chrome"),
    ("library", "application support", "google", "chrome beta"),
    ("library", "application support", "chromium"),
    ("library", "application support", "bravesoftware", "brave-browser"),
    ("library", "application support", "microsoft edge"),
    ("library", "application support", "firefox"),
    ("google", "chrome", "user data"),
    ("google", "chrome beta", "user data"),
    ("chromium", "user data"),
    ("bravesoftware", "brave-browser", "user data"),
    ("microsoft", "edge", "user data"),
    ("mozilla", "firefox", "profiles"),
    ("appdata", "roaming", "mozilla", "firefox"),
)


def default_profile_dirs():
    """This user's known default dirs (kept for callers that list them;
    the GUARD itself matches DEFAULT_PROFILE_PATTERNS, which also sees
    other users and other platforms — see the tuple's comment)."""
    home = os.path.expanduser("~")
    dirs = [
        os.path.join(home, ".config", "google-chrome"),
        os.path.join(home, ".config", "chromium"),
        os.path.join(home, "Library", "Application Support", "Google", "Chrome"),
        os.path.join(home, "Library", "Application Support", "Chromium"),
    ]
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        dirs.append(os.path.join(local_appdata, "Google", "Chrome", "User Data"))
        dirs.append(os.path.join(local_appdata, "Chromium", "User Data"))
    return dirs


def _normalized(path):
    """One canonical form for comparison: expanded, absolute, SYMLINKS
    RESOLVED, and case folded on case-insensitive filesystems.

    FIX-065: normcase(abspath(...)) compared spellings, so a seat
    profile symlinked to ~/.config/google-chrome — a synced/restored
    tree, a helpful link — passed the guard and landed the panel in
    the owner's browser. realpath also resolves the existing parent
    of a not-yet-created path, which is the part a symlink can hide.
    Darwin is folded explicitly: posixpath.normcase is a no-op, and
    on case-insensitive APFS the lowercase spelling IS the default.
    """
    expanded = os.path.expandvars(os.path.expanduser(str(path)))
    resolved = os.path.realpath(os.path.abspath(expanded))
    if sys.platform == "darwin":
        return resolved.casefold()
    return os.path.normcase(resolved)


def _components(path):
    """Case-folded path components in EITHER slash spelling, so a
    Windows path in a shared config is parsed as a path on Linux too
    instead of one opaque filename under the cwd."""
    return tuple(part.casefold() for part in re.split(r"[\\/]+", str(path))
                 if part not in ("", "."))


def _matches_default_pattern(path):
    parts = _components(path)
    for pattern in DEFAULT_PROFILE_PATTERNS:
        n = len(pattern)
        if any(parts[i:i + n] == pattern for i in range(len(parts) - n + 1)):
            return True
    return False


def _is_home_or_config_root(path):
    """~ itself, ~/.config itself, and their other-user shapes: a
    user-data-dir there scatters Default/, SingletonLock and the rest
    through the home/config tree, and no seat profile is a home."""
    parts = _components(path)
    if not parts:
        return True                      # filesystem root
    if parts[-1] == ".config":
        return True
    if parts == ("root",):
        return True
    # /home/<user>, /Users/<user>, C:\Users\<user> (drive component
    # rides along in the last shape, hence the tail check).
    if len(parts) >= 2 and parts[-2] in ("home", "users") and \
            len(parts) <= 3:
        return True
    return _normalized(path) == _normalized(os.path.expanduser("~"))


def is_default_profile_dir(path):
    """True when `path` is a browser default-profile location, sits
    inside one, or is a home/config root — checked on BOTH the given
    spelling (a not-yet-created default, a foreign-platform path) and
    the symlink-resolved location (a link into the owner's profile)."""
    if not path:
        return False
    expanded = os.path.expandvars(os.path.expanduser(str(path)))
    if _matches_default_pattern(expanded) or _is_home_or_config_root(expanded):
        return True
    resolved = os.path.realpath(os.path.abspath(expanded))
    return (_matches_default_pattern(resolved)
            or _is_home_or_config_root(resolved))


def assert_dedicated_profile(profile_dir):
    """Validate that `profile_dir` may be used for a panel browser
    launch; returns the expanded absolute path. Raises
    ProfileGuardError when the value is empty/unset or names a browser
    default profile. This is the fail-closed seam every launch goes
    through — a launch with no profile, or with the default profile,
    is impossible while this assertion stands in the launch path."""
    if not profile_dir or not str(profile_dir).strip():
        raise ProfileGuardError(
            "panel browser launch refused: no profile directory was "
            "resolved — the panel never launches a browser without its "
            "own dedicated profile (it would land in the browser's "
            "main default profile)"
        )
    expanded = os.path.expandvars(os.path.expanduser(str(profile_dir)))
    if is_default_profile_dir(expanded):
        raise ProfileGuardError(
            f"panel browser launch refused: {expanded} is the browser's "
            "main default profile location (or a link into one, or a "
            "home/config root) — panel seats always run on their own "
            "dedicated profile (Samuel's rule, Dec 6 2026)"
        )
    return os.path.abspath(expanded)


def resolve_dedicated_profile(configured=None, *, panel_root=None,
                              existing_candidates=(), seat=None):
    """Resolve the dedicated profile dir for one panel seat, following
    Samuel's order, and return its absolute path (created if needed).

    - `configured` (the seat's configured profile_dir) is the profile
      the panel designated for that seat: it is validated (a default
      location raises) and used, created if the panel has not made it
      yet — creating it at the configured dedicated path is the panel
      making its own profile, never touching the browser's.
    - With nothing configured, an existing panel-made profile wins:
      `existing_candidates` first (seat-specific locations the caller
      knows), then a previously created profile in the panel area.
    - When nothing exists yet, the profile is created inside the
      panel's own area and used: "muse-<seat>" for a named seat, the
      legacy bare "muse" only when no seat is named (FIX-065 — the
      bare name for every seat meant any future seat on the bare
      resolver would silently share ChatGPT's profile, cookies and
      all; existing bare installs keep theirs because the seatless
      path is unchanged and candidates still win first).
    """
    if seat is not None and not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", str(seat)):
        raise ProfileGuardError(
            f"panel browser launch refused: seat name {seat!r} cannot "
            f"name a profile directory")
    if configured and str(configured).strip():
        path = assert_dedicated_profile(configured)
        # FIX-065: a configured path that exists as a FILE used to
        # raise raw FileExistsError out of makedirs, which callers
        # classifying guard errors (seat_busy/infra) saw as an
        # unclassified crash. It is a guard refusal, named.
        if os.path.exists(path) and not os.path.isdir(path):
            raise ProfileGuardError(
                f"panel browser launch refused: configured profile "
                f"{path} exists but is not a directory")
        os.makedirs(path, exist_ok=True)
        return path
    root = panel_root or panel_area()
    for candidate in existing_candidates:
        # expandvars as well as expanduser (FIX-065): the assertion
        # always expanded both, so an existing $MYPROF candidate was
        # skipped here and a fresh empty profile created instead —
        # the signed-in profile silently abandoned, the seat reading
        # needs-sign-in, Samuel re-signing-in for nothing.
        if candidate and os.path.isdir(
                os.path.expandvars(os.path.expanduser(str(candidate)))):
            return assert_dedicated_profile(candidate)
    name = f"{CREATED_PROFILE_NAME}-{seat}" if seat else CREATED_PROFILE_NAME
    created = os.path.join(root, name)
    if os.path.exists(created) and not os.path.isdir(created):
        raise ProfileGuardError(
            f"panel browser launch refused: profile path {created} "
            f"exists but is not a directory")
    if not os.path.isdir(created):
        os.makedirs(created, exist_ok=True)
    return assert_dedicated_profile(created)


# ---------------------------------------------------------------------------
# Orphaned-browser check (FIX-010, Dec 15, 2026)
#
# The panel's seat locks (operator/seat_locks.py) exclude live DRIVERS
# from each other, and flock/locking release the moment a driver
# process dies. Neither sees a Chromium the dead driver left behind:
# an orphaned browser keeps holding the seat's profile, and the next
# launch dies on Chromium's own singleton check with a raw
# "profile is already in use" error that reads like a seat failure.
# Lock release is therefore NOT proof the profile is free — before a
# launch, the profile is checked for a live browser process that
# names it in --user-data-dir. Finding one is contention
# (seat_busy with the orphan's PIDs), not an answer failure, and the
# check never kills anything: reaping a browser is an operator
# decision, not a launch-path side effect.
# ---------------------------------------------------------------------------


class ProfileInUseError(ProfileGuardError):
    """A live browser process already holds the seat's profile.

    Carries the holder list (pid + command line per process) so the
    seat layer can report seat_busy with real holder metadata — the
    same shape the seat-lock contention report uses."""

    def __init__(self, profile_dir, holders):
        self.profile_dir = profile_dir
        self.holders = holders
        pids = ", ".join(str(h.get("pid")) for h in holders)
        super().__init__(
            f"panel browser launch refused: profile {profile_dir} is "
            f"already held by live browser process(es) (pid {pids}) — "
            "an earlier driver or worker died without closing its "
            "browser, or a panel browser is already open on this "
            "profile; no new browser was launched"
        )


# FIX-065: exact executable names, not substrings. The old
# any(name in exe) counted `notchrome-editor` as a browser and missed
# headless_shell (Playwright's headless Chromium — the panel's own
# most likely orphan) and firefox entirely. Crashpad/zygote helpers
# are excluded by the --type= rule below, not by name.
_BROWSER_PROCESS_NAMES = frozenset({
    "chrome", "google-chrome", "google-chrome-stable",
    "google-chrome-beta", "google-chrome-unstable", "chromium",
    "chromium-browser", "headless_shell", "brave", "brave-browser",
    "msedge", "microsoft-edge", "firefox", "google chrome",
})


def _is_browser_exe(argv0):
    exe = os.path.basename(str(argv0)).lower()
    if exe.endswith(".exe"):
        exe = exe[:-4]
    return exe in _BROWSER_PROCESS_NAMES


# FIX-065 follow-up (Dec 17, 2026, live Mint VM): Chrome rewrites its
# Linux process title as ONE space-joined string, so /proc/<pid>/cmdline
# splits on \0 into a single element -- "/opt/google/chrome/chrome
# --user-data-dir=/home/samuel/.chrome-muse about:blank" -- and a
# per-element argv scan finds no --user-data-dir at all. That failed
# closed (nothing foreign was adopted) but broke every Linux
# pre-launched-Chrome seat. A one-element argv containing whitespace is
# therefore parsed as the flat command string it is, with the parser
# below. Multi-element argv is NEVER re-joined: there the boundaries are
# real, and a positional element that merely contains
# " --user-data-dir=..." (a URL with spaces, say) must not be promoted
# to a switch.
#
# Threat model, honestly: the process table is self-reported. A same-uid
# process can write any argv or title it likes, \0-separated or not, so
# this fallback gives an impersonator nothing the argv path did not
# already give it. What the guard defends against is ACCIDENTAL adoption
# -- the owner's default Chrome, another tool's dedicated Chrome, a stale
# browser -- and that defence is unchanged: the resolved directory must
# equal this seat's dedicated profile exactly (and, on the CDP path,
# loopback only with every listener checked). Where a flat string is genuinely ambiguous the parser
# refuses rather than guessing (see the duplicate and quote rules).


def _is_process_title(parts):
    """True for the rewritten-title shape: exactly one argv element, and
    it contains whitespace. A lone executable path with spaces also
    matches, harmlessly -- the flat parser then finds no switch in it."""
    return len(parts) == 1 and any(c.isspace() for c in parts[0])


def _user_data_dir_values_from_command(command):
    """Every --user-data-dir value in a flat command string (a rewritten
    Linux process title, Windows CIM, macOS ps), or [] when there is none
    or the string is malformed.

    Rules, each one a refusal to guess:
    * The switch must start a token (string start or whitespace, plus the
      opening quote of a Windows whole-token-quoted switch). A
      --user-data-dir buried inside another token -- a URL query, a
      --foo= value -- is not a switch and is ignored.
    * A quoted value ends at its closing quote. An unquoted value runs
      to the next switch, to a URL positional (https://, about:blank,
      chrome://, ... -- the shapes a browser is actually launched with),
      or to the end, so a profile path with spaces survives whole. That
      direction matters: truncating at the first space would turn the
      foreign sibling "/seat/profile extra" into this seat's profile,
      while running long only ever produces a mismatch and a refusal.
      An unknown trailing token is likewise swallowed into the value
      and refused by the exact-profile comparison, never trimmed off.
    * A stray double quote anywhere but the one legitimate place (the
      closing quote of a Windows whole-token-quoted switch) means the
      quoting is unbalanced and the boundaries are unknowable: no values.
    """
    # URL schemes a browser positional realistically carries. Deliberately
    # a named list, not "anything with a colon": a generic scheme rule
    # would also terminate a profile path whose later component happens
    # to contain a colon, truncating toward a wrong accept.
    terminator = (
        r'(?=\s+(?:"?--\S|"?https?://|"?about:|"?chrome(?:-extension)?://'
        r'|"?data:|"?file://|"?devtools://|"?view-source:|"?blob:)|\s*$)')
    pattern = (
        r'(?:^|\s)"?--user-data-dir'
        r'(?:=(?:"([^"]+)"|(.+?)' + terminator + r')'
        r'|\s+(?:"([^"]+)"|(.+?)' + terminator + r'))')
    values = []
    for match in re.finditer(pattern, str(command)):
        quoted = match.group(1) or match.group(3)
        if quoted:
            values.append(quoted.strip())
            continue
        value = (match.group(2) or match.group(4) or "").strip()
        if value.endswith('"') and value.count('"') == 1:
            # Windows list2cmdline quotes the WHOLE token when the path
            # has spaces ("--user-data-dir=C:\a b\muse"), leaving the
            # closing quote on the captured value.
            value = value[:-1].strip()
        if not value or '"' in value:
            return []      # unbalanced quoting: unknowable, not a guess
        values.append(value)
    return [v for v in values if v]


def _user_data_dir_from_command(command):
    """The single --user-data-dir of a flat command string, or None.

    Differing duplicates refuse (None), unlike true argv where last-wins
    is Chromium's own rule: in a flat string a second, different switch
    may be a real duplicate OR text inside a positional that the joining
    made to look like a switch, and nothing in the string can tell those
    apart. Refusing costs a loud, fixable launch failure; guessing could
    adopt the wrong browser. Repeats of the SAME value are unambiguous.
    """
    values = _user_data_dir_values_from_command(command)
    if len(set(values)) != 1:
        return None
    return values[0]

def cmdline_exe_candidates(parts):
    """Plausible executable spellings for a /proc cmdline, title or argv.

    True argv: argv[0], exactly. A rewritten title has lost the boundary
    after argv[0], and the executable path may itself contain spaces
    ("/opt/Google Chrome/chrome --..."), so both readings are offered --
    the first whitespace token, and everything before the first switch.
    Callers match these against exact browser names, so an extra
    candidate can only help a real browser be recognised; it cannot turn
    an editor into one unless its path genuinely ends in a browser name.
    Shared with gemini_web's profile-release scan, which had the same
    title blindness (its basename of a whole title named no browser, so
    a still-dying Chrome read as already gone)."""
    parts = list(parts)
    if not parts:
        return []
    if not _is_process_title(parts):
        return [parts[0]]
    title = parts[0].strip()
    head = re.split(r"\s+(?=--)", title, maxsplit=1)[0]
    candidates = [title.split()[0].strip('"'), head.strip('"')]
    return list(dict.fromkeys(c for c in candidates if c))


def _cmdline_user_data_dir(cmdline_parts):
    """The --user-data-dir value from a split command line, or None.
    Matching the exact argument (not a substring of the whole line)
    keeps an unrelated process that merely mentions the path — an
    editor, a log tail — from reading as a browser holding it.

    FIX-065: both spellings (--user-data-dir=<p> and the space form,
    which other launchers do emit even though Chromium's own parser
    wants the single token), and the LAST occurrence wins — Chromium
    switch handling is last-wins in general, so a stale first value
    must not scan as a different profile. (Duplicate-switch precedence
    was not re-verified against a real Chrome in the offline packet;
    last-wins is Chromium's documented general rule and is named in
    the live checks owed.)"""
    value = None
    parts = list(cmdline_parts)
    if _is_process_title(parts):
        # Rewritten Chrome title (see the parser block above): no element
        # boundaries survive, so the flat parser -- with its refuse-on-
        # differing-duplicates rule -- is the only honest reading.
        return _user_data_dir_from_command(parts[0])
    for i, part in enumerate(parts):
        if part.startswith("--user-data-dir="):
            value = part.split("=", 1)[1]
        elif part == "--user-data-dir" and i + 1 < len(parts):
            value = parts[i + 1]
    return value or None


def profile_holder_scan(profile_dir, proc_root="/proc", exclude_pids=()):
    """Tri-state orphan scan: {"checked", "holders", "detail"}.

    FIX-065: without /proc (the Windows fleet) the old scan returned
    [] — indistinguishable from "checked, free". `checked` False says
    plainly that nothing was verified and Chromium's singleton check
    is the only backstop; callers that report state must not dress
    that up as free. Refusing every Windows launch instead would break
    the fleet GUIs for a backstop Chromium itself provides, so the
    launch path proceeds — labelled, not silent.
    """
    target = _normalized(profile_dir)
    excluded = set(exclude_pids or ()) | {os.getpid()}
    holders = []
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return {"checked": False, "holders": [],
                "detail": f"no {proc_root} on this platform; profile "
                          f"holders were NOT checked (Chromium's "
                          f"singleton check is the backstop)"}
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        if pid in excluded:
            continue
        try:
            with open(os.path.join(proc_root, entry, "cmdline"), "rb") as fh:
                raw = fh.read()
        except OSError:
            continue  # died mid-scan, or not ours to read — not evidence
        parts = [p.decode("utf-8", "replace") for p in raw.split(b"\0") if p]
        if not parts or not any(_is_browser_exe(c)
                                for c in cmdline_exe_candidates(parts)):
            continue
        if _is_process_title(parts):
            # Chrome's rewritten title (Dec 17, 2026): the same blindness
            # that refused the Mint CDP seat also hid orphans here -- the
            # whole title is parts[0], so neither the exe name, --type=,
            # nor --user-data-dir ever matched, and a live holder read as
            # a free profile. Switches must still start a token.
            if re.search(r"(?:^|\s)--type=", parts[0]):
                continue
            # Every value, not the single-value reading: ambiguity points
            # the other way in this scan. The CDP guard refuses differing
            # duplicates because adopting on a guess is the danger; here
            # LAUNCHING on a guess is, so a browser that may be holding
            # this profile counts as holding it.
            data_dirs = _user_data_dir_values_from_command(parts[0])
        else:
            if any(part.startswith("--type=") for part in parts):
                # Renderer/GPU/zygote children carry the profile too, but
                # the holder is the main process; counting children
                # inflated seat_busy with PIDs nobody should reap alone.
                continue
            one = _cmdline_user_data_dir(parts)
            data_dirs = [one] if one else []
        held = False
        for data_dir in data_dirs:
            if not os.path.isabs(os.path.expanduser(data_dir)):
                # A relative --user-data-dir is relative to the PROCESS's
                # cwd, never the scanner's (FIX-065). Unreadable cwd means
                # the location cannot be proven either way — not evidence.
                try:
                    cwd = os.readlink(os.path.join(proc_root, entry, "cwd"))
                except OSError:
                    continue
                data_dir = os.path.join(cwd, data_dir)
            if _normalized(data_dir) == target:
                held = True
                break
        if not held:
            continue
        holders.append({"pid": pid, "cmdline": " ".join(parts)[:300]})
    return {"checked": True, "holders": holders,
            "detail": f"{len(holders)} holder(s) found" if holders
                      else "checked; no browser holds the profile"}


def find_profile_browser_processes(profile_dir, proc_root="/proc", exclude_pids=()):
    """Live browser processes holding `profile_dir`, as a list of
    {"pid": int, "cmdline": str}. Only main browser processes (exact
    exe name, no --type=) whose --user-data-dir resolves — symlinks
    included — to the profile count. On a platform without /proc this
    returns [] and proves nothing; profile_holder_scan() is the
    tri-state form that says so."""
    return profile_holder_scan(profile_dir, proc_root=proc_root,
                               exclude_pids=exclude_pids)["holders"]


def assert_profile_free(profile_dir, proc_root="/proc", log=None):
    """Raise ProfileInUseError when a live browser already holds the
    profile. Called on the launch path AFTER assert_dedicated_profile
    has validated the directory and BEFORE any browser is started —
    the pre-launch counterpart to the seat lock, covering the one
    holder the lock cannot see (a browser whose driver is gone).
    An uncheckable platform is logged as unchecked (when a log is
    given), never reported as free."""
    scan = profile_holder_scan(profile_dir, proc_root=proc_root)
    if scan["holders"]:
        raise ProfileInUseError(profile_dir, scan["holders"])
    if not scan["checked"] and log is not None:
        log(f"profile guard: {scan['detail']} ({profile_dir})")
    return profile_dir
