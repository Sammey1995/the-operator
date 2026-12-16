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
There is no code path in the panel that launches a browser without a
validated dedicated profile: the Gemini session asserts on
construction, and every resolution of a config value goes through
resolve_dedicated_profile().

The vendored ChatGPT server cannot import this module (it is a
standalone install), so it carries a self-contained copy of the same
rule in its browser_controller.py — the two implementations are kept
semantically identical on purpose.
"""

import os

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


def default_profile_dirs():
    """Known browser DEFAULT user-data locations, per platform family.

    These are the directories Chrome/Chromium use when launched with
    no --user-data-dir at all, i.e. the owner's main profile. The list
    is deliberately cross-platform (not just the host's own entries):
    panel config files are shared verbatim across machines and users,
    so a path that is a default location on ANY supported platform is
    refused everywhere rather than only where it happens to be local.
    """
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
    """One canonical form for comparison: expanded, absolute, and with
    case folded on case-insensitive filesystems (Windows/macOS), so a
    differently-spelled spelling of the same default dir cannot slip
    past the guard."""
    expanded = os.path.expandvars(os.path.expanduser(str(path)))
    return os.path.normcase(os.path.abspath(expanded))


def is_default_profile_dir(path):
    """True when `path` is a browser default-profile location or sits
    inside one (e.g. the "Default" profile folder within a default
    user-data dir is still the owner's main profile tree)."""
    if not path:
        return False
    target = _normalized(path)
    for default in default_profile_dirs():
        base = _normalized(default)
        if target == base or target.startswith(base + os.sep):
            return True
    return False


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
            "main default profile location — panel seats always run on "
            "their own dedicated profile (Samuel's rule, Dec 6 2026)"
        )
    return os.path.abspath(expanded)


def resolve_dedicated_profile(configured=None, *, panel_root=None, existing_candidates=()):
    """Resolve the dedicated profile dir for one panel seat, following
    Samuel's order, and return its absolute path (created if needed).

    - `configured` (the seat's configured profile_dir) is the profile
      the panel designated for that seat: it is validated (a default
      location raises) and used, created if the panel has not made it
      yet — creating it at the configured dedicated path is the panel
      making its own profile, never touching the browser's.
    - With nothing configured, an existing panel-made profile wins:
      `existing_candidates` first (seat-specific locations the caller
      knows), then a previously created "muse" profile in the panel
      area.
    - When nothing exists yet, the "muse" profile is created inside
      the panel's own area and used.
    """
    if configured and str(configured).strip():
        path = assert_dedicated_profile(configured)
        os.makedirs(path, exist_ok=True)
        return path
    root = panel_root or panel_area()
    for candidate in existing_candidates:
        if candidate and os.path.isdir(os.path.expanduser(str(candidate))):
            return assert_dedicated_profile(candidate)
    created = os.path.join(root, CREATED_PROFILE_NAME)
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


_BROWSER_PROCESS_NAMES = ("chrom", "chrome", "brave", "edge", "msedge")


def _cmdline_user_data_dir(cmdline_parts):
    """The --user-data-dir value from a split command line, or None.
    Chromium is always launched with the profile spelled this way;
    matching the exact argument (not a substring of the whole line)
    keeps an unrelated process that merely mentions the path — an
    editor, a log tail — from reading as a browser holding it."""
    for part in cmdline_parts:
        if part.startswith("--user-data-dir="):
            return part.split("=", 1)[1]
    return None


def find_profile_browser_processes(profile_dir, proc_root="/proc", exclude_pids=()):
    """Live browser processes holding `profile_dir`, as a list of
    {"pid": int, "cmdline": str}. POSIX /proc scan; on a platform
    without /proc this returns [] — no evidence either way, and the
    launch itself (Chromium's singleton check) remains the backstop
    there. Only processes whose executable name looks like a browser
    AND whose --user-data-dir normalizes to the profile count: both
    conditions, so the scan cannot mistake a text process for a
    browser or a different profile's browser for this seat's."""
    target = _normalized(profile_dir)
    excluded = set(exclude_pids or ()) | {os.getpid()}
    holders = []
    try:
        entries = os.listdir(proc_root)
    except OSError:
        return holders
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
        if not parts:
            continue
        exe = os.path.basename(parts[0]).lower()
        if not any(name in exe for name in _BROWSER_PROCESS_NAMES):
            continue
        data_dir = _cmdline_user_data_dir(parts)
        if data_dir is None or _normalized(data_dir) != target:
            continue
        holders.append({"pid": pid, "cmdline": " ".join(parts)[:300]})
    return holders


def assert_profile_free(profile_dir, proc_root="/proc"):
    """Raise ProfileInUseError when a live browser already holds the
    profile. Called on the launch path AFTER assert_dedicated_profile
    has validated the directory and BEFORE any browser is started —
    the pre-launch counterpart to the seat lock, covering the one
    holder the lock cannot see (a browser whose driver is gone)."""
    holders = find_profile_browser_processes(profile_dir, proc_root=proc_root)
    if holders:
        raise ProfileInUseError(profile_dir, holders)
    return profile_dir
