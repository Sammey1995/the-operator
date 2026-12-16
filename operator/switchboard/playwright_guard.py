"""The one guarded door to Playwright's sync API (FIX-010, Dec 15, 2026).

Why this module exists
----------------------
On Dec 14, 2026, during two parallel panel consults, the gemini-neon
seat died in 0.0 s with Playwright's own text — "It looks like you are
using Playwright Sync API inside the asyncio loop" — and the error was
recorded as a seat answer failure. The panel research (§Package E of
fix-research-open-2026-12-15.md, revised by the Gemini High round)
settled the reachability model as **A ∩ (B1 ∪ B2)** on one OS thread:

- A  — code reaches sync Playwright's start in-process on thread T;
- B1 — an external/framework asyncio loop is running on T; or
- B2 — a PRIOR sync Playwright start on T was never stopped (a
  concurrent second seat, a reconnect without stop, or — the Dec 14
  route, resolved from the surviving panel log — a start LEAKED by a
  failed launch: the first seat's open() started Playwright, its
  launch_persistent_context failed on the shared profile, and no
  finally ever stopped the started instance, so the next seat's
  start on the same thread tripped Playwright's own loop check on
  the leaked instance's internal loop).

Playwright's check works because the sync API runs its own asyncio
loop inside a dispatcher greenlet on the starting thread; that loop
stays "running" on the thread for the instance's whole life, so a
second start sees a running loop where user code never made one.

What this module does
---------------------
1. `start_sync_playwright()` is the ONLY sanctioned way to start the
   sync API in this codebase (a static offline test asserts no raw
   `sync_playwright(` calls and no `playwright.sync_api` imports
   exist outside this module). It checks, in order:
   (a) an instance is already active on THIS thread -> raise
       `SyncPlaywrightAlreadyActiveError` carrying the first
       instance's start stack (B2, wrapper-tracked);
   (b) a running asyncio loop on this thread -> fingerprint the
       loop's tasks: if they are Playwright's own (coroutines from
       the playwright package — the sync dispatcher's task), the
       "loop" is a RAW (unguarded) earlier start ->
       `SyncPlaywrightAlreadyActiveError` (B2, unwrapped);
       otherwise -> `SyncInAsyncContextError` (B1).
   Both errors embed the full raise-time capture (below) in their
   message, so the context survives any logging path — string-only
   logs, truncated frames, re-raises without `from`.
2. `acquire_shared_sync_playwright()` is the ref-counted owner for
   the one legitimate same-thread sharing shape (one thread hosting
   two seats): one real start per thread, leases counted, the real
   stop happens when the count reaches zero. Plain
   `start_sync_playwright()` NEVER shares — a second plain start is
   the B2 error, by design.
3. `assert_not_on_loop_thread()` is the generic half of the check,
   factored out (Grok's point) so the Marionette branch — whose
   failure mode on a loop thread is a silent freeze, not an error —
   calls the same guard.
4. `install_runtime_backstop()` patches the `sync_playwright`
   symbol on the `playwright.sync_api` module in sys.modules, so
   imports that happen after startup — third-party helpers,
   dynamically imported modules — resolve to a guarded factory
   instead of the raw entry point (Kimi's backstop). It is
   installed automatically when this module is imported and
   Playwright is importable; the wrapper's own access to the real
   factory is captured BEFORE the patch, so the guard can never
   recurse into itself. Code that imported the symbol BEFORE the
   patch keeps the original — that residual is documented, and the
   static test keeps every in-tree caller on the wrapper.
5. `LoopStallWatchdog` is the detector for the Marionette freeze
   shape: exception-based capture cannot see a loop thread wedged
   by blocking sync I/O (no exception is ever raised), so the
   watchdog heartbeats the loop and reports a stall with the last
   known activity instead of letting the panel hang silently.

Raise-time capture (computed ONLY on a raise — zero happy-path
cost): full stack from the thread root (`traceback.format_stack()`,
not format_exc — the caller chain ABOVE the guard is the forensic
prize), pid / ppid / sys.argv, thread name + ident + is-main, seat
label and routing mode, the thread-local active-instance fields,
the running loop's type + id, whether that loop fingerprints as a
Playwright instance's own loop, `asyncio.current_task()` wrapped in
try/except (the double-start path's loop is foreign, and a
diagnostic must never raise inside itself), the current task's own
stack, and the loop's task list (qualnames) — the fingerprint that
identifies whose loop it is.
"""

