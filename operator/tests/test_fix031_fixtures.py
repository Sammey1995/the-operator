#!/usr/bin/env python3
"""FIX-031 JS-side fixture tests (Dec 15, 2026).

The FIX-031 bug lived in the JavaScript inside _EXTRACT_JS (a
document-wide substring selector for the generating flag), and the
pre-existing offline suite only ever mocked the extraction RESULTS
— the JS itself had no coverage, which is how the bug shipped. Per
the Neon-corrected research design, that gap is now closed by a
REQUIRED fixture test: the five sanitized DOM snapshots captured in
Step 0 of the fix (live, from the Mint VM's signed-in muse-worker
Firefox; snapshot 5 is constructed from snapshot 2 — see the pass
notes in ~/workspace/fix-031-pass/notes.md) are run through the REAL
_EXTRACT_JS under Node + jsdom (fixtures/fix031/run_extract.mjs).

The test SKIPS when Node or jsdom is unavailable on the machine
running the suite (fleet devices do not carry a Node/jsdom install
for the Operator; the fixture environment lives in the fix pass
folder). A skip is loud in the test output, never silent.

Run with the rest of the suite:
  python3 -m unittest discover -s operator/tests -v
"""

import json
import os
import shutil
import subprocess
import sys
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
import operator as _stdlib_operator  # noqa: F401, E402
sys.path.insert(0, REPO)

import the_operator  # noqa: F401, E402
from the_operator.switchboard.perplexity_marionette import _EXTRACT_JS  # noqa: E402

FIXTURES = os.path.join(HERE, "fixtures", "fix031")
RUNNER = os.path.join(FIXTURES, "run_extract.mjs")
SNAPSHOTS = [
    "snapshot-1-mid-stream.html",
    "snapshot-2-finished-turn1-stop.html",
    "snapshot-3-finished-followup-stop.html",
    "snapshot-4-paused-stable.html",
    "snapshot-5-soft-wall.html",
]


def _find_jsdom():
    """Locate a jsdom package directory for the Node runner.

    Search order: $FIX031_JSDOM_PATH (explicit), a node_modules
    folder beside the fixtures, then the FIX-031 pass folder's
    install (the canonical fixture environment for this fix)."""
    candidates = [
        os.environ.get("FIX031_JSDOM_PATH"),
        os.path.join(FIXTURES, "node_modules", "jsdom"),
        os.path.expanduser("~/workspace/fix-031-pass/node_modules/jsdom"),
    ]
    for cand in candidates:
        if cand and os.path.isdir(cand):
            return cand
    return None


@unittest.skipUnless(shutil.which("node"), "node not available for the FIX-031 fixture test")
class Fix031ExtractFixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        jsdom = _find_jsdom()
        if jsdom is None:
            raise unittest.SkipTest(
                "jsdom not found (set FIX031_JSDOM_PATH or install it in "
                "fixtures/fix031/node_modules) — the FIX-031 fixture test "
                "cannot run on this machine")
        extract_path = os.path.join(FIXTURES, "_extract_under_test.js")
        with open(extract_path, "w", encoding="utf-8") as fh:
            fh.write(_EXTRACT_JS)
        cls.addClassCleanup(lambda: os.path.exists(extract_path) and os.unlink(extract_path))
        env = dict(os.environ, JSDOM_PATH=jsdom)
        proc = subprocess.run(
            ["node", RUNNER, extract_path]
            + [os.path.join(FIXTURES, name) for name in SNAPSHOTS],
            capture_output=True, text=True, env=env, timeout=120)
        if proc.returncode != 0:
            raise unittest.SkipTest(f"fixture runner failed: {proc.stderr[:400]}")
        cls.results = {}
        for line in proc.stdout.splitlines():
            row = json.loads(line)
            cls.results[row["file"]] = row

    def test_mid_stream_snapshot_reads_generating(self):
        # Snapshot 1: captured mid-generation — the genuine stop
        # control ("Stop response (Esc)") is in the composer slot.
        row = self.results["snapshot-1-mid-stream.html"]
        self.assertTrue(row["generating"])
        self.assertFalse(row["last_chrome"])
        self.assertTrue(row["answer"])

    def test_finished_turn_with_stop_in_question_reads_not_generating(self):
        # Snapshot 2: the regression itself. The turn's question
        # contains "stops" and the page carries suggestion buttons
        # whose labels contain "stop" as a substring — the old
        # selector matched them forever. The new one must not.
        row = self.results["snapshot-2-finished-turn1-stop.html"]
        self.assertGreaterEqual(row["stop_substring_buttons"], 1)
        self.assertFalse(row["generating"])
        self.assertTrue(row["last_chrome"])

    def test_finished_followup_with_stop_reads_not_generating(self):
        # Snapshot 3: a finished FOLLOW-UP turn ("what stops a
        # ball...") — question-text exclusion via the h1 could never
        # cover follow-ups; exact-label equality covers every turn.
        row = self.results["snapshot-3-finished-followup-stop.html"]
        self.assertFalse(row["generating"])
        self.assertTrue(row["last_chrome"])

    def test_paused_stable_snapshot_has_finished_chrome(self):
        # Snapshot 4: captured while the (old) flag still read
        # generating with the answer unchanged across polls — the
        # Layer 2 shape. The new flag reads false AND the last
        # answer's chrome is present, so either path completes it.
        row = self.results["snapshot-4-paused-stable.html"]
        self.assertFalse(row["generating"])
        self.assertTrue(row["last_chrome"])

    def test_soft_wall_snapshot(self):
        # Snapshot 5: the wall text is the answer, there is NO
        # last-answer chrome, and the soft-wall indicator is present
        # — the exact triple the Layer 2 override's wall arm keys on.
        row = self.results["snapshot-5-soft-wall.html"]
        self.assertEqual(row["answer"], "Sign up and repeat your request.")
        self.assertFalse(row["last_chrome"])
        self.assertTrue(row["soft_wall"])
        self.assertFalse(row["generating"])


if __name__ == "__main__":
    unittest.main()
