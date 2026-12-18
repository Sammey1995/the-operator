import { chromium } from "playwright";
import path from "path";
import { fileURLToPath } from "url";
import { execSync } from "child_process";
const __dirname = path.dirname(fileURLToPath(import.meta.url));
const PROFILE_DIR = path.resolve(__dirname, "../.playwright/profile");
function checkChromiumInstalled() {
    try {
        execSync("npx playwright install --dry-run chromium", { stdio: "ignore" });
    }
    catch {
        // dry-run not available in all versions, fall back to checking executablePath
    }
    try {
        chromium.executablePath();
    }
    catch {
        console.error("[perplexity-web-mcp] Chromium is not installed.\n" +
            "Run: npx playwright install chromium");
        process.exit(1);
    }
}
let context = null;
export async function launchBrowser() {
    checkChromiumInstalled();
    if (context) {
        await context.close();
        context = null;
    }
    context = await chromium.launchPersistentContext(PROFILE_DIR, {
        // Operator headless switch (Samuel, Dec 18, 2026): visible stays
        // the DEFAULT because Cloudflare has blocked headless before and
        // sign-in needs a window. Only an install whose config sets
        // OPERATOR_PERPLEXITY_HEADLESS=true after a signed-in canary
        // passes runs windowless; removing the env restores GUI exactly.
        headless: process.env.OPERATOR_PERPLEXITY_HEADLESS === "true",
        viewport: { width: 1280, height: 800 },
        args: [
            "--no-sandbox",
            "--disable-blink-features=AutomationControlled",
            "--window-position=0,0",
            "--no-focus-on-map",
        ],
    });
}
export async function ensureBrowser() {
    if (!context)
        await launchBrowser();
}
export function getContext() {
    if (!context)
        throw new Error("Browser not initialized. Call launchBrowser first.");
    return context;
}
export async function newSearchPage() {
    return getContext().newPage();
}
export async function getFirstPage() {
    const ctx = getContext();
    return ctx.pages()[0] ?? ctx.newPage();
}
export async function closeBrowser() {
    if (context) {
        await context.close();
        context = null;
    }
}