import asyncio
import os
import sys
import threading
import time
import traceback

__all__ = [
    "SyncInAsyncContextError",
    "SyncPlaywrightAlreadyActiveError",
    "assert_not_on_loop_thread",
    "start_sync_playwright",
    "acquire_shared_sync_playwright",
    "thread_active_playwright",
    "install_runtime_backstop",
    "runtime_backstop_installed",
    "LoopStallWatchdog",
]


class SyncInAsyncContextError(RuntimeError):
    """Sync Playwright (or blocking Marionette I/O) was asked to run
    on a thread that already has a running asyncio loop (FIX-010).

    Playwright's sync API refuses that combination with its own bare
    error, which the seat layer then recorded as a seat answer
    failure in the Dec 14, 2026 contention incident. Raising this
    named error BEFORE Playwright is touched lets the seat layer
    classify the outcome as seat_infra_error — the seat's machinery
    was invoked from a context it cannot run in — and the message
    embeds the full raise-time capture so the causal chain is proven
    from the record, not inferred from the error text."""


class SyncPlaywrightAlreadyActiveError(RuntimeError):
    """A second sync Playwright start was attempted on a thread that
    already hosts an active instance (FIX-010, condition B2).

    Distinct from SyncInAsyncContextError on purpose: B1 means the
    CALLER brought a loop; B2 means an earlier start on this thread
    was never stopped — a leak or an uncoordinated second seat — and
    the remedy (find the leak / share via the ref-counted acquire)
    is different. The message embeds the first instance's start
    stack, so the leak names its own origin."""


# ---------------------------------------------------------------------------
# Thread-local active-instance record
# ---------------------------------------------------------------------------
# Playwright's sync API is thread-affine: an instance lives on the OS
# thread (and greenlet) that started it. The guard's bookkeeping is
# therefore thread-local too — a process-wide singleton would forbid
# the legitimate shape (independent instances on independent worker
# threads) that both Gemini seats rejected in the High round.
_tls = threading.local()


def _active_record():
    return getattr(_tls, "active", None)


def thread_active_playwright():
    """A copy of this thread's active-instance record, or None.
    Fields: seat, routing, started_at (wall), start_stack, refcount.
    The Playwright object itself is deliberately NOT in the copy —
    callers inspecting state must not be able to drive (or stop) an
    instance they do not own."""
    rec = _active_record()
    if rec is None:
        return None
    return {k: rec[k] for k in ("seat", "routing", "started_at", "start_stack", "refcount")}


# ---------------------------------------------------------------------------
# Raise-time capture
# ---------------------------------------------------------------------------

def _loop_fingerprint(loop):
    """(task qualnames, is_playwright_loop) for a running loop.

    A loop carrying tasks whose coroutines live in the `playwright`
    package is a Playwright instance's own internal loop, not a
    caller's asyncio loop — the distinction between B2-unwrapped
    and B1. The module test is the principled half (it survives
    internal renames); the qualname markers are the belt to its
    braces — across playwright-python versions the dispatcher task
    has appeared as `Connection.run_as_sync` and as
    `PlaywrightContextManager.__enter__.<locals>.main` (both
    verified against real installs; internal names shift, the
    package does not). Everything here is wrapped: the loop is
    foreign, possibly mid-teardown, and the capture is a diagnostic
    — it must never raise inside itself."""
    try:
        tasks = asyncio.all_tasks(loop)
    except Exception:
        return [], False
    names = []
    is_pw = False
    for task in tasks:
        try:
            coro = task.get_coro()
            name = getattr(coro, "__qualname__", None) or type(coro).__name__
            module = getattr(coro, "__module__", "") or ""
        except Exception:
            continue
        names.append(name)
        if (
            module.startswith("playwright")
            or "run_as_sync" in name
            or "PlaywrightContextManager" in name
        ):
            is_pw = True
    return names, is_pw


