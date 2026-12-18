"""Per-seat OS file locks — the FIX-010 interlock (Dec 15, 2026).

Why this module exists: two drivers using the panel at once (two
consults, a consult and a judge ask, a consult and a heartbeat
recheck) drove the same browser seats concurrently and corrupted
each other's rounds — shared browser profiles, "profile is already
in use" launch failures, asks landing in each other's conversations.
Nothing in the panel serialized seat use, because a single driver
was the only shape ever considered. The settled design (research
rounds 1-8, DeepSeek round 6 + panel refinements):

* One OS file lock per seat (fcntl.flock on POSIX, msvcrt.locking
  on Windows), held for the WHOLE ask — including browser-context
  shutdown — so a seat is never handed over mid-teardown.
* Non-blocking by default: contention returns an explicit seat_busy
  outcome carrying the holder's metadata, counted separately from
  answer failures. An optional wait_timeout polls instead of
  failing fast; callers that wait must still acquire in the fixed
  order below.
* Multi-seat consults acquire ALL their seat locks up front, in a
  fixed (sorted) order, or do not run — partial acquisition in
  caller order is how two consults deadlock each other.
* Holder metadata (PID, consult id, seat, timestamp) is written
  ONLY AFTER the lock is acquired, never by opening the file first:
  a contender that truncated the file on open would wipe the active
  holder's metadata before failing to acquire (Neon's catch). The
  metadata lives in a SIDECAR file (<seat>.lock.meta.json), not in
  the lock file itself: Windows byte-range locks (msvcrt.locking)
  are MANDATORY, so a contender cannot even READ the locked bytes
  of the lock file — measured on Samuel's PC (Dec 15, 2026), where
  in-file metadata made every holder record unreadable and the
  seat_busy reports came back empty. The lock file is a pure lock;
  the sidecar is written atomically (temp + os.replace) once the
  lock is held and removed on release.
* The lock file lives OUTSIDE the browser profile: a profile
  directory is the browser's own territory, and Chromium's
  singleton machinery must never be mistaken for this lock or vice
  versa. FIX-072 (Dec 17, 2026): WHERE outside matters as much as
  the lock itself. This bullet used to say "a locks/ directory
  beside the state file", but the state file was the movable part —
  the panel derived the lock directory from PANEL_LIVENESS_FILE /
  PANEL_LOG_FILE / the temp dir, so two drivers differing only in a
  DIAGNOSTIC env var both held "chatgpt" at once, and the default
  was a generic /tmp/locks that a temp cleaner is licensed to
  delete (unlinking a held lock file lets a second driver flock a
  fresh inode). The panel now anchors the base to a fixed per-user
  state directory (see _operator_state_dir there) that no log,
  liveness, or temp setting can move; this module keeps the locks/
  directory private (0700 where modes mean anything) and re-checks
  after flock that the path still names the inode it locked.
* The lock is taken on EVERY path that touches a seat — launch and
  browser-attach alike — because Chromium's singleton lock only
  fires on launch; an attach path without the application lock is
  an unlocked door. Callers therefore take the lock at the panel
  layer, which every route passes through, rather than inside any
  one engine's launch code. FIX-072 made that claim true: status
  and login used to bypass it, and status is NOT read-only (it
  spawns clients, can drop a concurrent ask's client on error, can
  open a login window or run a re-login fallback), so panel_status
  now try-locks each seat (busy = holder + history, no probe) and
  login takes the lock outright.
* flock/locking release when a process dies, but an orphaned
  Chromium can still hold the profile afterwards — lock release is
  not proof the profile is free. The engines' own startup checks
  own that problem (profile_guard); this module owns exclusion
  between live drivers.

Failure taxonomy (FIX-010, recorded on results as `failure`):
seat_busy (contention — never an answer failure), seat_infra_error
(the seat's machinery failed), seat_ui_stub (FIX-011),
seat_error_boilerplate (FIX-003), seat_no_answer, seat_refusal, plus
the Perplexity delivery families admitted Dec 17, 2026 (below).
"""

import errno
import json
import math
import os
import sys
import time

try:
    import fcntl
except ImportError:  # Windows — msvcrt is imported lazily at use
    fcntl = None


