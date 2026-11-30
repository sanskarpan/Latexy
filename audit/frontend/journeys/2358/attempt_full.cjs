/* Universal Dodo hosted sandbox checkout attempt.
   Handles both the v1 (address -> main Pay now + card iframe) and v2
   (all-in-one SDK iframe) layouts, drives the Indian success test card to the
   Cashfree simulator, clicks Simulate Success, and records the provider result. */
const { chromium } = require("playwright-core");
const fs = require("fs");
const path = require("path");
const CHROME = process.env.QA_CHROME || path.join(process.env.LOCALAPPDATA || "", "ms-playwright", "chromium-1254", "chrome-win64", "chrome.exe");

const cardSelector = 'input[aria-label="Card number"]';
const expirySelector = 'input[aria-label="Expiry"]';
const cvcSelector = 'input[aria-label="Security code"]';

async function visibleText(page) {
  return (await page.locator("body").innerText().catch(() => "")) + "\n" + (await Promise.all(
    page.frames().filter((f) => f !== page.mainFrame()).map((f) => f.locator("body").innerText().catch(() => ""))
  )).join("\n");
}

async function findFrameWith(page, predicate) {
  for (const f of page.frames()) {
    if (f === page.mainFrame()) continue;
    const t = await f.locator("body").innerText().catch(() => "");
    if (predicate(t, f)) return f;
  }
  return null;
}

async function fillAddressIfPresent(page) {
  if (!(await page.locator('input[name="addressLine"]').count())) return false;
  const manual = page.getByRole("button", { name: "Enter address manually" });
  if (await manual.count()) await manual.first().click();
  await page.locator('input[name="addressLine"]').fill("12 Sandbox Marg");
  await page.locator('input[name="city"]').fill("New Delhi");
  await page.locator('input[name="zipCode"]').fill("110001");
  await page.locator('input[name="state"]').fill("Delhi");
  const phone = page.locator('input[type="tel"]');
  if (await phone.count()) { await phone.first().fill(""); await phone.first().blur(); }
  await page.waitForTimeout(1200);
  await page.locator("button#step1").click();
  console.log("address submitted");
  return true;
}

async function fillCard(frame, name) {
  const card = frame.locator(cardSelector);
  if (!(await card.count())) throw new Error("card number input not found");
  await card.click();
  await card.press("Control+A");
  await card.pressSequentially("4576238912771450", { delay: 45 });
  await card.blur();
  const exp = frame.locator(expirySelector);
  await exp.click(); await exp.press("Control+A");
  await exp.pressSequentially("0632", { delay: 70 }); await exp.blur();
  const cvc = frame.locator(cvcSelector);
  await cvc.click(); await cvc.press("Control+A");
  await cvc.pressSequentially("123", { delay: 80 }); await cvc.blur();
  const nameInput = frame.locator("#dodo-full-name, #dodo-card-holder").first();
  if (await nameInput.count()) {
    await nameInput.click(); await nameInput.press("Control+A");
    await nameInput.pressSequentially(name, { delay: 25 }); await nameInput.blur();
  }
  const zip = frame.locator("#dodo-billing-zipcode, input[name=zipCode]").first();
  if (await zip.count()) { await zip.click(); await zip.press("Control+A"); await zip.pressSequentially("110001", { delay: 60 }); await zip.blur(); }
  const country = frame.locator("#dodo-billing-country").first();
  if (await country.count()) { if ((await country.inputValue()) !== "IN") await country.selectOption("IN"); }
}

async function waitEnabled(frame, timeoutMs = 30000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const disabled = await frame.evaluate(() => {
      const b = document.querySelector('[data-testid="pay-button"]');
      return b ? b.getAttribute("aria-disabled") : null;
    });
    if (disabled !== "true") return true;
    await frame.page().waitForTimeout(1000);
  }
  return false;
}

