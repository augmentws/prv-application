"use client";

import { useQuery } from "@tanstack/react-query";
import { AlertTriangle, ChevronDown, FileText, SearchCheck } from "lucide-react";
import Link from "next/link";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle, DialogTrigger } from "@/components/ui/dialog";
import type { LegalRoleCitation, LegalTeamCandidateRead, MatterEntityRead } from "@/generated/models";
import { coreApi } from "@/lib/api-client";

function Citation({ matterId, source }: { matterId: string; source: LegalRoleCitation }) {
  return (
    <div className="space-y-1.5 border-l-2 border-primary/30 pl-3">
      <blockquote className="whitespace-pre-wrap break-words">{source.quote}</blockquote>
      <Link
        className="inline-flex items-start gap-1.5 text-sm font-medium text-primary hover:underline"
        href={`/review/matters/${matterId}?document=${source.document_id}`}
        prefetch={false}
      >
        <FileText className="mt-0.5 size-4 shrink-0" aria-hidden="true" />
        {source.document_label}
      </Link>
    </div>
  );
}

function Confidence({ candidate }: { candidate: LegalTeamCandidateRead }) {
  const { confidence, document_count: count } = candidate;
  return (
    <span className="inline-flex flex-wrap items-center gap-2">
      <Badge variant={confidence === "high" ? "active" : confidence === "low" ? "accent" : "outline"}>
        {{ high: "High", medium: "Medium", low: "Low" }[confidence]} confidence
      </Badge>
      <span className="text-xs text-muted-foreground">{count} {count === 1 ? "document" : "documents"}</span>
    </span>
  );
}

function Explanation({ matterId, candidate }: { matterId: string; candidate: LegalTeamCandidateRead }) {
  return (
    <div className="space-y-4 text-sm leading-6">
      <p>{candidate.reasons.join(" ")}</p>
      {candidate.mode === "outside_counsel" ? (
        <p className="text-muted-foreground">The firm match does not establish whom the lawyer represents.</p>
      ) : null}
      {candidate.warnings.length ? (
        <div className="rounded-md border border-accent/40 bg-accent/5 p-3">
          <p className="flex items-center gap-2 font-semibold"><AlertTriangle className="size-4" aria-hidden="true" />Check before confirming</p>
          {candidate.warnings.map((warning) => <p key={warning}>{warning}</p>)}
        </div>
      ) : null}
      <div className="space-y-3">
        <h4 className="font-semibold">Supporting evidence</h4>
        {candidate.citations.map((source) => (
          <Citation key={`${source.document_id}:${source.quote}`} matterId={matterId} source={source} />
        ))}
      </div>
      {candidate.other_roles.length ? (
        <div className="space-y-3 border-t pt-3">
          <h4 className="font-semibold">Other matches for this name</h4>
          {candidate.other_roles.map((role, index) => (
            <div key={index} className="space-y-1">
              <p className="font-medium">{[role.title, role.organization].filter(Boolean).join(" · ")}</p>
              <Citation matterId={matterId} source={role} />
            </div>
          ))}
        </div>
      ) : null}
    </div>
  );
}

export function DiscoveryFinding({ matterId, candidate }: { matterId: string; candidate: LegalTeamCandidateRead }) {
  return (
    <details className="group mt-2">
      <summary className="flex cursor-pointer flex-wrap items-center gap-2 rounded-sm text-sm focus-visible:outline-primary">
        <ChevronDown className="size-4 transition-transform group-open:rotate-180" aria-hidden="true" />
        <span className="font-medium">{candidate.emails.length ? "Why suggested?" : "Why flagged?"}</span>
        <Confidence candidate={candidate} />
      </summary>
      <div className="mt-3"><Explanation candidate={candidate} matterId={matterId} /></div>
    </details>
  );
}

export function EntityEvidence({ entity }: { entity: MatterEntityRead }) {
  const evidence = useQuery({
    queryKey: ["legal-team-evidence", entity.matter_id, entity.id, entity.created_by_workflow_run_id],
    queryFn: () => coreApi<LegalTeamCandidateRead>(`/v1/matters/${entity.matter_id}/entities/${entity.id}/legal-team-evidence`),
    retry: false,
  });
  if (evidence.isPending) return <p role="status" className="text-sm">Loading evidence…</p>;
  if (evidence.error) return <p role="alert" className="text-sm text-destructive">The original evidence could not be loaded.</p>;
  const candidate = evidence.data;
  return (
    <div className="space-y-3 break-words text-sm">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="text-muted-foreground">
          {candidate.mode === "outside_counsel" ? "Outside counsel discovery" : "Legal team discovery"}
          {" · "}{new Date(entity.created_at).toLocaleDateString()}
        </p>
        <Confidence candidate={candidate} />
      </div>
      <div>
        <p className="font-semibold">{[candidate.name, candidate.title, candidate.organization].filter(Boolean).join(" · ")}</p>
        <p className="text-muted-foreground">{candidate.emails.join(", ")}</p>
      </div>
      <Explanation candidate={candidate} matterId={entity.matter_id} />
    </div>
  );
}

export function ProposalEvidence({ entity }: { entity: MatterEntityRead }) {
  return (
    <Dialog>
      <DialogTrigger asChild>
        <Button size="sm" variant="ghost" className="flex h-7 gap-1 px-0 text-xs text-primary" aria-label={`Why suggested? ${entity.display_name ?? entity.email}`}>
          <SearchCheck className="size-4" aria-hidden="true" />Why suggested?
        </Button>
      </DialogTrigger>
      <DialogContent className="max-w-2xl">
        <DialogHeader>
          <DialogTitle>Why suggested?</DialogTitle>
          <DialogDescription>Review the original role and identity match before confirming this person.</DialogDescription>
        </DialogHeader>
        <EntityEvidence entity={entity} />
      </DialogContent>
    </Dialog>
  );
}