# The settled failure taxonomy (DeepSeek round 6, adopted verbatim),
# named here as a code-level contract: results carry exactly one of
# these values in their `failure` field, and the offline suite pins
# the set — a new value is a deliberate design change, never a typo
# that silently splits a counter. seat_busy is contention (the seat
# was never asked); the rest are answer-path outcomes.
#
# Extended deliberately Dec 17, 2026 (FIX-055 remainder, Samuel's
# approved recommendations): the Perplexity delivery layer had long
# recorded false_missing_payload / missing_payload_claim_unverified /
# access_blocked / signed_in_wall_conflict / delivery_error, none of
# them in this tuple, so the "exactly one of these" contract was false
# and counters keyed to it silently missed real failures. Extending,
# not mapping: mapping onto seat_infra_error would have destroyed the
# distinction the delivery records exist to keep (a verified-delivery
# false claim is not machinery failure), and every value below is a
# proven, produced outcome -- no speculative members.
FAILURE_TAXONOMY = (
    "seat_busy",
    "seat_infra_error",
    "seat_ui_stub",
    "seat_error_boilerplate",
    "seat_no_answer",
    "seat_refusal",
    "false_missing_payload",
    "missing_payload_claim_unverified",
    "access_blocked",
    "signed_in_wall_conflict",
    "delivery_error",
)


class SeatBusy(Exception):
    """Raised when a seat lock is held by another live driver.

    Carries the holder metadata read from the lock file (whatever
    was there — possibly empty when the holder is between acquiring
    and writing its metadata, which is exactly why the metadata is
    advisory and the LOCK, not the file content, is the truth)."""

    def __init__(self, seat, holder=None):
        super().__init__(f"seat {seat!r} is busy")
        self.seat = seat
        self.holder = holder or {}


def _lock_dir(base_dir):
    path = os.path.join(base_dir, "locks")
    # FIX-072: the base is created with default modes first, on
    # purpose — makedirs applies one mode to every directory it
    # creates, and tightening ~/.local itself to 0700 as a side
    # effect of a first lock would be a surprise this module has no
    # business springing. The locks/ leaf alone is private: another
    # local user must not be able to pre-create, hold, or unlink a
    # seat's lock file (the old shared-/tmp default allowed all
    # three). Mode is a no-op on Windows, where the per-user
    # LOCALAPPDATA ACLs already do this job; an EXISTING directory
    # is not re-chmodded, because silently rewriting permissions a
    # owner may have set deliberately is not this module's call.
    os.makedirs(base_dir, exist_ok=True)
    os.makedirs(path, mode=0o700, exist_ok=True)
    return path


# The POSIX errnos that genuinely mean "another descriptor holds this
# lock": flock(LOCK_NB) reports EWOULDBLOCK (== EAGAIN on Linux), and
# some POSIX/NFS implementations report EACCES for the same condition.
# Anything else — ENOLCK (lock table full), EOPNOTSUPP (filesystem
# cannot lock), EBADF — is broken machinery, not contention.
_CONTENTION_ERRNOS = frozenset(
    e for e in (getattr(errno, "EAGAIN", None),
                getattr(errno, "EWOULDBLOCK", None),
                getattr(errno, "EACCES", None)) if e is not None
)


def _try_lock(fd):
    """One non-blocking lock attempt on an open file descriptor.
    Returns True when acquired, False on genuine contention. flock
    on POSIX; msvcrt.locking on Windows (LK_NBLCK). Both are
    released by closing the fd or by process death — the property
    the orphan rules rely on.

    FIX-045 (Dec 17, 2026): on POSIX only the contention errnos
    above return False. Treating EVERY OSError as contention (the
    old code) made broken machinery masquerade as seat_busy
    forever — a filesystem that cannot flock, or a full lock
    table, would report "another driver holds it" on every ask,
    with an empty holder, and nobody would ever look at the real
    cause. Those errors now propagate loud, where the caller can
    see and log them. (A plain permission failure normally
    surfaces even earlier, at os.open in acquire(), which has
    always raised.)

    Windows deliberately keeps all-OSError-is-contention: CPython
    documents msvcrt.locking failure only as "OSError", with no
    stable errno contract across Windows builds, so errno-matching
    there could misclassify REAL contention as a crash and take
    down every busy-seat report on Samuel's PCs. Fail-closed
    (busy) beats fail-loud when the signal cannot be told apart."""
    if fcntl is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError as exc:
            if exc.errno in _CONTENTION_ERRNOS:
                return False
            raise
    import msvcrt as _msvcrt
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        _msvcrt.locking(fd, _msvcrt.LK_NBLCK, 1)
        return True
    except OSError:
        return False


def _unlock(fd):
    if fcntl is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
    else:
        import msvcrt as _msvcrt
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            _msvcrt.locking(fd, _msvcrt.LK_UNLCK, 1)
        except OSError:
            pass


