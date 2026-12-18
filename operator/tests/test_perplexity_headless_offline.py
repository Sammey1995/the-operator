#!/usr/bin/env python3
"""Canonical Perplexity headless launcher (Dec 18, 2026).

The patched dist previously carried only search.js/index.js, so the
OPERATOR_PERPLEXITY_HEADLESS switch proven on one Windows install
could not sync from canonical at all. These offline pins protect the
two properties that make the switch safe to ship everywhere: visible
is the default (only the exact string "true" goes windowless, because
Cloudflare has blocked headless and sign-in needs a window), and the
vendored file still exports everything its patched siblings import.
No browser is launched here -- a live headless canary is per-install,
signed-in work, never a unit test.
Run: python3 operator/tests/test_perplexity_headless_offline.py
"""
import hashlib
import os
import re
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(os.path.dirname(HERE))
DIST = os.path.join(REPO, "switchboard", "perplexity", "patched-dist")
BROWSER = os.path.join(DIST, "browser.js")


class HeadlessSwitchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(BROWSER, encoding="utf-8") as fh:
            cls.src = fh.read()

    def test_only_exact_true_is_headless_visible_default(self):
        # The exact comparison is the contract: unset, "false", "1",
        # or a typo all stay visible, so syncing this file alone can
        # never change an install's behaviour.
        self.assertIn(
            'headless: process.env.OPERATOR_PERPLEXITY_HEADLESS === "true"',
            self.src)
        self.assertNotIn("headless: true", self.src)

    def test_exports_cover_patched_sibling_imports(self):
        exported = set(re.findall(r"^export (?:async )?function (\w+)",
                                  self.src, re.M))
        for name in ("index.js", "search.js"):
            with open(os.path.join(DIST, name), encoding="utf-8") as fh:
                sibling = fh.read()
            for group in re.findall(r'import \{([^}]+)\} from "\./browser\.js"',
                                    sibling):
                needed = {n.strip() for n in group.split(",") if n.strip()}
                self.assertTrue(needed <= exported, (name, needed - exported))

    def test_hash_pinned(self):
        # Vendored code ships hash-pinned; an unpinned edit must fail
        # here rather than sync silently to installs.
        with open(BROWSER, "rb") as fh:
            digest = hashlib.sha256(fh.read()).hexdigest()
        with open(os.path.join(REPO, "HASHES.txt"), encoding="utf-8") as fh:
            pins = fh.read()
        self.assertIn(
            f"{digest}  switchboard/perplexity/patched-dist/browser.js", pins)


if __name__ == "__main__":
    unittest.main()