def _capture_context(reason, seat, routing):
    """The forensic context block embedded in both guard errors.

    Computed only on a raise. The stack is format_stack() from the
    thread root — NOT format_exc(): the frames ABOVE the guard (the
    entry point: CLI, MCP dispatch, an external driver's coroutine)
    are exactly what the Dec 14 incident record lacked."""
    thread = threading.current_thread()
    lines = [f"[playwright-guard capture: {reason}]"]
    lines.append(f"pid={os.getpid()} ppid={os.getppid()}")
    lines.append(f"argv={sys.argv!r}")
    lines.append(
        f"thread={thread.name!r} ident={thread.ident} "
        f"is_main={thread is threading.main_thread()}"
    )
    lines.append(f"seat={seat!r} routing={routing!r}")
    rec = _active_record()
    if rec is not None:
        lines.append(
            f"active_instance_on_thread=True seat={rec['seat']!r} "
            f"started_at={rec['started_at']:.3f} refcount={rec['refcount']}"
        )
        lines.append("active_instance_start_stack:\n" + rec["start_stack"])
    else:
        lines.append("active_instance_on_thread=False")
    # Loop state: present for B1 and for B2 (Playwright's own loop is
    # a running loop on this thread — that is the whole mechanism),
    # absent only if the raise came from the thread-local check in a
    # context where the loop already wound down.
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is None:
        lines.append("running_loop=None")
    else:
        task_names, is_pw_loop = _loop_fingerprint(loop)
        lines.append(
            f"running_loop={type(loop).__name__} id={id(loop)} "
            f"loop_matches_active_playwright={is_pw_loop}"
        )
        lines.append(f"loop_tasks={task_names!r}")
        # current_task is the highest-signal single field (it names
        # the coroutine driving the loop), but it is wrapped: on the
        # double-start path the loop is Playwright's own, control may
        # sit in a greenlet outside any coroutine step, and the call
        # may legitimately return None or raise.
        try:
            task = asyncio.current_task(loop)
        except Exception:
            task = None
        if task is None:
            lines.append("current_task=None")
        else:
            try:
                coro = task.get_coro()
                qname = getattr(coro, "__qualname__", None) or type(coro).__name__
            except Exception:
                qname = "<unreadable>"
            lines.append(f"current_task={task.get_name()!r} coro={qname}")
            # DeepSeek's addition: the suspended coroutine's own
            # stack preserves the chain format_stack cannot see
            # (frames inside the loop's task, above this thread's
            # current synchronous chain).
            try:
                stack = task.get_stack()
                if stack:
                    lines.append(
                        "current_task_stack:\n"
                        + "".join(traceback.format_list(traceback.extract_stack(stack[-1])))
                    )
            except Exception:
                pass
    lines.append("stack (thread root):\n" + "".join(traceback.format_stack()))
    return "\n".join(lines)


def _raise_for_running_loop(what, seat, routing):
    """Raise the right guard error for a running loop on this thread.
    Fingerprints the loop first: a loop running Playwright's own
    dispatcher task is an earlier UNGUARDED start (B2), not a caller
    loop (B1) — misclassifying it would send the next diagnosis
    hunting for asyncio that does not exist."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return  # no loop after all — the caller proceeds
    _names, is_pw_loop = _loop_fingerprint(loop)
    context = _capture_context("running loop on thread", seat, routing)
    if is_pw_loop:
        raise SyncPlaywrightAlreadyActiveError(
            f"{what}: a sync Playwright instance is already active on this "
            "thread (started outside the guard — its internal loop is the "
            "running loop on this thread); a second start is refused "
            "before Playwright is touched.\n" + context
        )
    raise SyncInAsyncContextError(
        f"{what}: refused on a thread with a running asyncio loop; sync "
        "Playwright and blocking session I/O must run on a plain thread "
        "or via the worker route.\n" + context
    )


def assert_not_on_loop_thread(what, *, seat=None, routing=None):
    """The generic loop check (FIX-010): raise if this thread has a
    running asyncio loop. Shared by the Playwright wrapper and the
    Marionette branch — Marionette's blocking socket I/O cannot
    produce Playwright's error, but on a loop thread it would FREEZE
    the loop silently, so it takes the same refusal, up front."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return
    _raise_for_running_loop(what, seat, routing)


