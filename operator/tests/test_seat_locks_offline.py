#!/usr/bin/env python3
"""Offline tests for the FIX-010 per-seat OS file locks
(operator/seat_locks.py, Dec 15, 2026).

The interlock's safety properties are ordering properties, so the
tests pin the ORDER, not just the outcomes:

* holder metadata is written ONLY AFTER acquisition — a contender
  that fails to acquire must leave the holder's metadata byte-for-
  byte intact (Neon's catch: truncate-on-open before flock would
  let a loser erase the winner's record);
* multi-seat acquisition is all-or-nothing in a FIXED (sorted)
  order — a consult that cannot have every seat releases what it
  took and reports the contended seat, never runs partially locked;
* contention is reported as seat_busy (an explicit outcome with the
  holder's metadata), never as an answer failure;
* the failure taxonomy carries exactly the six settled values.

Two processes are used for the cross-process cases (flock semantics
are per open-file-description, and a same-process second descriptor
already refuses — but the real contention the fix exists for is a
second DRIVER, i.e. a second process).

Run:  python3 operator/tests/test_seat_locks_offline.py
"""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
# Pin the STDLIB `operator` module before REPO goes on the path (same
# discipline as the other suites): REPO contains the operator/
# package folder, which would otherwise shadow it.
import operator as _stdlib_operator  # noqa: F401, E402

sys.path.insert(0, REPO)
sys.path.insert(0, HERE)

import the_operator  # noqa: F401, E402  (shim: registers the operator/ package)
from the_operator import seat_locks  # noqa: E402


def _hold_in_child(base_dir, seat, hold_s, consult_id):
    """Child-process entry point: acquire the seat lock, print the
    holder metadata it wrote, hold, release. Run as a fresh python
    process so the flock is genuinely cross-process."""
    code = (
        # The stdlib `operator` (and its early dependents) must be
        # imported and cached BEFORE the repo root goes on sys.path:
        # the repo's operator/ package would otherwise shadow the
        # stdlib module for the import machinery itself (seen on
        # the Mint VM's python 3.12, where the_operator.py's own
        # `import importlib.util` chain died on `from operator
        # import eq`). The parent suites pin it the same way.
        "import operator, functools, collections\n"
        "import sys, time, json\n"
        "sys.path.insert(0, %r)\n"
        "import the_operator\n"
        "from the_operator import seat_locks\n"
        "lock = seat_locks.SeatLock(%r, %r, consult_id=%r)\n"
        "ok = lock.acquire()\n"
        "print('ACQUIRED' if ok else 'REFUSED', flush=True)\n"
        "time.sleep(%r)\n"
        "lock.release()\n"
        "print('RELEASED', flush=True)\n"
    ) % (REPO, base_dir, seat, consult_id, hold_s)
    return subprocess.Popen(
        [sys.executable, "-c", code],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        # cwd matters as much as the pin: a -c child's sys.path[0]
        # is '' (the cwd), so running it FROM the install root
        # would shadow stdlib `operator` with the repo's operator/
        # package before the first import even runs. The tests
        # directory contains no operator package, so it is safe.
        cwd=HERE,
    )


class SeatLockContentionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def test_contender_refused_and_holder_metadata_intact(self):
        # The metadata-ordering property (Neon): a contender that
        # fails to acquire must NOT have truncated or rewritten the
        # holder's metadata file on its way in. If acquire() opened
        # with truncation before locking, the holder's record would
        # be gone (or the contender's) after the refusal — this test
        # reads the file after a refused attempt and requires the
        # HOLDER's metadata, exactly as written.
        child = _hold_in_child(self.base, "chatgpt", 3.0, "child-consult")
        try:
            self.assertEqual(child.stdout.readline().strip(), "ACQUIRED")
            # The metadata lives in the lock's SIDECAR file (on
            # Windows the lock file's own bytes are unreadable while
            # held — mandatory byte-range locks; see seat_locks.py).
            meta_path = os.path.join(self.base, "locks", "chatgpt.lock.meta.json")
            with open(meta_path, encoding="utf-8") as fh:
                before = fh.read()
            holder = json.loads(before)
            self.assertEqual(holder["consult_id"], "child-consult")
            self.assertEqual(holder["seat"], "chatgpt")
            self.assertNotEqual(holder["pid"], os.getpid())

            contender = seat_locks.SeatLock(self.base, "chatgpt", consult_id="mine")
            self.assertFalse(contender.acquire())

            with open(meta_path, encoding="utf-8") as fh:
                after = fh.read()
            self.assertEqual(before, after,
                             "a refused contender modified the holder's metadata")
        finally:
            child.wait(timeout=30)

    def test_busy_exception_carries_holder_metadata(self):
        # The panel's seat_busy result is built from SeatBusy.holder;
        # it must name the holding consult, not just say "busy".
        child = _hold_in_child(self.base, "perplexity", 3.0, "holder-42")
        try:
            self.assertEqual(child.stdout.readline().strip(), "ACQUIRED")
            with self.assertRaises(seat_locks.SeatBusy) as ctx:
                with seat_locks.SeatLock(self.base, "perplexity"):
                    pass
            self.assertEqual(ctx.exception.seat, "perplexity")
            self.assertEqual(ctx.exception.holder.get("consult_id"), "holder-42")
        finally:
            child.wait(timeout=30)

    def test_lock_released_on_holder_death(self):
        # flock/locking release when the holding PROCESS dies — the
        # property the whole orphan design leans on: a crashed
        # driver must not wedge the seat for the next driver.
        child = _hold_in_child(self.base, "gemini-api", 60.0, "doomed")
        try:
            self.assertEqual(child.stdout.readline().strip(), "ACQUIRED")
            child.kill()
            child.wait(timeout=30)
            lock = seat_locks.SeatLock(self.base, "gemini-api")
            self.assertTrue(lock.acquire())
            lock.release()
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=30)

    def test_wait_timeout_acquires_after_release(self):
        # The optional wait path: a caller willing to wait polls
        # instead of failing fast, and acquires once the holder
        # lets go — still under the same lock, never by barging in.
        child = _hold_in_child(self.base, "chatgpt", 1.0, "brief-holder")
        try:
            self.assertEqual(child.stdout.readline().strip(), "ACQUIRED")
            lock = seat_locks.SeatLock(self.base, "chatgpt", wait_timeout_s=10.0)
            started = time.time()
            self.assertTrue(lock.acquire())
            self.assertGreaterEqual(time.time() - started, 0.5)
            lock.release()
        finally:
            child.wait(timeout=30)


class AcquireAllTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.base = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def test_acquires_in_sorted_order_regardless_of_caller_order(self):
        # Fixed-order acquisition is the deadlock rule. Caller order
        # must not matter: the held set is the same, and the lock
        # files carry this consult's id for every seat.
        locks, busy, holder = seat_locks.acquire_all(
            self.base, ["perplexity", "chatgpt", "gemini-api"], consult_id="c1")
        try:
            self.assertIsNone(busy)
            self.assertEqual([lk.seat for lk in locks],
                             ["chatgpt", "gemini-api", "perplexity"])
            for lk in locks:
                meta = seat_locks._read_holder(lk.lock_path)
                self.assertEqual(meta.get("consult_id"), "c1")
        finally:
            seat_locks.release_all(locks)

    def test_contention_releases_partial_acquisitions(self):
        # All-or-nothing: seat B is held by another driver, so the
        # consult gets NOTHING — the lock it took on seat A on the
        # way in must be released again, or a refused consult would
        # itself become a wedge holding seats it never used.
        child = _hold_in_child(self.base, "perplexity", 3.0, "other-driver")
        try:
            self.assertEqual(child.stdout.readline().strip(), "ACQUIRED")
            locks, busy, holder = seat_locks.acquire_all(
                self.base, ["chatgpt", "perplexity"], consult_id="mine")
            self.assertIsNone(locks)
            self.assertEqual(busy, "perplexity")
            self.assertEqual(holder.get("consult_id"), "other-driver")
            # chatgpt sorts before perplexity, so it was acquired
            # first and must have been given back:
            probe = seat_locks.SeatLock(self.base, "chatgpt")
            self.assertTrue(probe.acquire())
            probe.release()
        finally:
            child.wait(timeout=30)

    def test_duplicate_seats_collapse(self):
        # The two Gemini browser seats share one lock key at the
        # panel layer; at THIS layer the equivalent rule is that a
        # seat named twice is locked once (a second descriptor on
        # the same file would refuse its own process).
        locks, busy, _holder = seat_locks.acquire_all(
            self.base, ["chatgpt", "chatgpt"], consult_id="c2")
        try:
            self.assertIsNone(busy)
            self.assertEqual(len(locks), 1)
        finally:
            seat_locks.release_all(locks)


