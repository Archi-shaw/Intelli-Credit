import { expect, test } from "@playwright/test";
import path from "node:path";

import { ANALYST, login } from "./helpers";

/**
 * Browser OCR (serverless deployments have no server OCR engine): a scanned image and a scanned PDF are uploaded,
 * the API marks their pages "awaiting OCR", the page recognises them with PDF.js + Tesseract.js in this browser and
 * sends the text back, and extraction finishes with page-linked OCR text.
 *
 * Runs only when the API has no OCR engine (start it with OCR_PROVIDER=none, as on Vercel) — otherwise the server
 * reads the scans itself and the browser path is not exercised. Needs network access for the Tesseract.js engine.
 */
const FIXTURES = path.resolve(__dirname, "fixtures");

test("scanned documents are read by browser OCR", async ({ page }) => {
  const integrations = await (async () => {
    await login(page, ANALYST);
    return (await (await page.request.get("/api/v1/system/integrations")).json()) as { ocr: { active_engine: string | null; browser_ocr: boolean } };
  })();
  test.skip(integrations.ocr.active_engine !== null || !integrations.ocr.browser_ocr, "API has a server OCR engine");
  test.setTimeout(300_000);

  const company = await (await page.request.post("/api/v1/borrowers", { headers: { "x-ic-client": "web" },
    data: { name: `OCR Synthetic Traders ${Date.now().toString(36)}`, industry: "Trading", business_type: "Private Limited" } })).json();
  const assessment = await (await page.request.post("/api/v1/assessments", { headers: { "x-ic-client": "web" },
    data: { company_id: company.id, loan_type: "term_loan", requested_amount: 5000000, tenure_months: 36, purpose: "Synthetic OCR end-to-end test" } })).json();

  await page.goto(`/assessments/${assessment.id}?tab=documents`);
  await page.getByLabel("Document type").selectOption("financial_statements");
  await page.getByTestId("file-input").setInputFiles([path.join(FIXTURES, "scanned_profit_and_loss.png"), path.join(FIXTURES, "scanned_profit_and_loss.pdf")]);
  await expect(page.locator('[data-testid^="doc-row-"]')).toHaveCount(2);

  await expect.poll(async () => {
    const r = await page.request.get(`/api/v1/assessments/${assessment.id}/documents`);
    return (await r.json()).items.map((d: { processing_status: string }) => d.processing_status).join(",");
  }, { timeout: 240_000, intervals: [2000] }).toBe("completed,completed");

  const docs = (await (await page.request.get(`/api/v1/assessments/${assessment.id}/documents`)).json()).items;
  for (const d of docs) {
    expect(d.ocr_used).toBe(true);
    const ext = await (await page.request.get(`/api/v1/documents/${d.id}/extraction?include_text=true`)).json();
    expect(ext.pages[0].method).toBe("ocr");
    expect(ext.pages[0].page_number).toBe(1);
    expect(ext.pages[0].text).toMatch(/Revenue from operations/i);
    expect(ext.metrics.length).toBeGreaterThan(0);
  }
});
