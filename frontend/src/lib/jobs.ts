"use client";

import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useRef, useState } from "react";

import { api } from "@/lib/api";
import type { Job } from "@/lib/types";

interface RunNext { mode?: "serverless" | "background"; outcome: string; job: Job | null }

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

/**
 * Serverless job coordinator. On Vercel there is no background worker: queued jobs (document extraction, CAM
 * generation) are executed one bounded step per request by POST /assessments/{id}/jobs/run-next, which runs the job
 * inside that request and returns when it is done. While `active` (something is pending) this hook keeps calling it
 * until nothing runnable is left, refreshing the affected queries after each step. State lives in PostgreSQL, so a
 * closed tab simply stops driving; the next visit (or the daily cron sweep) resumes the work.
 * With a background backend (local thread pool / Celery) the first call answers "background" and the hook stops.
 */
export function useJobDriver(appId: number, active: boolean, queryKeys: unknown[][]) {
  const qc = useQueryClient();
  const running = useRef(false);
  const background = useRef(false);
  const [tick, setTick] = useState(0);
  const keys = useRef(queryKeys);
  keys.current = queryKeys;

  useEffect(() => {
    const kick = () => setTick((t) => t + 1);
    window.addEventListener("ic:jobs-queued", kick);
    const timer = window.setInterval(kick, 30_000); // resume work whose lease expired (e.g. another tab closed)
    return () => { window.removeEventListener("ic:jobs-queued", kick); window.clearInterval(timer); };
  }, []);

  useEffect(() => {
    if (!active || running.current || background.current) return;
    running.current = true;
    let stopped = false;
    const refresh = () => keys.current.forEach((k) => qc.invalidateQueries({ queryKey: k }));
    (async () => {
      try {
        for (let i = 0; i < 50 && !stopped; i++) {
          const r = await api.post<RunNext>(`/assessments/${appId}/jobs/run-next`);
          refresh();
          if (r.mode === "background") { background.current = true; break; }
          if (!r.job) break;
          if (r.outcome === "busy" || r.outcome === "retrying") await sleep(3000);
        }
      } catch {
        await sleep(5000); // rate limited or offline: the 30 s tick retries
      } finally {
        running.current = false;
      }
    })();
    return () => { stopped = true; };
  }, [appId, active, tick, qc]);
}
