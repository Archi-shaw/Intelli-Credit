/**
 * Browser-side OCR for scanned documents on serverless deployments (no OCR engine fits in the Vercel Python bundle).
 * The original file is fetched through the authorised API download (a short-lived signed URL for this one object),
 * scanned PDF pages are rendered with PDF.js and recognised with Tesseract.js, and the per-page text is sent back to
 * POST /documents/{id}/ocr, which re-runs the normal extraction pipeline with the text linked to its page numbers.
 * Everything runs locally in the browser; Tesseract.js only downloads its engine and English model from a CDN.
 */
import { api, fileUrl } from "@/lib/api";

export interface OcrPage { page_number: number; text: string; confidence: number }

const PDFJS_VERSION = "4.10.38";

export async function recogniseDocument(docId: number, fileKind: string, pages: number[],
  onProgress: (message: string) => void): Promise<OcrPage[]> {
  onProgress("Downloading the original file…");
  const res = await fetch(fileUrl(`/documents/${docId}/file?inline=true`), { credentials: "same-origin" });
  if (!res.ok) throw new Error(`Could not download the document (${res.status}).`);
  const blob = await res.blob();

  onProgress("Loading the OCR engine…");
  const { createWorker } = await import("tesseract.js");
  const worker = await createWorker("eng");
  const out: OcrPage[] = [];
  try {
    if (fileKind === "image") {
      onProgress("Reading the image…");
      const { data } = await worker.recognize(blob);
      out.push({ page_number: 1, text: data.text, confidence: data.confidence });
    } else {
      const pdfjs = await import("pdfjs-dist");
      pdfjs.GlobalWorkerOptions.workerSrc = `https://cdn.jsdelivr.net/npm/pdfjs-dist@${PDFJS_VERSION}/build/pdf.worker.min.mjs`;
      const pdf = await pdfjs.getDocument({ data: new Uint8Array(await blob.arrayBuffer()) }).promise;
      for (const [i, n] of pages.entries()) {
        onProgress(`Reading scanned page ${n} (${i + 1} of ${pages.length})…`);
        const page = await pdf.getPage(n);
        const viewport = page.getViewport({ scale: 2 });
        const canvas = document.createElement("canvas");
        canvas.width = Math.ceil(viewport.width);
        canvas.height = Math.ceil(viewport.height);
        const ctx = canvas.getContext("2d");
        if (!ctx) throw new Error("Canvas is not available in this browser.");
        await page.render({ canvasContext: ctx, viewport }).promise;
        const { data } = await worker.recognize(canvas);
        out.push({ page_number: n, text: data.text, confidence: data.confidence });
        page.cleanup();
      }
      await pdf.destroy();
    }
  } finally {
    await worker.terminate();
  }
  return out;
}

export async function submitOcr(docId: number, pages: OcrPage[]) {
  return api.post(`/documents/${docId}/ocr`, { engine: "tesseract.js", pages: pages.map((p) => ({ ...p, text: p.text.slice(0, 50_000) })) });
}