async function main() {
  const url = process.argv[2];
  const tag = process.argv[3] || "attempt";
  const name = process.argv[4] || "Quincy Adair Sandbox";
  const browser = await chromium.launch({ executablePath: CHROME, headless: true });
  const context = await browser.newContext({
    viewport: { width: 1440, height: 1400 }, locale: "en-IN", timezoneId: "Asia/Kolkata",
    userAgent: "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
  });
  const page = await context.newPage();
  const navs = [];
  const paymentIds = new Set();
  page.on("framenavigated", (f) => {
    if (f === page.mainFrame()) {
      navs.push(f.url()); console.log("nav:", f.url());
      const m = f.url().match(/(pay_[A-Za-z0-9]+)/); if (m) paymentIds.add(m[1]);
    }
  });
  page.on("response", (r) => {
    const u = r.url();
    let parsed;
    try { parsed = new URL(u); } catch { return; }
    const host = parsed.hostname.toLowerCase();
    const providerHost = host === "dodopayments.com" || host.endsWith(".dodopayments.com");
    const cashfreeHost = host === "cashfree.com" || host.endsWith(".cashfree.com");
    const providerApiPath = /^\/(payments|subscriptions|checkouts)(\/|$)/.test(parsed.pathname);
    if (((providerHost && providerApiPath) || cashfreeHost) && !/\.(js|css|png|svg|woff2?)$/.test(parsed.pathname)) {
      console.log("response:", r.status(), r.request().method(), u.slice(0, 220));
      const m = u.match(/(pay_[A-Za-z0-9]+)/); if (m) paymentIds.add(m[1]);
    }
  });

  await page.goto(url, { waitUntil: "domcontentloaded", timeout: 60000 });
  await page.waitForLoadState("networkidle", { timeout: 45000 }).catch(() => {});
  await page.screenshot({ path: path.join(__dirname, `${tag}-01-open.png`), fullPage: true });
  await fillAddressIfPresent(page);

  let payFrame = null;
  let mainPay = false;
  const deadline = Date.now() + 90000;
  while (Date.now() < deadline) {
    payFrame = await findFrameWith(page, (t) => /pay now/i.test(t) && /billing information/i.test(t));
    mainPay = (await page.locator("button#submit").count()) > 0 && /pay now/i.test(await page.locator("body").innerText().catch(() => ""));
    if (payFrame || mainPay) break;
    await page.waitForTimeout(1000);
  }
  if (!payFrame && !mainPay) {
    console.log("payment UI not found; text:\n", (await visibleText(page)).slice(0, 4000));
    throw new Error("payment UI not found");
  }
  console.log("layout:", payFrame ? "v2-iframe" : "v1-main");
  await page.screenshot({ path: path.join(__dirname, `${tag}-02-payment-ui.png`), fullPage: true });

  if (payFrame) {
    await payFrame.locator("button", { hasText: "Card" }).first().click();
    await page.waitForTimeout(1500);
    await fillCard(payFrame, name);
    const clientUrl = payFrame.url();
    const m = clientUrl.match(/(pay_[A-Za-z0-9]+)/); if (m) paymentIds.add(m[1]);
    const enabled = await waitEnabled(payFrame, 30000);
    console.log("v2 pay enabled:", enabled);
    console.log("values:", JSON.stringify(await payFrame.evaluate(() => Array.from(document.querySelectorAll("input,select")).map((i) => ({ aria: i.getAttribute("aria-label"), id: i.id, v: i.value, invalid: i.getAttribute("aria-invalid") })))));
    await page.screenshot({ path: path.join(__dirname, `${tag}-03-card-filled.png`), fullPage: true });
    if (!enabled) throw new Error("v2 Pay Now stayed disabled");
    await payFrame.locator('button[data-testid="pay-button"]').click();
  } else {
    const frame = await findFrameWith(page, (t) => /\bcard\b/i.test(t) && /upi/i.test(t));
    if (!frame) throw new Error("card frame not found");
    await frame.locator("button", { hasText: "Card" }).first().click();
    await page.waitForTimeout(1200);
    // Prefer the checkout's own Test Card helper, but fall back to direct entry.
    let usedAutofill = false;
    const helpers = page.locator("span", { hasText: "Test Card (For Indian customers only)" });
    if (await helpers.count()) {
      const helper = helpers.last();
      try {
        await helper.scrollIntoViewIfNeeded();
        await helper.click({ timeout: 5000 });
        const autofill = page.getByRole("button", { name: /autofill/i });
        if (await autofill.count()) { await autofill.first().click({ timeout: 5000 }); usedAutofill = true; }
      } catch (e) { console.log("helper/autofill unavailable:", e.message.split("\n")[0]); }
    }
    if (!usedAutofill) await fillCard(frame, name);
    console.log("v1 autofill used:", usedAutofill);
    console.log("values:", JSON.stringify(await frame.evaluate(() => Array.from(document.querySelectorAll("input")).map((i) => ({ aria: i.getAttribute("aria-label"), v: i.value })))));
    await page.screenshot({ path: path.join(__dirname, `${tag}-03-card-filled.png`), fullPage: true });
    await page.locator("button#submit").click();
  }
  console.log("clicked Pay");

  await page.waitForURL((u) => {
    let parsed;
    try { parsed = new URL(u); } catch { return false; }
    return parsed.hostname.toLowerCase() === "payments-test.cashfree.com"
      && parsed.pathname.startsWith("/subs-checkout/checkout/simulator/");
  }, { timeout: 90000 });
  console.log("simulator URL:", page.url());
  await page.screenshot({ path: path.join(__dirname, `${tag}-04-cashfree-simulator.png`), fullPage: true });
  console.log("SIM TEXT:\n", (await page.locator("body").innerText()).slice(0, 1500));

  await page.getByText("Simulate Success", { exact: true }).click();
  console.log("clicked Simulate Success");
  await page.waitForURL((u) => {
    let parsed;
    try { parsed = new URL(u); } catch { return false; }
    const host = parsed.hostname.toLowerCase();
    return host !== "cashfree.com" && !host.endsWith(".cashfree.com");
  }, { timeout: 90000 });
  console.log("left cashfree:", page.url());
  await page.waitForLoadState("domcontentloaded", { timeout: 30000 }).catch(() => {});
  await page.waitForTimeout(15000);
  const finalText = await page.locator("body").innerText().catch(() => "");
  console.log("FINAL URL:", page.url());
  console.log("FINAL TEXT:\n", finalText.slice(0, 4000));
  await page.screenshot({ path: path.join(__dirname, `${tag}-05-final.png`), fullPage: true });

  const record = { tag, name, final_url: page.url(), payment_ids: Array.from(paymentIds), navigations: navs, final_text: finalText.slice(0, 4000), finished_at: new Date().toISOString() };
  fs.writeFileSync(path.join(__dirname, `result-${tag}.json`), JSON.stringify(record, null, 2));
  await browser.close();
}
main().catch((e) => { console.error(e); process.exit(1); });
