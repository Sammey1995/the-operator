import { newSearchPage } from "./browser.js";
const PERPLEXITY_HOME = "https://www.perplexity.ai/";
// PATCHED 2026-11-29 (see ~/perplexity-web-mcp/PATCH-NOTE.md): Perplexity replaced the
// #ask-input textarea with a Lexical contenteditable composer. Locale-independent selector.
const COMPOSER_SELECTOR = 'div[contenteditable="true"][data-lexical-editor="true"]';
// PATCHED 2026-11-29 (extraction fix, see ~/perplexity-web-mcp/PATCH-NOTE.md):
// Perplexity removed the [role="tabpanel"] answer container. The answer body now
// renders in a Tailwind typography div: <div class="prose ..." data-renderer="lm">.
const ANSWER_SELECTOR = "div.prose";
export const DEFAULT_TIMEOUT_MS = 20_000;
// Maps source name to its SVG icon id in the Perplexity UI — locale-independent
const SOURCE_ICON = {
    web: "#pplx-icon-world",
    academic: "#pplx-icon-books",
    social: "#pplx-icon-social",
};
const log = (msg) => console.error(`[perplexity-web-mcp] ${msg}`);
export async function search(query, timeoutMs) {
    log(`Search: "${query}" (timeout: ${timeoutMs}ms)`);
    return runSearch(query, timeoutMs, null);
}
export async function searchWithSources(query, timeoutMs, sources) {
    log(`Search: "${query}" sources=[${sources.join(",")}] (timeout: ${timeoutMs}ms)`);
    return runSearch(query, timeoutMs, sources);
}
// ADDED 2026-12-01 (thread continuation): continue an
// EXISTING Perplexity thread instead of starting a new one. Opens the thread
// URL in the server's signed-in session, posts the follow-up into the same
// thread, and returns only the NEW answer. The thread must belong to the
// account this machine's session is signed into.
export async function continueThread(threadUrl, query, timeoutMs) {
    log(`Continue thread: "${query}" in ${threadUrl} (timeout: ${timeoutMs}ms)`);
    if (!/^https:\/\/(www\.)?perplexity\.ai\//.test(threadUrl)) {
        throw new Error(`Not a Perplexity thread URL: ${threadUrl}`);
    }
    const page = await newSearchPage();
    try {
        log("Navigating to thread...");
        await page.goto(threadUrl, { waitUntil: "domcontentloaded" });
        await dismissDialogs(page);
        // The thread page is a heavy SPA: WAIT for a composer to render
        // instead of counting immediately (an instant count races the load).
        const composers = page.locator(COMPOSER_SELECTOR);
        await composers.first().waitFor({ state: "visible", timeout: 20_000 }).catch(async () => {
            const diag = await page.evaluate(() => ({
                url: location.href,
                title: document.title,
                contenteditables: document.querySelectorAll('[contenteditable="true"]').length,
                prose: document.querySelectorAll("div.prose").length,
                bodyStart: (document.body?.innerText || "").slice(0, 200),
            })).catch(() => null);
            log(`Thread page diagnostics: ${JSON.stringify(diag)}`);
            throw new Error("No follow-up composer found on the thread page — this machine's session is probably not signed in, or the URL is not a Perplexity thread.");
        });
        await page.waitForTimeout(800);
        // The follow-up composer is the LAST composer on a thread page.
        const composerCount = await composers.count().catch(() => 0);
        const box = composers.nth(composerCount - 1);
        await box.waitFor({ state: "visible", timeout: 10_000 });
        await page.waitForTimeout(800);
        // Snapshot the answers already in the thread so only the new one is returned.
        const prevCount = await page.evaluate((sel) => document.querySelectorAll(sel).length, ANSWER_SELECTOR).catch(() => 0);
        log(`Thread has ${prevCount} existing answer block(s). Typing follow-up...`);
        await box.scrollIntoViewIfNeeded().catch(() => { });
        await box.click();
        await page.keyboard.type(query, { delay: 10 });
        await page.waitForTimeout(300);
        await page.keyboard.press("Enter");
        log("Waiting for the new answer to complete...");
        await waitForNewAnswerText(page, timeoutMs, prevCount);
        log("Extracting new answer from DOM...");
        const [answer, citedSources] = await Promise.all([
            extractAnswer(page, prevCount),
            extractSources(page),
        ]);
        const currentUrl = page.url();
        log(`Done. New answer length: ${answer.length} chars, sources: ${citedSources.length}`);
        return { answer, sources: citedSources, threadUrl: currentUrl };
    }
    finally {
        await page.close();
    }
}
async function runSearch(query, timeoutMs, sources) {
    const page = await newSearchPage();
    try {
        log("Navigating to perplexity.ai...");
        await page.goto(PERPLEXITY_HOME, { waitUntil: "domcontentloaded" });
        await dismissDialogs(page);
        // Wait for the search input to be ready before any further interaction
        await page.locator(COMPOSER_SELECTOR).first().waitFor({ state: "visible", timeout: 10_000 });
        if (sources) {
            log(`Selecting sources: [${sources.join(", ")}]...`);
            await selectSources(page, sources);
        }
        log("Typing query...");
        await page.keyboard.press("Escape");
        await page.waitForTimeout(300);
        const searchBox = page.locator(COMPOSER_SELECTOR).first();
        await searchBox.waitFor({ state: "visible", timeout: 10_000 }).catch(async (err) => {
            const bodyHtml = await page.evaluate(() => document.body.innerHTML.slice(0, 5000));
            log(`DOM dump (first 5000 chars):\n${bodyHtml}`);
            throw err;
        });
        await searchBox.click();
        await page.keyboard.type(query, { delay: 10 });
        await page.waitForTimeout(300);
        await page.keyboard.press("Enter");
        log("Waiting for answer to complete...");
        // Perplexity shows a "N sources" button when the answer finishes.
        // The word varies by UI language — match any button whose text contains digits.
        await page.locator("button").filter({ hasText: /\d/ }).first().waitFor({ timeout: timeoutMs });
        await dismissDialogs(page);
        // PATCHED: the digit-button wait above can match the account button
        // (its label contains digits) long before the answer has rendered, so
        // before extracting, wait until the answer body exists and settles.
        await waitForAnswerText(page, timeoutMs);
        log("Extracting answer from DOM...");
        const [answer, citedSources] = await Promise.all([
            extractAnswer(page),
            extractSources(page),
        ]);
        log(`Done. Answer length: ${answer.length} chars, sources: ${citedSources.length}`);
        // ADDED 2026-12-01: report the thread URL so callers can continue
        // this exact conversation later with continueThread.
        return { answer, sources: citedSources, threadUrl: page.url() };
    }
    finally {
        await page.close();
    }
}
// Selects the given sources in the Perplexity "Connecteurs et sources" submenu.
// All icon IDs are locale-independent — they don't change with UI language.
async function selectSources(page, sources) {
    const targetIcons = sources.map(s => SOURCE_ICON[s]).filter(Boolean);
    if (targetIcons.length === 0)
        return;
    // Open the "+" menu — located by its icon #pplx-icon-plus
    const addBtnLabel = await page.evaluate(() => {
        const btn = Array.from(document.querySelectorAll('button[aria-haspopup="menu"]')).find(b => {
            const use = b.querySelector('use');
            return use && (use.getAttribute('xlink:href') === '#pplx-icon-plus' || use.getAttribute('href') === '#pplx-icon-plus');
        });
        return btn?.getAttribute('aria-label') ?? null;
    });
    if (!addBtnLabel)
        throw new Error("Could not find the + (add) button on Perplexity");
    await page.locator(`button[aria-label="${addBtnLabel}"]`).click();
    await page.waitForTimeout(300);
    // Open "Connecteurs et sources" submenu — located by its icon #pplx-icon-plug
    const connLabel = await page.evaluate(() => {
        const item = Array.from(document.querySelectorAll('[role="menuitem"]')).find(el => {
            const use = el.querySelector('use');
            return use && (use.getAttribute('xlink:href') === '#pplx-icon-plug' || use.getAttribute('href') === '#pplx-icon-plug');
        });
        return item?.getAttribute('aria-label') ?? item?.textContent?.trim() ?? null;
    });
    if (!connLabel)
        throw new Error("Could not find 'Connecteurs et sources' menuitem");
    await page.locator('[role="menuitem"]').filter({ hasText: connLabel.slice(0, 10) }).click();
    await page.locator('[role="menuitemcheckbox"]').first().waitFor({ state: "visible", timeout: 3_000 });
    // Read current state of all checkboxes
    const getCheckboxInfo = (iconId) => page.evaluate((id) => {
        const item = Array.from(document.querySelectorAll('[role="menuitemcheckbox"]')).find(el => {
            const use = el.querySelector('use');
            return use && (use.getAttribute('xlink:href') === id || use.getAttribute('href') === id);
        });
        return item ? { label: item.getAttribute('aria-label') ?? item.textContent?.trim() ?? "", checked: item.getAttribute('aria-checked') === 'true' } : null;
    }, iconId);
    // Build the desired state: check targets, uncheck everything else
    const allIcons = Object.values(SOURCE_ICON);
    for (const icon of allIcons) {
        const info = await getCheckboxInfo(icon);
        if (!info || !info.label)
            continue;
        const shouldBeChecked = targetIcons.includes(icon);
        if (info.checked !== shouldBeChecked) {
            await page.locator('[role="menuitemcheckbox"]').filter({ hasText: info.label }).click();
            await page.waitForTimeout(200);
        }
    }
    // Close menus
    await page.keyboard.press('Escape');
    await page.waitForTimeout(300);
}
async function dismissDialogs(page) {
    // Cookie banner — "Cookies nécessaires" / "Necessary cookies"
    const cookieBtn = page.locator('button:has-text("Cookies nécessaires"), button:has-text("Necessary cookies")').first();
    if (await cookieBtn.isVisible({ timeout: 1_500 }).catch(() => false)) {
        log("Dismissing cookie banner...");
        await cookieBtn.click().catch(() => { });
        await page.waitForTimeout(300);
    }
    // Login/signup overlay — Perplexity renders this as a generic div, not a <dialog>.
    // The close button text is "Fermer" (FR) or has aria-label "Close" (EN).
    const closeBtn = page.locator('button:has-text("Fermer"), button[aria-label="Close"], button[aria-label="Fermer"]').first();
    if (await closeBtn.isVisible({ timeout: 1_500 }).catch(() => false)) {
        log("Dismissing login overlay...");
        await closeBtn.click().catch(() => { });
        await page.waitForTimeout(300);
    }
}
async function waitForAnswerText(page, timeoutMs) {
    const deadline = Date.now() + timeoutMs;
    let lastLen = -1;
    while (Date.now() < deadline) {
        const len = await page.evaluate((sel) => {
            let n = 0;
            document.querySelectorAll(sel).forEach((el) => { n += (el.innerText || "").length; });
            return n;
        }, ANSWER_SELECTOR).catch(() => 0);
        if (len > 0 && len === lastLen)
            return;
        lastLen = len;
        await page.waitForTimeout(800);
    }
}
async function extractAnswer(page, fromIndex = 0) {
    return page.evaluate(({ answerSelector, fromIndex: start }) => {
        const containers = Array.from(document.querySelectorAll(answerSelector)).slice(start);
        if (containers.length === 0)
            return "";
        function getCleanText(el) {
            let text = "";
            for (const node of Array.from(el.childNodes)) {
                if (node.nodeType === Node.TEXT_NODE) {
                    text += node.textContent ?? "";
                }
                else if (node.nodeType === Node.ELEMENT_NODE) {
                    const child = node;
                    const style = window.getComputedStyle(child);
                    // Skip citation chips: pointer cursor + short text (e.g. "wikipedia+3")
                    if (style.cursor === "pointer" && (child.textContent?.trim().length ?? 0) < 40) {
                        continue;
                    }
                    text += getCleanText(child);
                }
            }
            return text;
        }
        const parts = [];
        const seen = new Set();
        containers.forEach((panel) => panel.querySelectorAll("h2, h3, p, li, pre code").forEach((el) => {
            if (el.tagName === "P" && el.closest("li"))
                return;
            if (el.tagName === "LI" && el.querySelector("li"))
                return;
            const tag = el.tagName.toLowerCase();
            const text = getCleanText(el).trim().replace(/\s+/g, " ");
            if (!text || seen.has(text))
                return;
            seen.add(text);
            if (tag === "h2" || tag === "h3") {
                parts.push(`\n## ${text}\n`);
            }
            else if (tag === "code") {
                parts.push(`\`\`\`\n${text}\n\`\`\``);
            }
            else if (tag === "li") {
                parts.push(`- ${text}`);
            }
            else {
                parts.push(text);
            }
        }));
        let result = parts.join("\n").trim();
        if (!result) {
            // Fallback: answer rendered without block-level children - use raw text.
            result = containers.map((c) => (c.innerText || "").trim().replace(/\s+/g, " ")).filter(Boolean).join("\n").trim();
        }
        return result;
    }, { answerSelector: ANSWER_SELECTOR, fromIndex });
}
// ADDED 2026-12-01: like waitForAnswerText, but only watches the answer
// blocks at index >= fromIndex (the new answer in a continued thread) and
// requires that new text actually appeared before accepting stability.
async function waitForNewAnswerText(page, timeoutMs, fromIndex) {
    const deadline = Date.now() + timeoutMs;
    let lastLen = -1;
    while (Date.now() < deadline) {
        const len = await page.evaluate(({ sel, start }) => {
            let n = 0;
            Array.from(document.querySelectorAll(sel)).slice(start).forEach((el) => { n += (el.innerText || "").length; });
            return n;
        }, { sel: ANSWER_SELECTOR, start: fromIndex }).catch(() => 0);
        if (len > 0 && len === lastLen)
            return;
        lastLen = len;
        await page.waitForTimeout(800);
    }
}
async function extractSources(page) {
    return page.evaluate(() => {
        const sources = [];
        const seen = new Set();
        document.querySelectorAll('a[href^="http"]').forEach((link) => {
            const url = link.href;
            if (seen.has(url) || url.includes("perplexity.ai"))
                return;
            seen.add(url);
            const title = link.textContent?.trim() || new URL(url).hostname;
            sources.push({ title, url });
        });
        document.querySelectorAll('[data-pplx-citation-url]').forEach((el) => {
            const url = el.getAttribute('data-pplx-citation-url');
            if (!url || seen.has(url) || url.includes("perplexity.ai"))
                return;
            seen.add(url);
            sources.push({ title: new URL(url).hostname, url });
        });
        return sources.slice(0, 10);
    });
}