def _read_holder(lock_path):
    """Best-effort holder metadata for a busy report, read from the
    lock's SIDECAR file (see the module docstring for why the
    metadata cannot live in the lock file on Windows). The sidecar
    may be missing (holder between acquire and metadata write, or
    a dead holder whose sidecar was cleaned) or stale (a crashed
    holder — in which case the lock itself is already free and the
    caller will acquire on its next attempt). Never raises: a busy
    report with partial holder info beats an exception in the
    contention path.

    FIX-045 (Dec 17, 2026) — the return type is a safety contract,
    not a convenience: this returns a dict, ALWAYS. The Panel
    distinguishes "another driver holds it" from "this Panel
    already holds it" by `holder is not None`, so a sidecar whose
    JSON is `null` (corruption, a manual edit, a torn external
    write) used to come back as None and be read as "already mine,
    proceed" — the interlock failing OPEN while another driver
    genuinely held the seat, proven in the Dec 17 heartbeat. A
    list/string/number sidecar was nearly as bad (holder.get()
    crashes downstream). Anything that is not a JSON object is
    therefore "holder unknown" ({}), which every caller already
    treats as busy: metadata may be lost, exclusion may not."""
    try:
        with open(lock_path + ".meta.json", "r", encoding="utf-8") as fh:
            # FIX-052: bounded read. A real record is ~120 bytes; a
            # 2 MB junk sidecar used to be read whole and carried into
            # a 2,000,065-character seat_busy error. Oversize is just
            # another corruption shape: the truncated text will not
            # parse as the object it claims to be (or the explicit
            # check below refuses it), and {} = busy, holder unknown.
            text = fh.read(8192).strip()
            if len(text) >= 8192:
                return {}
        parsed = json.loads(text) if text else {}
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


# Windows reserved device names (FIX-072): reserved with any
# extension, so "CON" would make CON.lock a console, not a file.
_WINDOWS_RESERVED = frozenset(
    ["CON", "PRN", "AUX", "NUL"]
    + [f"COM{n}" for n in range(1, 10)]
    + [f"LPT{n}" for n in range(1, 10)]
)


def _coerce_consult_id(consult_id):
    """A consult id safe to put in the metadata sidecar (FIX-072).

    The id is DIAGNOSTIC — it names the holder in a busy report and
    nothing keys on it — so it must never be able to cost the seat.
    It could, twice over: a non-JSON id (a set, an object) raised
    TypeError out of _write_metadata AFTER the flock, before the
    Panel registered the lock, leaving the seat busy until process
    death with close() unable to free it; and a 9,000-character id
    pushed the sidecar past _read_holder's bounded 8,192-byte read,
    so the holder read as {} forever. Coercing at construction —
    before any file is touched — fixes both at the one door every
    caller passes: None stays None, anything else becomes its str(),
    truncated far above any real id and far below the read bound.
    Even str() can raise on a hostile object; that, too, is only a
    diagnostic loss, never a lock loss."""
    if consult_id is None:
        return None
    try:
        return str(consult_id)[:200]
    except Exception:
        return "<unprintable consult_id>"


