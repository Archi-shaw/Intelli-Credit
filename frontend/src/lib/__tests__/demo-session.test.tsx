import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { renderHook, waitFor } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";

afterEach(() => { vi.restoreAllMocks(); vi.unstubAllEnvs(); vi.resetModules(); });

const ME = { user: { id: 2, email: "analyst@meridian.example", full_name: "Demo Credit Analyst" }, role: "analyst",
  organization: { id: 1, name: "Meridian Demo Bank (Synthetic)", slug: "meridian-demo", is_demo: true }, permissions: [] };

function json(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { "content-type": "application/json" } });
}

function wrapper() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return ({ children }: { children: ReactNode }) => <QueryClientProvider client={qc}>{children}</QueryClientProvider>;
}

async function loadSession(demo: boolean) {
  vi.stubEnv("NEXT_PUBLIC_DEMO_MODE", demo ? "1" : "");
  return import("@/lib/session");
}

describe("demo mode session", () => {
  it("signs a visitor in to the demo workspace when there is no session", async () => {
    let signedIn = false;
    const f = vi.spyOn(globalThis, "fetch").mockImplementation(async (url, init) => {
      if (String(url).endsWith("/auth/demo")) { signedIn = true; return json(200, { role: "analyst" }); }
      return signedIn ? json(200, ME) : json(401, { error: { code: "not_authenticated", message: "Sign in" } });
    });
    const { useMe, DEMO_MODE } = await loadSession(true);
    expect(DEMO_MODE).toBe(true);
    const { result } = renderHook(() => useMe(), { wrapper: wrapper() });
    await waitFor(() => expect(result.current.data?.user.email).toBe("analyst@meridian.example"));
    const demoCalls = f.mock.calls.filter(([u]) => String(u).endsWith("/auth/demo"));
    expect(demoCalls).toHaveLength(1);
    expect(JSON.parse(String(demoCalls[0][1]!.body))).toEqual({ role: "analyst" });
  });

  it("never signs in automatically outside demo mode", async () => {
    const f = vi.spyOn(globalThis, "fetch").mockImplementation(async () => json(401, { error: { code: "not_authenticated", message: "Sign in" } }));
    const { useMe } = await loadSession(false);
    const { result } = renderHook(() => useMe(), { wrapper: wrapper() });
    await waitFor(() => expect(result.current.error?.status).toBe(401));
    expect(f.mock.calls.some(([u]) => String(u).endsWith("/auth/demo"))).toBe(false);
  });
});
