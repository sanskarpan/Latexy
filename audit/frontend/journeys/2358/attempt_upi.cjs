/* Try the UPI variant on the v2 hosted checkout, then leave it unpaid for the
   abandon-path check. */
const { chromium } = require("playwright-core");
const path = require("path");
const CHROME = process.env.QA_CHROME || path.join(process.env.LOCALAPPDATA || "", "ms-playwright", "chromium-1254", "chrome-win64", "chrome.exe");

async function frameWith(page, re) {
  for (const f of page.frames()) {
    if (f === page.mainFrame()) continue;
    const t = await f.locator("body").innerText().catch(() => "");
    if (re.test(t)) return f;
  }
  return null;
}

async function main() {
  const url = process.argv[2];
  const tag = process.argv[3] || "upi";
  const browser = await chromium.launch({ executablePath: CHROME, headless: true });
  const context = await browser.newContext({
    viewport: { width: 1440, height: 1400 }, locale: "en-IN", timezoneId: "Asia/Kolkata",
    userAgent: "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
  });
  const page = await context.newPage();
  const navs = [];
  page.on("framenavigated", (f) => { if (f === page.mainFrame()) { navs.push(f.url()); console.log("nav:", f.url()); } });
  page.on("response", (r) => {
    const u = r.url();
    if (/dodopayments\.com\/(payments|subscriptions|checkouts)|cashfree\.com|upi/i.test(u) && !/\.(js|css|png|svg|woff2?)/.test(u)) {
      console.log("response:", r.status(), r.request().method(), u.slice(0, 220));
    }
  });
  await page.goto(url, { waitUntil: "domcontentloaded", timeout: 60000 });
  await page.waitForLoadState("networkidle", { timeout: 45000 }).catch(() => {});
  if (await page.locator('input[name="addressLine"]').count()) {
    const manual = page.getByRole("button", { name: "Enter address manually" });
    if (await manual.count()) await manual.first().click();
    await page.locator('input[name="addressLine"]').fill("12 Sandbox Marg");
    await page.locator('input[name="city"]').fill("New Delhi");
    await page.locator('input[name="zipCode"]').fill("110001");
    await page.locator('input[name="state"]').fill("Delhi");
    const phone = page.locator('input[type="tel"]');
    if (await phone.count()) { await phone.first().fill(""); await phone.first().blur(); }
    await page.waitForTimeout(1000);
    await page.locator("button#step1").click();
  }
  let frame = null;
  for (let i = 0; i < 60 && !frame; i++) {
    frame = await frameWith(page, /billing information/i);
    if (!frame) await page.waitForTimeout(1000);
  }
  if (!frame) throw new Error("v2 pay frame not found");
  await frame.locator("button", { hasText: "UPI" }).first().click();
  await page.waitForTimeout(1500);
  const zip = frame.locator("#dodo-billing-zipcode");
  if (await zip.count()) { await zip.fill("110001"); await zip.blur(); }
  const name = frame.locator("#dodo-full-name");
  if (await name.count()) {
    await name.click(); await name.press("Control+A");
    await name.pressSequentially("Quincy Adair Sandbox", { delay: 20 }); await name.blur();
  }
  await page.waitForTimeout(1500);
  console.log("pay button:", await frame.evaluate(() => {
    const b = document.querySelector('[data-testid="pay-button"]');
    return b ? { text: b.innerText, disabled: b.getAttribute("aria-disabled") } : null;
  }));
  await page.screenshot({ path: path.join(__dirname, `${tag}-before-pay.png`), fullPage: true });
  await frame.locator('button[data-testid="pay-button"]').click();
  console.log("clicked UPI Pay Now");
  await page.waitForTimeout(12000);
  console.log("URL after pay:", page.url());
  console.log("PAGES:", context.pages().map((p) => p.url()));
  console.log("TEXT after pay:\n", (await page.locator("body").innerText()).slice(0, 3000));
  await page.screenshot({ path: path.join(__dirname, `${tag}-after-pay.png`), fullPage: true });
  console.log("NAVS:", JSON.stringify(navs, null, 2));
  await browser.close();
}
main().catch((e) => { console.error(e); process.exit(1); });