# ---------------------------------------------------------------------------
# The guarded start / ref-counted owner
# ---------------------------------------------------------------------------

_REAL_FACTORY = None  # the genuine playwright.sync_api.sync_playwright


def _real_factory():
    """Resolve (once) the REAL sync_playwright factory.

    Captured before — and independently of — the sys.modules
    backstop patch, so the wrapper can never recurse into its own
    guarded factory. Raises ImportError when Playwright is not
    installed, which callers already surface as `unavailable`."""
    global _REAL_FACTORY
    if _REAL_FACTORY is not None:
        return _REAL_FACTORY
    import playwright.sync_api as sync_api_mod

    sync_playwright = sync_api_mod.sync_playwright
    # If the module attribute is our own guarded factory, the
    # backstop was installed before this resolution (at this
    # module's import, or by a test reset that cleared the cache
    # while the patch — an attribute assignment on a module we do
    # not own — necessarily stayed in place). The installer records
    # the original factory ON THE MODULE it patched (per-module, so
    # a swapped-in module can never lend another module its
    # original); recover it rather than recursing into ourselves.
    # Only a patch applied by someone ELSE, with no recorded
    # original on the module, is a genuine dead end.
    if getattr(sync_playwright, "_playwright_guard_backstop", False):
        original = getattr(sync_api_mod, "_playwright_guard_original", None)
        if original is None:
            raise RuntimeError(
                "playwright_guard: the sync_playwright symbol was "
                "patched by an unknown party before the real factory "
                "could be captured"
            )
        _REAL_FACTORY = original
        return _REAL_FACTORY
    _REAL_FACTORY = sync_playwright
    return _REAL_FACTORY


class PlaywrightLease:
    """One thread's hold on a started sync Playwright instance.

    stop() is idempotent per lease and ref-counted across leases:
    the underlying instance stops only when the LAST lease on the
    thread is released. The thread-local record is cleared in a
    finally — a stop that itself fails must not leave the thread
    believing an instance is active (that false belief is B2 with
    extra steps)."""

    def __init__(self, record):
        self._record = record
        self._released = False

    @property
    def playwright(self):
        return self._record["playwright"]

    def stop(self):
        if self._released:
            return
        self._released = True
        rec = self._record
        rec["refcount"] -= 1
        if rec["refcount"] > 0:
            return
        try:
            rec["playwright"].stop()
        except Exception:
            # Teardown discipline, matching the session's close():
            # stopping must never mask the result that prompted it.
            pass
        finally:
            if _active_record() is rec:
                _tls.active = None

    def __enter__(self):
        return self.playwright

    def __exit__(self, *exc):
        self.stop()
        return False


def _start_fresh(seat, routing):
    """The guarded start itself: checks first, real start second,
    thread-local record last (a start that raises leaves NO record —
    a half-registered instance would poison the thread exactly like
    the Dec 14 leak did)."""
    assert_not_on_loop_thread(
        "start_sync_playwright", seat=seat, routing=routing
    )
    factory = _real_factory()
    pw = factory().start()
    rec = {
        "seat": seat,
        "routing": routing,
        "started_at": time.time(),
        "start_stack": "".join(traceback.format_stack()),
        "refcount": 1,
        "playwright": pw,
    }
    _tls.active = rec
    return PlaywrightLease(rec)


def start_sync_playwright(*, seat=None, routing=None):
    """Start sync Playwright on this thread, guarded. Returns a
    PlaywrightLease (use lease.playwright; call lease.stop(), or use
    the lease as a context manager).

    Raises SyncPlaywrightAlreadyActiveError if an instance is
    already active on this thread (B2 — share explicitly via
    acquire_shared_sync_playwright, or stop the first instance), and
    SyncInAsyncContextError if this thread has a running asyncio
    loop (B1). Raises ImportError if Playwright is not installed."""
    rec = _active_record()
    if rec is not None:
        context = _capture_context("second start on thread", seat, routing)
        raise SyncPlaywrightAlreadyActiveError(
            "start_sync_playwright: a sync Playwright instance is already "
            f"active on this thread (seat={rec['seat']!r}, started "
            f"{time.time() - rec['started_at']:.1f}s ago); a second start "
            "is refused before Playwright is touched. Stop the first "
            "instance, or share it via acquire_shared_sync_playwright.\n"
            + context
        )
    return _start_fresh(seat, routing)