class SeatLock:
    """One seat's lock, as a context manager. Acquire with
    SeatLock(...).acquire() or `with SeatLock(...) as lock:` — the
    context form raises SeatBusy on contention; acquire() returns
    False instead when the caller prefers to handle it inline."""

    def __init__(self, base_dir, seat, consult_id=None, wait_timeout_s=0.0):
        # FIX-052: the seat name becomes a file name, so it must BE a
        # file name. panel_consult no longer locks unknown ids, but
        # the guard belongs here as well as there — this module is the
        # one joining the path, and "../escape" proved a lock file
        # could be created outside locks/. Lock keys are still the
        # panel's to invent (no name LIST is enforced), paths are not.
        # FIX-072 extends "be a file name" to Windows, where this
        # fleet actually runs: reserved device names (CON, COM1 — a
        # ".lock" suffix does not unreserve them), the ADS colon and
        # friends (<>:"|?*), control characters, and leading/trailing
        # spaces or trailing dots, which Windows strips — so
        # "chatgpt " and "chatgpt" would be two keys here and ONE
        # file there, an interlock quietly merging seats. Length is
        # bounded well above every real key and well below any
        # filesystem's component limit. Production keys are fixed
        # and short; this guards embedders and future keys.
        if (not isinstance(seat, str) or not seat or seat in (".", "..")
                or "/" in seat or "\\" in seat or "\x00" in seat
                or seat != seat.strip() or seat.endswith(".")
                or len(seat) > 100
                or any(c in seat for c in '<>:"|?*')
                or any(ord(c) < 32 for c in seat)
                or seat.split(".")[0].upper() in _WINDOWS_RESERVED):
            raise ValueError(f"seat lock name is not a plain file name: {seat!r}")
        self.seat = seat
        self.consult_id = _coerce_consult_id(consult_id)
        # FIX-072: inf used to mean "wait forever" and NaN silently
        # meant 0 — neither is a timeout anyone wrote on purpose, and
        # a lock wait that never ends is a wedged driver, not patience.
        # Refuse both loud; a negative still clamps to non-blocking,
        # which is the only sane reading of it.
        wait = float(wait_timeout_s or 0.0)
        if not math.isfinite(wait):
            raise ValueError(f"wait_timeout_s must be finite, got {wait_timeout_s!r}")
        self.wait_timeout_s = max(0.0, wait)
        self.lock_path = os.path.join(_lock_dir(base_dir), f"{seat}.lock")
        self.meta_path = self.lock_path + ".meta.json"
        self._fd = None

    def acquire(self):
        """Take the lock, waiting up to wait_timeout_s when set.
        Returns True on success, False on contention. The metadata
        write happens strictly after acquisition (see the module
        docstring): the file is opened WITHOUT truncation, the lock
        is taken on the descriptor, and only then is the content
        replaced — a contender can never erase the holder's record,
        and this process never erases its own before it holds."""
        if self._fd is not None:
            return True
        # FIX-072: monotonic, not wall clock — an NTP step or a
        # hand-set clock must not stretch a bounded wait into an
        # unbounded one (or cut it short and report a busy seat that
        # was about to free).
        deadline = time.monotonic() + self.wait_timeout_s
        stale_retries = 0
        while True:
            fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o644)
            try:
                acquired = _try_lock(fd)
            except BaseException:
                # FIX-045: _try_lock now lets broken-machinery errors
                # propagate instead of calling them contention. The
                # descriptor opened just above must not leak on that
                # path — a long-lived MCP server hitting ENOLCK on
                # every ask would otherwise also exhaust its fd table.
                os.close(fd)
                raise
            if acquired and not self._path_still_names(fd):
                # FIX-072: we flocked an inode the path no longer
                # names — the file was unlinked or replaced between
                # open and flock, so this "lock" excludes nobody: the
                # next driver creates/opens the path's real inode and
                # flocks it freely. Granting the seat on it would be
                # the interlock failing open, so drop it and retry on
                # the path as it now stands. Bounded, because a path
                # being unlinked in a tight loop is broken machinery
                # (or an adversary), and that should surface loud —
                # never as seat_busy, and never as a grant. Honest
                # limit: no check here can stop a same-user process
                # unlinking the file AFTER a clean acquisition; the
                # real defence against the proven cause is the lock
                # no longer living in a temp dir a cleaner may sweep
                # (see the module docstring).
                os.close(fd)
                stale_retries += 1
                if stale_retries > 10:
                    raise OSError(
                        errno.ESTALE,
                        f"lock file {self.lock_path} kept being replaced "
                        "under acquisition; refusing to grant a seat on "
                        "an inode the path does not name")
                continue
            if acquired:
                self._fd = fd
                self._write_metadata()
                return True
            os.close(fd)
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.25)

    def _path_still_names(self, fd):
        """True when lock_path still names the inode `fd` has open
        (FIX-072, see acquire). A missing path is a plain No. When
        the platform reports no usable inode (st_ino 0 — some
        Windows filesystems), identity cannot be told apart this
        way; Windows byte-range locks also keep a locked file from
        being casually unlinked, so the check stands down there
        rather than refusing every seat on Samuel's PCs."""
        try:
            on_disk = os.stat(self.lock_path)
        except OSError:
            return False
        held = os.fstat(fd)
        if not held.st_ino or not on_disk.st_ino:
            return True
        return (held.st_dev, held.st_ino) == (on_disk.st_dev, on_disk.st_ino)

    def _write_metadata(self):
        """Record who holds the lock, for seat_busy reports. Called
        ONLY after acquisition, and written to the sidecar via a
        temp file + os.replace so a reader never sees a torn write
        and a contender (which never writes at all) cannot destroy
        the record — the ordering Neon's catch protects, preserved
        across the sidecar move."""
        meta = {
            "pid": os.getpid(),
            "consult_id": self.consult_id,
            "seat": self.seat,
            "acquired_at": time.time(),
        }
        try:
            tmp_path = f"{self.meta_path}.tmp-{os.getpid()}"
            with open(tmp_path, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(meta) + "\n")
            os.replace(tmp_path, self.meta_path)
        except Exception:
            # Metadata is diagnostic; the lock itself is the truth.
            # A failed metadata write must not cost us the lock.
            # FIX-072: Exception, not OSError — the proven failure
            # was json.dumps raising TypeError on a non-string
            # consult_id, AFTER the flock, which wedged the seat for
            # the process life. _coerce_consult_id now stops that
            # shape at construction; this is the belt to its braces,
            # so no future metadata field can re-open the hole.
            pass

    def release(self):
        if self._fd is not None:
            # FIX-045 (Dec 17, 2026) — ORDER: remove the sidecar
            # BEFORE unlocking. The old order (unlock, then unlink)
            # had a real if tiny race: a waiting driver could
            # acquire the freed lock and write ITS metadata in the
            # gap, and this releaser would then delete the new
            # holder's record — every later busy report naming
            # nobody, and diagnostics chasing a ghost. While the
            # lock is still held here, no legitimate holder can
            # have written the sidecar, so unlinking first can only
            # remove our own record; the worst case is a contender
            # in that instant seeing "holder unknown" ({}), which
            # is busy, never a grant. A failed unlink must not
            # block the unlock itself: exclusion first, tidiness
            # second (a stale sidecar is overwritten by the next
            # holder and read as advisory only).
            try:
                os.unlink(self.meta_path)
            except OSError:
                pass
            try:
                _unlock(self._fd)
            finally:
                os.close(self._fd)
                self._fd = None

    def __enter__(self):
        if not self.acquire():
            raise SeatBusy(self.seat, _read_holder(self.lock_path))
        return self

    def __exit__(self, *exc):
        self.release()
        return False


