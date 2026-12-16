// FIX-031 fixture runner: executes the REAL _EXTRACT_JS (passed in as
// a file holding the script's exact string value) against a saved
// Perplexity DOM snapshot under jsdom, and prints one JSON line per
// snapshot with the fields the Python fixture test asserts on.
//
// Why jsdom: the FIX-031 bug lived in the JS selector itself, and the
// old offline suite only ever mocked the extraction RESULTS — the JS
// had no coverage at all, which is how the bug shipped. This runner
// closes that hole without a live browser.
//
// jsdom resolution is the caller's problem (the Python test passes
// the module directory as argv[2 + offset] via JSDOM_PATH); this file
// imports jsdom from the path in the JSDOM_PATH environment variable,
// falling back to a sibling node_modules folder.
//
// Two jsdom gaps are patched, both because jsdom is not a layout
// engine: getClientRects() returns real boxes (an empty list would
// make every visibility check in _EXTRACT_JS read false), and
// innerText is approximated with textContent (jsdom does not
// implement innerText; the approximation includes text a browser
// would hide, which can only make substring-style false positives
// MORE likely — the safe direction for these assertions).
import fs from "node:fs";
import { createRequire } from "node:module";

const require = createRequire(import.meta.url);
const jsdomPath = process.env.JSDOM_PATH;
const { JSDOM } = jsdomPath ? require(jsdomPath) : require("jsdom");

const [extractFile, ...htmlFiles] = process.argv.slice(2);
const extractSrc = fs.readFileSync(extractFile, "utf8");
// _EXTRACT_JS is a script body with a top-level return (Marionette's
// ExecuteScript wraps it the same way); Function() reproduces that.
const extractFn = new Function(extractSrc);

for (const file of htmlFiles) {
  const html = fs.readFileSync(file, "utf8");
  const dom = new JSDOM(
    `<!DOCTYPE html><html><body>${html}</body></html>`,
    { url: "https://www.perplexity.ai/search/fixture" });
  const { window } = dom;
  window.Element.prototype.getClientRects = function () { return [{}]; };
  Object.defineProperty(window.HTMLElement.prototype, "innerText", {
    get() { return this.textContent; }, configurable: true,
  });
  global.window = window;
  global.document = window.document;
  global.location = window.location;
  const out = extractFn.call(window);
  // Telemetry for the assertions: how many buttons carry "stop" as a
  // substring of their aria-label (the old selector's match set).
  const stopSubstringButtons = [...window.document.querySelectorAll("button")]
    .filter((e) => /stop/i.test(e.getAttribute("aria-label") || "")).length;
  console.log(JSON.stringify({
    file: file.split("/").pop(),
    generating: out.generating,
    answer: out.answer,
    last_chrome: out.last_chrome,
    soft_wall: out.soft_wall,
    stop_substring_buttons: stopSubstringButtons,
  }));
}