def acquire_shared_sync_playwright(*, seat=None, routing=None):
    """The ref-counted owner: if an instance is already active on
    this thread, return a lease SHARING it (refcount + 1, no second
    start — the one shape Playwright's thread affinity permits for
    two seats on one thread: one start, several persistent contexts
    off it); otherwise start fresh, exactly like
    start_sync_playwright (all checks apply)."""
    rec = _active_record()
    if rec is not None:
        rec["refcount"] += 1
        return PlaywrightLease(rec)
    return _start_fresh(seat, routing)


# ---------------------------------------------------------------------------
# sys.modules runtime backstop (Kimi)
# ---------------------------------------------------------------------------

# The module object the backstop currently patches. Tracked by
# identity, not a bare flag: a test may swap sys.modules wholesale,
# and "installed" must mean "installed on the module a fresh import
# would resolve to" — anything less lies in exactly the cases the
# backstop exists for.
_BACKSTOP_MODULE = None


class _GuardedPlaywrightHandle:
    """What the backstop's start() hands back: proxies the real
    Playwright object, except stop() routes through the lease so the
    guard's thread-local bookkeeping stays truthful. (A raw stop
    behind the guard's back would leave the thread marked active —
    B2 manufactured by the cleanup path itself.)"""

    def __init__(self, lease):
        self._lease = lease

    def __getattr__(self, name):
        return getattr(self._lease.playwright, name)

    def stop(self):
        self._lease.stop()


class _GuardedSyncPlaywrightContextManager:
    """Stands in for Playwright's own context manager behind the
    backstop: start()/__enter__ route through the guarded start;
    __exit__ releases the lease."""

    def __init__(self):
        self._lease = None

    def start(self):
        self._lease = start_sync_playwright(
            seat="external (sys.modules backstop)",
            routing="third-party sync_playwright() call",
        )
        return _GuardedPlaywrightHandle(self._lease)

    def __enter__(self):
        return self.start()

    def __exit__(self, *exc):
        if self._lease is not None:
            self._lease.stop()
            self._lease = None
        return False


def _guarded_factory():
    return _GuardedSyncPlaywrightContextManager()


_guarded_factory._playwright_guard_backstop = True


def install_runtime_backstop():
    """Patch `playwright.sync_api.sync_playwright` in sys.modules so
    every later import of the symbol resolves to the guarded factory.

    Returns True when the patch is in place on the module a fresh
    import would resolve to. Never raises: a machine without
    Playwright (or with an unexpected layout) simply has nothing to
    patch, and the wrapper's own ImportError path still governs real
    starts. Idempotent per module object."""
    global _BACKSTOP_MODULE
    try:
        import playwright.sync_api as sync_api_mod

        if (
            _BACKSTOP_MODULE is sync_api_mod
            and getattr(sync_api_mod, "sync_playwright", None) is _guarded_factory
        ):
            return True
        # Capture the real factory FIRST — after the patch, the
        # module attribute IS the guarded factory, and resolving
        # through it would recurse. (If the attribute is somehow
        # already ours, _real_factory recovers the original from the
        # per-module record the first install left behind.)
        original = _real_factory()
        sync_api_mod._playwright_guard_original = original
        sync_api_mod.sync_playwright = _guarded_factory
        _BACKSTOP_MODULE = sync_api_mod
        return True
    except Exception:
        return False


def runtime_backstop_installed():
    return _BACKSTOP_MODULE is not None


# Installed at import: every process that imports this module (the
# session module does, so every panel / worker / driver process
# does) gets the backstop from its first moment — "driver startup"
# in Kimi's terms. Fully shielded: a Playwright-less environment
# must import this module without error, because the session module
# imports it unconditionally.
try:
    install_runtime_backstop()
