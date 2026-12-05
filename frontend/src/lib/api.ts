/**
 * API client. All requests go to the same origin (/api/v1/...) and are proxied to FastAPI by Next.js rewrites
 * (on Vercel: to NEXT_PUBLIC_API_BASE_URL), so the httpOnly session cookie stays first-party even though the API
 * runs on another *.vercel.app domain. Mutations carry the `x-ic-client` header that the backend requires for
 * cookie-authenticated requests (CSRF defence).
 */
export class ApiError extends Error {
  status: number;
  code: string;
  details: Record<string, unknown>;
  constructor(status: number, code: string, message: string, details: Record<string, unknown> = {}) {
    super(message);
    this.status = status;
    this.code = code;
    this.details = details;
  }
}

const BASE = "/api/v1";

async function request<T>(method: string, path: string, body?: unknown, init: RequestInit = {}): Promise<T> {
  const headers: Record<string, string> = { "x-ic-client": "web", accept: "application/json" };
  let payload: BodyInit | undefined;
  if (body instanceof FormData) {
    payload = body;
  } else if (body !== undefined) {
    headers["content-type"] = "application/json";
    payload = JSON.stringify(body);
  }
  let res: Response;
  try {
    res = await fetch(`${BASE}${path}`, { method, headers, body: payload, credentials: "same-origin", cache: "no-store", ...init });
  } catch {
    throw new ApiError(0, "network_error", "Unable to reach the server. Check your connection and try again.");
  }
  if (res.status === 204) return undefined as T;
  const text = await res.text();
  let data: unknown = undefined;
  try {
    data = text ? JSON.parse(text) : undefined;
  } catch {
    data = undefined;
  }
  if (!res.ok) {
    const err = (data as { error?: { code?: string; message?: string; details?: Record<string, unknown> } })?.error;
    if (res.status === 401 && typeof window !== "undefined" && !path.startsWith("/auth/")) {
      window.dispatchEvent(new CustomEvent("ic:unauthorized"));
    }
    throw new ApiError(res.status, err?.code ?? "http_error", err?.message ?? `Request failed (${res.status})`, err?.details ?? {});
  }
  return data as T;
}

export const api = {
  get: <T>(path: string) => request<T>("GET", path),
  post: <T>(path: string, body?: unknown) => request<T>("POST", path, body ?? {}),
  patch: <T>(path: string, body: unknown) => request<T>("PATCH", path, body),
  put: <T>(path: string, body: unknown) => request<T>("PUT", path, body),
  delete: <T>(path: string) => request<T>("DELETE", path),
  upload: <T>(path: string, form: FormData) => request<T>("POST", path, form),
};

/** URL for authorised file downloads (session cookie is sent automatically on same-origin GETs). */
export const fileUrl = (path: string) => `${BASE}${path}`;

export function errorMessage(e: unknown): string {
  if (e instanceof ApiError) return e.message;
  if (e instanceof Error) return e.message;
  return "Something went wrong.";
}

export interface UploadTarget {
  mode: "signed" | "multipart"; max_bytes: number;
  upload_url?: string; method?: string; headers?: Record<string, string>; ticket?: string; expires_at?: string;
}

/** Tells job drivers (useJobDriver) that new background work was queued. */
export const announceJobs = () => typeof window !== "undefined" && window.dispatchEvent(new CustomEvent("ic:jobs-queued"));

/**
 * Upload one document. With private Supabase Storage the browser sends the file straight to the bucket through a
 * short-lived signed URL (it never passes through a Vercel function, whose request bodies are capped at 4.5 MB),
 * then the API verifies and records it. With local storage it falls back to the multipart endpoint.
 */
export async function uploadDocument<T>(appId: number, file: File, category: string): Promise<T> {
  const target = await api.post<UploadTarget>(`/assessments/${appId}/documents/upload-url`, { filename: file.name, size: file.size, category });
  let result: T;
  if (target.mode !== "signed" || !target.upload_url || !target.ticket) {
    const form = new FormData();
    form.append("file", file);
    form.append("category", category);
    result = await api.upload<T>(`/assessments/${appId}/documents`, form);
  } else {
    let res: Response;
    try {
      res = await fetch(target.upload_url, { method: target.method ?? "PUT", headers: target.headers, body: file, credentials: "omit" });
    } catch {
      throw new ApiError(0, "storage_unreachable", "Could not reach file storage. Check your connection and try again.");
    }
    if (!res.ok) throw new ApiError(res.status, "storage_upload_failed", `File storage rejected the upload (${res.status}).`);
    result = await api.post<T>(`/assessments/${appId}/documents/complete`, { ticket: target.ticket });
  }
  announceJobs();
  return result;
}