class PanelInterlockTests(unittest.TestCase):
    """The lock must be taken on EVERY path that touches a seat —
    the direct ask verbs as well as panel_consult — because the
    attach route never trips Chromium's own singleton check. These
    tests drive the Panel with stubbed engines and a held lock."""

    def _panel_with_held_lock(self, tmp, key):
        import the_operator.panel as panel_mod
        panel = panel_mod.Panel(config={})
        # Hold the resource lock as "another driver" (separate
        # descriptor — flock refuses across descriptors even in one
        # process, which is exactly the contention being simulated).
        other = seat_locks.SeatLock(tmp, key, consult_id="other-driver")
        self.assertTrue(other.acquire())
        return panel, other

    def test_ask_seat_reports_seat_busy_not_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            panel, other = self._panel_with_held_lock(tmp, "chatgpt")
            try:
                panel._lock_base_dir = lambda: tmp
                res = panel.ask_seat("chatgpt", "hello", consult_id="mine")
                self.assertEqual(res["status"], "seat_busy")
                self.assertEqual(res["failure"], "seat_busy")
                self.assertIsNone(res["answer"])
                self.assertEqual(res["holder"].get("consult_id"), "other-driver")
            finally:
                other.release()

    def test_panel_consult_marks_only_the_contended_resource_busy(self):
        # A consult over several seats: the contended resource's
        # seats report seat_busy; the rest of the panel still speaks
        # (all-or-nothing applies to LOCK ACQUISITION per resource —
        # a busy resource must not silence unrelated seats).
        with tempfile.TemporaryDirectory() as tmp:
            panel, other = self._panel_with_held_lock(tmp, "chatgpt")
            try:
                panel._lock_base_dir = lambda: tmp
                asked = []

                def fake_unlocked(seat, prompt, model=None, timeout_s=300):
                    asked.append(seat)
                    return {"seat": seat, "status": "ok", "answer": "x",
                            "error": None, "elapsed_s": 0.0, "model": model}

                panel._ask_seat_unlocked = fake_unlocked
                out = panel.panel_consult("q", seats=["chatgpt", "perplexity"])
                self.assertEqual(out["answers"]["chatgpt"]["status"], "seat_busy")
                self.assertEqual(out["answers"]["perplexity"]["status"], "ok")
                self.assertEqual(asked, ["perplexity"])
                # The round record carries the busy status too — a
                # judge must see contention, not a missing seat.
                self.assertEqual(out["rounds"][0]["answers"]["chatgpt"]["status"],
                                 "seat_busy")
            finally:
                other.release()


class TaxonomyTests(unittest.TestCase):
    def test_taxonomy_is_exactly_the_settled_values(self):
        # DeepSeek round 6, adopted verbatim, then extended ONCE,
        # deliberately (Dec 17, 2026, FIX-055 remainder): the
        # Perplexity delivery values were produced for real but sat
        # outside the contract, so counters keyed to the taxonomy
        # missed them. Contention and the answer-failure families stay
        # separate counters, and a new value must still be a deliberate
        # design change, not a typo that silently splits a counter.
        self.assertEqual(
            set(seat_locks.FAILURE_TAXONOMY),
            {"seat_busy", "seat_infra_error", "seat_ui_stub",
             "seat_error_boilerplate", "seat_no_answer", "seat_refusal",
             "false_missing_payload", "missing_payload_claim_unverified",
             "access_blocked", "signed_in_wall_conflict", "delivery_error"},
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
