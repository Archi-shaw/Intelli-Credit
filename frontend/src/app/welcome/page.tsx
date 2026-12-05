"use client";

import { useQueryClient } from "@tanstack/react-query";
import { FileSearch, GitCompareArrows, PlayCircle, Scale, ShieldCheck, FileText } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useState } from "react";

import { Button, Callout } from "@/components/ui/primitives";
import { api, errorMessage } from "@/lib/api";

const FEATURES = [
  { icon: FileSearch, title: "Evidence-backed extraction", body: "Figures from financial statements, GST returns and bank statements, each linked to its source page." },
  { icon: GitCompareArrows, title: "Cross-source reconciliation", body: "Potential discrepancies between books, GST filings and bank flows, surfaced for verification." },
  { icon: Scale, title: "Explainable risk scoring", body: "A transparent policy scorecard, the Five Cs, and policy-driven recommendations with stated assumptions." },
  { icon: FileText, title: "Credit Appraisal Memo", body: "PDF and DOCX memos rendered from saved records, for review by an authorised credit officer." },
];

/** Public landing page: open without an account. */
export default function WelcomePage() {
  const router = useRouter();
  const qc = useQueryClient();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const demo = async () => {
    setBusy(true);
    setError(null);
    try {
      await api.post("/auth/guest");
      qc.clear();
      router.push("/");
    } catch (e) {
      setError(errorMessage(e));
    } finally {
      setBusy(false);
    }
  };
  return (
    <div className="min-h-screen bg-background">
      <header className="mx-auto flex max-w-6xl items-center justify-between px-4 py-5 sm:px-6">
        <div className="flex items-center gap-2">
          <div className="grid size-9 place-items-center rounded-md bg-primary/10 text-primary"><ShieldCheck className="size-5" /></div>
          <span className="text-lg font-semibold">Intelli-Credit</span>
        </div>
        <nav className="flex items-center gap-2">
          <Button variant="ghost" asChild><Link href="/login">Sign in</Link></Button>
          <Button asChild><Link href="/register">Create account</Link></Button>
        </nav>
      </header>
      <main className="mx-auto max-w-6xl px-4 pb-16 sm:px-6">
        <section className="py-12 sm:py-20">
          <p className="text-sm font-medium uppercase tracking-wide text-primary">AI-assisted MSME credit assessment</p>
          <h1 className="mt-3 max-w-3xl text-3xl font-semibold leading-tight sm:text-5xl">Evidence-backed credit appraisal for Indian MSMEs.</h1>
          <p className="mt-5 max-w-2xl text-base text-muted-foreground sm:text-lg">
            Upload financial documents, get extracted figures with page references, reconciliation findings, an explainable risk
            assessment and a Credit Appraisal Memo — as decision support for a human credit officer.
          </p>
          {error && <Callout tone="danger" className="mt-6 max-w-xl">{error}</Callout>}
          <div className="mt-8 flex flex-wrap gap-3">
            <Button size="lg" onClick={demo} loading={busy}><PlayCircle />Explore the synthetic demo</Button>
            <Button size="lg" variant="outline" asChild><Link href="/register">Create a free workspace</Link></Button>
          </div>
          <p className="mt-3 text-xs text-muted-foreground">The demo is read-only and contains only fictitious borrowers. Your own workspace starts empty.</p>
        </section>
        <section className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
          {FEATURES.map(({ icon: Icon, title, body }) => (
            <div key={title} className="rounded-lg border bg-card p-5">
              <Icon className="size-5 text-primary" />
              <h2 className="mt-3 font-semibold">{title}</h2>
              <p className="mt-1 text-sm text-muted-foreground">{body}</p>
            </div>
          ))}
        </section>
        <Callout tone="warning" className="mt-10" title="Portfolio deployment">
          Runs on free tiers (Vercel Hobby, Supabase Free). It is a decision-support prototype, not a lending system: it does not approve or
          reject loans. Upload synthetic or redacted documents only — do not upload real customers&apos; financial records.
        </Callout>
      </main>
    </div>
  );
}
