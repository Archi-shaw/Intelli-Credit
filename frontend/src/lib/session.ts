"use client";

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useRouter } from "next/navigation";
import { useCallback, useEffect } from "react";

import { api, ApiError } from "@/lib/api";
import type { Me } from "@/lib/types";

/**
 * Public portfolio demo (build with NEXT_PUBLIC_DEMO_MODE=1, API with DEMO_AUTO_LOGIN=true): visitors skip the
 * sign-in and sign-up pages and are signed in to the synthetic demo workspace automatically.
 */
export const DEMO_MODE = process.env.NEXT_PUBLIC_DEMO_MODE === "1";
export type DemoRole = "analyst" | "reviewer";

let demoSignIn: Promise<unknown> | null = null;

/** One demo sign-in at a time, however many requests discover the missing session together. */
export function signInDemo(role: DemoRole = "analyst"): Promise<unknown> {
  if (!demoSignIn) {
    demoSignIn = api.post("/auth/demo", { role }).finally(() => { demoSignIn = null; });
  }
  return demoSignIn;
}

async function fetchMe(): Promise<Me> {
  try {
    return await api.get<Me>("/auth/me");
  } catch (e) {
    if (DEMO_MODE && e instanceof ApiError && e.status === 401) {
      await signInDemo();
      return api.get<Me>("/auth/me");
    }
    throw e;
  }
}

export function useMe() {
  return useQuery<Me, ApiError>({ queryKey: ["me"], queryFn: fetchMe, staleTime: 60_000, retry: false });
}

export function useCan(permission: string): boolean {
  const { data } = useMe();
  return !!data?.permissions.includes(permission);
}

/** Redirects to /login whenever any API call reports an expired or missing session. */
export function useSessionGuard() {
  const router = useRouter();
  const qc = useQueryClient();
  useEffect(() => {
    const onUnauthorized = () => {
      if (DEMO_MODE) {  // session expired: start a new demo session in place instead of showing a sign-in page
        signInDemo().then(() => qc.invalidateQueries()).catch(() => {});
        return;
      }
      qc.clear();
      const next = typeof window !== "undefined" ? window.location.pathname + window.location.search : "/";
      router.replace(`/login?next=${encodeURIComponent(next)}`);
    };
    window.addEventListener("ic:unauthorized", onUnauthorized);
    return () => window.removeEventListener("ic:unauthorized", onUnauthorized);
  }, [router, qc]);
}

/** Demo mode: switch between the demo analyst and reviewer (replaces sign-out). */
export function useSwitchDemoRole() {
  const qc = useQueryClient();
  return useCallback(async (role: DemoRole) => {
    await api.post("/auth/demo", { role });
    await qc.resetQueries();  // refetch everything on screen under the new role
  }, [qc]);
}

export function useLogout() {
  const router = useRouter();
  const qc = useQueryClient();
  return useCallback(async () => {
    try {
      await api.post("/auth/logout");
    } catch {
      /* session may already be gone */
    }
    qc.clear();
    router.replace("/login");
  }, [router, qc]);
}