except Exception:
    pass


# ---------------------------------------------------------------------------
# Loop-thread stall watchdog (the Marionette freeze detector)
# ---------------------------------------------------------------------------

class LoopStallWatchdog:
    """Heartbeat detector for a loop thread frozen by blocking I/O.

    The Marionette failure mode the guard cannot catch with an
    exception: blocking socket I/O executed ON a loop thread raises
    nothing — the loop simply stops, and every downstream caller
    sees a hang. The guard refuses that call shape up front; this
    watchdog is the net for hosts the guard does not govern (an
    external async driver embedding session code, a future async
    panel host): it heartbeats the loop from a monitor thread and,
    when beats stop for `stall_after_s`, reports the stall with the
    last known activity and the frozen threads' stacks — a timeout
    with evidence, not a silent hang (Kimi).

    Usage: watchdog = LoopStallWatchdog(loop, on_stall=fn);
    watchdog.start(); ...; watchdog.stop(). Stall reports are also
    kept on .stall_reports for inspection/testing."""

    def __init__(self, loop, *, stall_after_s=5.0, poll_s=0.25, on_stall=None):
        self._loop = loop
        self._stall_after_s = float(stall_after_s)
        self._poll_s = float(poll_s)
        self._on_stall = on_stall
        self.stall_reports = []
        self._last_beat = None
        self._beats = 0
        self._stopped = threading.Event()
        self._thread = None
        self._reported = False

    def start(self):
        self._last_beat = time.monotonic()
        self._loop.call_soon_threadsafe(self._beat)
        self._thread = threading.Thread(
            target=self._monitor, name="loop-stall-watchdog", daemon=True
        )
        self._thread.start()
        return self

    def _beat(self):
        # Runs ON the loop: if the loop is frozen, this simply never
        # runs again — which is precisely the signal.
        if self._stopped.is_set():
            return
        self._last_beat = time.monotonic()
        self._beats += 1
        self._loop.call_later(self._poll_s, self._beat)

    def _monitor(self):
        while not self._stopped.wait(self._poll_s):
            if self._last_beat is None:
                continue
            age = time.monotonic() - self._last_beat
            if age > self._stall_after_s and not self._reported:
                self._reported = True
                report = {
                    "loop": repr(self._loop),
                    "loop_id": id(self._loop),
                    "last_beat_age_s": age,
                    "beats": self._beats,
                    "thread_stacks": self._thread_stacks(),
                }
                self.stall_reports.append(report)
                if self._on_stall is not None:
                    try:
                        self._on_stall(report)
                    except Exception:
                        pass  # a broken callback must not kill the watchdog
            elif age <= self._stall_after_s:
                self._reported = False  # recovered — a later stall reports anew

    def _thread_stacks(self):
        """Stacks of every thread except this monitor, capped — the
        frozen loop thread's stack names the blocking call."""
        frames = sys._current_frames()
        parts = []
        total = 0
        for ident, frame in frames.items():
            if threading.current_thread().ident == ident:
                continue
            text = f"--- thread {ident} ---\n" + "".join(
                traceback.format_stack(frame)
            )
            parts.append(text)
            total += len(text)
            if total > 6000:
                parts.append("... (stack capture truncated)")
                break
        return "\n".join(parts)

    def stop(self):
        self._stopped.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None


# ---------------------------------------------------------------------------
# Test support
# ---------------------------------------------------------------------------

def _reset_for_tests():
    """Clear the cached real factory, the backstop bookkeeping, and
    this thread's active record. Exists so the offline suite can
    point the guard at a fake Playwright and restore state
    afterwards; production code never calls it.

    Note what this cannot do: a backstop patch already applied to a
    real playwright.sync_api module STAYS applied (it is an
    attribute on a module this code does not own). That is safe by
    design — _real_factory recovers the original factory from the
    per-module record the installer left behind — and it is the
    truthful state of affairs: the backstop is a process-lifetime
    installation, not a toggle."""
    global _REAL_FACTORY, _BACKSTOP_MODULE
    _REAL_FACTORY = None
    _BACKSTOP_MODULE = None
    _tls.active = None
