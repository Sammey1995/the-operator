"""ChatGPT engine adapter: managed subprocess of the owner's chatgpt-automation-mcp.

Prerequisites (checked, never assumed): a Chrome reachable at the configured
CDP URL, and that Chrome's ChatGPT session signed in. If Chrome is not up the
adapter reports `unavailable` — v1 never launches a browser itself.
"""

import json
import os
import time
import urllib.request

from ..mcp_client import McpClient, McpError, McpTimeout
from .common import looks_like_refusal, response

ENGINE = "chatgpt"


class ChatGPTEngine:
    def __init__(self, cfg, log):
        self.cfg = cfg
        self.log = log
        self.cdp_url = cfg.get("cdp_url", "http://127.0.0.1:9222")
        self.client = None
        self._initialized = False

    # -- helpers -----------------------------------------------------------
    def _env(self):
        # Start from the real environment and let config override it: the
        # MCP server is a separate installed program that needs the host's
        # PATH/HOME as-is, with only the panel's explicit settings (above
        # all CDP_URL, so server and adapter probe the SAME Chrome) added.
        env = dict(os.environ)
        for key, value in (self.cfg.get("env") or {}).items():
            env[key] = os.path.expandvars(os.path.expanduser(str(value)))
        env.setdefault("CDP_URL", self.cdp_url)
        return env

    def _expand(self, value):
        if isinstance(value, list):
            return [self._expand(v) for v in value]
        value = str(value).replace("{HOME}", os.path.expanduser("~"))
        return os.path.expandvars(os.path.expanduser(value))

    def _ensure_client(self):
        # Reuse a live, initialized client: the MCP handshake is stateful
        # and the server holds the browser session, so respawning per call
        # would be slow and could strand the session. A dead or
        # uninitialized client is rebuilt from scratch instead of trusted.
        if self.client is not None and self.client.alive() and self._initialized:
            return self.client
        if self.client is not None:
            self.client.stop()
        command = self._expand(self.cfg.get("command") or [])
        if not command:
            raise McpError("chatgpt command not configured")
        self.client = McpClient(
            command,
            cwd=self._expand(self.cfg["cwd"]) if self.cfg.get("cwd") else None,
            env=self._env(),
            log=self.log,
            name="chatgpt-mcp",
        )
        self.client.start()
        self.client.initialize(timeout=60)
        self._initialized = True
        return self.client

    def _drop_client(self):
        if self.client is not None:
            self.client.stop()
        self.client = None
        self._initialized = False

    def cdp_reachable(self, timeout=5):
        # /json/version is the cheapest side-effect-free CDP probe: it
        # proves a Chrome is listening without opening a tab, navigating,
        # or touching the signed-in session the ask depends on.
        try:
            with urllib.request.urlopen(f"{self.cdp_url}/json/version", timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
            return True, data.get("Browser", "Chrome")
        except Exception as exc:
            return False, str(exc)

    # -- public ------------------------------------------------------------
    def status(self):
        started = time.time()
        ok, info = self.cdp_reachable()
        if not ok:
            return {
                "engine": ENGINE,
                "state": "unavailable",
                "detail": f"Chrome not reachable at {self.cdp_url} ({info}); browser is not up — v1 does not launch it",
                "elapsed_s": round(time.time() - started, 2),
            }
        try:
            client = self._ensure_client()
            text, _ = client.call_tool("chatgpt_status", {}, timeout=90)
        except McpTimeout:
            return {"engine": ENGINE, "state": "error", "detail": "chatgpt_status timed out", "elapsed_s": round(time.time() - started, 2)}
        except Exception as exc:
            self._drop_client()
            return {"engine": ENGINE, "state": "error", "detail": f"MCP server error: {exc}", "elapsed_s": round(time.time() - started, 2)}
        try:
            parsed = json.loads(text)
        except ValueError:
            # Some server builds answer status in plain text rather
            # than JSON. An unparseable reply is treated as "not
            # proven ready" (needs_signin below) instead of an error:
            # the ready flag is the only signal trusted, and its
            # absence must fail toward the honest manual step.
            parsed = {}
        if parsed.get("ready"):
            out = {
                "engine": ENGINE,
                "state": "ready",
                "detail": f"Chrome {info}; signed in; model: {parsed.get('current_model') or 'unknown'}",
                "elapsed_s": round(time.time() - started, 2),
            }
            # FIX-002 fix pass: surface the selector census's early
            # warnings in the status record when a census ran with
            # this probe. They ride as their own key (and a detail
            # suffix) WITHOUT changing the ready state: the census is
            # early warning, and a seat serving on a fallback markup
            # generation is still ready — the warning exists so the
            # drift is seen before it becomes a failure.
            census = parsed.get("markup_census")
            if isinstance(census, dict) and census.get("warnings"):
                out["markup_warnings"] = census["warnings"]
                out["detail"] += f"; markup warnings: {', '.join(census['warnings'])}"
            return out
        return {
            "engine": ENGINE,
            "state": "needs_signin",
            "detail": "Chrome is up but ChatGPT is not ready — the session is probably signed out; sign-in is the owner's manual step",
            "elapsed_s": round(time.time() - started, 2),
        }

    def ask(self, prompt, new_chat=False, timeout_s=300):
        started = time.time()
        ok, info = self.cdp_reachable()
        if not ok:
            return response(ENGINE, "unavailable", error=f"Chrome not reachable at {self.cdp_url} ({info}); browser is not up — v1 does not launch it", started=started)
        try:
            client = self._ensure_client()
            if new_chat:
                client.call_tool("chatgpt_new_chat", {}, timeout=60)
            text = self._send(client, prompt, timeout_s)
            if text.startswith("Tool execution failed"):
                # Transient submission-verification failures happen when a
                # send races page navigation (e.g. right after new_chat).
                self.log("chatgpt send failed once; retrying after 3s")
                time.sleep(3)
                text = self._send(client, prompt, timeout_s)
        except McpTimeout:
            self._drop_client()
            return response(ENGINE, "error", error=f"ChatGPT call timed out after {timeout_s}s", started=started)
        except Exception as exc:
            self._drop_client()
            return response(ENGINE, "error", error=f"MCP server error: {exc}", started=started)
        answer = (text or "").strip()
        if answer.startswith("Tool execution failed"):
            return response(ENGINE, "error", error=answer[:300], started=started)
        answer = self._strip_transcript_wrapper(answer, prompt)
        if not answer or answer == "No response received":
            st = self.status()
            if st["state"] == "needs_signin":
                return response(ENGINE, "needs_signin", error="No response and ChatGPT is not ready — sign-in likely required (the owner's manual step)", started=started)
            return response(ENGINE, "error", error="ChatGPT returned no response", started=started)
        status = "refused" if looks_like_refusal(answer) else "ok"
        return response(ENGINE, status, answer=answer, started=started)

    def _send(self, client, prompt, timeout_s):
        # Two different timeouts, deliberately: the tool's own timeout
        # (capped at 600s, the server's practical ceiling) is what
        # should report a slow answer, so the transport timeout is
        # padded 60s beyond the caller's budget — if the transport
        # fired first, the caller would get a bare MCP timeout and
        # lose whatever the tool was about to say.
        text, result = client.call_tool(
            "chatgpt_send_and_get_response",
            {"message": prompt, "timeout": int(min(timeout_s, 600))},
            timeout=timeout_s + 60,
        )
        text = (text or "").strip()
        if isinstance(result, dict) and result.get("isError") and not text.startswith("Tool execution failed"):
            text = f"Tool execution failed: {text}"
        return text

    @staticmethod
    def _strip_transcript_wrapper(answer, prompt):
        """The engine's mobile-layout fallback can return a transcript-shaped
        text ('You said: <prompt> ChatGPT said: <answer>'). Unwrap it."""
        if answer.startswith("You said:"):
            marker = "ChatGPT said:"
            idx = answer.find(marker)
            if idx >= 0:
                return answer[idx + len(marker):].strip()
        return answer

    def close(self):
        self._drop_client()