def acquire_all(base_dir, seats, consult_id=None, wait_timeout_s=0.0):
    """Acquire every seat's lock, in a FIXED (sorted) order, or none
    of them. Returns (locks, busy_seat, holder): on success locks is
    the list of held SeatLock objects and busy_seat is None; on
    contention every lock taken so far is released, locks is None,
    and busy_seat/holder name the seat that refused. The fixed order
    is the deadlock rule: two consults asking for overlapping seat
    sets in different caller orders can each hold one lock and wait
    on the other forever; sorted order makes that cycle impossible.
    The wait_timeout applies per seat but the all-or-nothing rule
    does not bend: a consult that cannot have all its seats does
    not run partially."""
    # FIX-072: a bare string is one seat misspelled as an iterable —
    # acquire_all(d, "ab") used to lock "a" and "b" and report
    # success. Refuse it loud rather than guessing the caller meant
    # ["ab"]: at the library layer a wrong shape is a bug to see.
    if isinstance(seats, (str, bytes)):
        raise ValueError(f"seats must be an iterable of seat names, not {seats!r}")
    ordered = sorted(set(seats))
    held = []
    try:
        for seat in ordered:
            lock = SeatLock(base_dir, seat, consult_id=consult_id,
                            wait_timeout_s=wait_timeout_s)
            if not lock.acquire():
                holder = _read_holder(lock.lock_path)
                for taken in held:
                    taken.release()
                return None, seat, holder
            held.append(lock)
    except BaseException:
        # FIX-052: all-or-nothing covers ERRORS, not only contention.
        # Since FIX-045 a machinery failure (ENOLCK, EOPNOTSUPP)
        # raises out of acquire() instead of masquerading as busy,
        # and this loop had no cleanup for that path: the seats taken
        # before the error stayed locked by a caller that had already
        # failed, until process death. Release, then let the error
        # stay loud.
        for taken in held:
            taken.release()
        raise
    return held, None, None


def release_all(locks):
    """Release every lock, even when one release raises (FIX-072).

    The old loop stopped at the first raising release, leaving the
    later seats held by a caller that believed it had let go of
    everything. Exclusion first: all of them are attempted, and the
    first error is re-raised afterwards so the failure stays loud
    instead of being swallowed by the cleanup that survived it."""
    first_error = None
    for lock in locks or []:
        try:
            lock.release()
        except BaseException as exc:  # keep releasing the rest
            if first_error is None:
                first_error = exc
    if first_error is not None:
        raise first_error
