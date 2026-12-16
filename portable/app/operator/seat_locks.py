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
* The lock file lives OUTSIDE the browser profile (a locks/
  directory beside the state file): a profile directory is the
  browser's own territory, and Chromium's singleton machinery must
  never be mistaken for this lock or vice versa.
* The lock is taken on EVERY path that touches a seat — launch and
  browser-attach alike — because Chromium's singleton lock only
  fires on launch; an attach path without the application lock is
  an unlocked door. Callers therefore take the lock at the panel
  layer (ask_seat / panel_consult), which every route passes
  through, rather than inside any one engine's launch code.
* flock/locking release when a process dies, but an orphaned
  Chromium can still hold the profile afterwards — lock release is
  not proof the profile is free. The engines' own startup checks
  own that problem (profile_guard); this module owns exclusion
  between live drivers.

Failure taxonomy (FIX-010, recorded on results as `failure`):
seat_busy (contention — never an answer failure), seat_infra_error
(the seat's machinery failed), seat_ui_stub (FIX-011),
seat_error_boilerplate (FIX-003), seat_no_answer, seat_refusal.
"""

import json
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
# was never asked); the other five are answer-path outcomes.
FAILURE_TAXONOMY = (
    "seat_busy",
    "seat_infra_error",
    "seat_ui_stub",
    "seat_error_boilerplate",
    "seat_no_answer",
    "seat_refusal",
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
    os.makedirs(path, exist_ok=True)
    return path


def _try_lock(fd):
    """One non-blocking lock attempt on an open file descriptor.
    Returns True when acquired. flock on POSIX; msvcrt.locking on
    Windows (LK_NBLCK). Both are released by closing the fd or by
    process death — the property the orphan rules rely on."""
    if fcntl is not None:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False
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
    contention path."""
    try:
        with open(lock_path + ".meta.json", "r", encoding="utf-8") as fh:
            text = fh.read().strip()
        return json.loads(text) if text else {}
    except Exception:
        return {}


class SeatLock:
    """One seat's lock, as a context manager. Acquire with
    SeatLock(...).acquire() or `with SeatLock(...) as lock:` — the
    context form raises SeatBusy on contention; acquire() returns
    False instead when the caller prefers to handle it inline."""

    def __init__(self, base_dir, seat, consult_id=None, wait_timeout_s=0.0):
        self.seat = seat
        self.consult_id = consult_id
        self.wait_timeout_s = max(0.0, float(wait_timeout_s or 0.0))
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
        deadline = time.time() + self.wait_timeout_s
        while True:
            fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o644)
            if _try_lock(fd):
                self._fd = fd
                self._write_metadata()
                return True
            os.close(fd)
            if time.time() >= deadline:
                return False
            time.sleep(0.25)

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
        except OSError:
            # Metadata is diagnostic; the lock itself is the truth.
            # A failed metadata write must not cost us the lock.
            pass

    def release(self):
        if self._fd is not None:
            try:
                _unlock(self._fd)
            finally:
                os.close(self._fd)
                self._fd = None
                # The sidecar names a LIVE holder; once the lock is
                # released it must not linger as a false record for
                # the next contender's busy report.
                try:
                    os.unlink(self.meta_path)
                except OSError:
                    pass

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
    ordered = sorted(set(seats))
    held = []
    for seat in ordered:
        lock = SeatLock(base_dir, seat, consult_id=consult_id,
                        wait_timeout_s=wait_timeout_s)
        if not lock.acquire():
            holder = _read_holder(lock.lock_path)
            for taken in held:
                taken.release()
            return None, seat, holder
        held.append(lock)
    return held, None, None


def release_all(locks):
    for lock in locks or []:
        lock.release()
