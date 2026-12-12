# About this fork

This is **Sammey1995's fork** of [cbusillo/chatgpt-automation-mcp](https://github.com/cbusillo/chatgpt-automation-mcp).

The upstream repository was archived by its owner on Apr 27, 2026 and is read-only, so the bugs found on current ChatGPT could not be reported or fixed there. This fork keeps the project working:

- The composer selector now matches ChatGPT's current ProseMirror composer.
- Readiness checks no longer rely on eval that ChatGPT's CSP blocks.
- Sending works on mobile-layout Chrome (the `aria-label="Send"` button).

See **[FIXES.md](FIXES.md)** for each bug's symptoms, root cause, the exact change, and how it was verified on six real installs.

Everything else — code, docs, and the MIT LICENSE — is the upstream project's, kept intact with attribution.
