"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Play } from "lucide-react";
import Link from "next/link";
import { useState } from "react";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import type { LegalTeamCandidatePage, LegalTeamDiscoveryRead, MatterEntityPage } from "@/generated/models";
import { coreApi } from "@/lib/api-client";

const PAGE_SIZE = 10;

export function LegalTeamDiscovery({ clientId, matterId, analysisId, canManage, outsideCounsel = false }: {
  clientId: string;
  matterId: string;
  analysisId: string;
  canManage: boolean;
  outsideCounsel?: boolean;
}) {
  const queryClient = useQueryClient();
  const [offset, setOffset] = useState(0);
  const endpoint = `/v1/matters/${matterId}/identity-analysis-jobs/${analysisId}/legal-team-discovery`;
  const modeQuery = outsideCounsel ? "?mode=outside_counsel" : "";
  const title = outsideCounsel ? "Outside counsel discovery" : "Legal team discovery";
  const runKey = ["legal-team-discovery", matterId, analysisId, outsideCounsel];
  const runQuery = useQuery({
    queryKey: runKey,
    queryFn: () => coreApi<LegalTeamDiscoveryRead | null>(`${endpoint}${modeQuery}`),
    refetchInterval: ({ state }) => ["QUEUED", "RUNNING"].includes(state.data?.status ?? "") ? 3000 : false,
  });
  const run = runQuery.data;
  const active = run?.status === "QUEUED" || run?.status === "RUNNING";
  const finished = run?.status === "COMPLETED" || run?.status === "COMPLETED_WITH_ERRORS";
  const candidates = useQuery({
    queryKey: [...runKey, run?.id, "candidates", offset],
    queryFn: () => coreApi<LegalTeamCandidatePage>(
      `${endpoint}/candidates?offset=${offset}&limit=${PAGE_SIZE}${outsideCounsel ? "&mode=outside_counsel" : ""}`,
    ),
    enabled: Boolean(finished && run?.candidate_count),
  });
  const pendingPeople = useQuery({
    queryKey: ["matter-entities", matterId, "proposed-people-count", run?.id],
    queryFn: async () => (await coreApi<MatterEntityPage>(
      `/v1/matters/${matterId}/entities?status=PROPOSED&entity_type=PERSON&limit=1`,
    )).total,
    enabled: finished,
  });
  const start = useMutation({
    mutationFn: () => coreApi<LegalTeamDiscoveryRead>(`${endpoint}${modeQuery}`, { method: "POST" }),
    onSuccess: (queued) => {
      queryClient.setQueryData(runKey, queued);
      setOffset(0);
      toast.success(`${title} queued`);
    },
    onError: (error) => toast.error(error instanceof Error ? error.message : `${title} could not be started`),
  });

  return (
    <div className="mt-4 space-y-3 border-t pt-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h3 className="text-sm font-semibold">{title}</h3>
          <p className="mt-1 text-sm text-muted-foreground">
            {outsideCounsel
              ? "Find lawyers from confirmed law firms using email participants and cited titles. Review their roles in Proposed Entities."
              : "Search the matter for legal rosters, titles, and signatures. Review sourced people and email matches in Proposed Entities."}
          </p>
        </div>
        {canManage && !runQuery.error ? (
          <Button variant="outline" disabled={active || start.isPending || runQuery.isPending} onClick={() => start.mutate()}>
            <Play aria-hidden="true" />{run?.status === "FAILED"
              ? outsideCounsel ? "Retry outside counsel discovery" : "Retry legal team discovery"
              : outsideCounsel ? "Find outside counsel candidates" : "Find legal team members"}
          </Button>
        ) : null}
      </div>
      {runQuery.error ? <p className="text-sm text-destructive">{title} status is unavailable.</p> : null}
      {active ? (
        <p role="status" className="text-sm text-muted-foreground">
          {run.current_stage === "EXTRACTING_ROLES" ? `Analyzing excerpts ${run.progress_completed} / ${run.progress_total}`
            : run.current_stage === "PUBLISHING_RESULTS" ? "Saving results and proposing people"
              : run.status === "QUEUED" ? "Queued" : "Searching matter documents"}
        </p>
      ) : null}
      {run?.failure_summary ? <p className="text-sm text-destructive">{run.failure_summary}</p> : null}
      {finished ? (
        <div className="space-y-3">
          <dl className="flex flex-wrap gap-x-6 gap-y-2 text-sm">
            <div><dt className="text-muted-foreground">Search matches</dt><dd>{run.matched_document_count.toLocaleString()}</dd></div>
            <div><dt className="text-muted-foreground">Documents selected</dt><dd>{run.selected_document_count.toLocaleString()}</dd></div>
            <div><dt className="text-muted-foreground">Cited roles</dt><dd>{run.candidate_count.toLocaleString()}</dd></div>
            <div><dt className="text-muted-foreground">New people proposed by this run</dt><dd>{run.proposed_count.toLocaleString()}</dd></div>
            {pendingPeople.data !== undefined ? (
              <div><dt className="text-muted-foreground">People awaiting review in this matter</dt><dd>{pendingPeople.data.toLocaleString()}</dd></div>
            ) : null}
          </dl>
          {run.failed_packet_count ? <p className="text-sm text-destructive">{run.failed_packet_count} excerpt groups could not be analyzed.</p> : null}
          <Button asChild variant="outline" size="sm">
            <Link href={`/app/clients/${clientId}/matters/${matterId}/entities/proposed?etype=PERSON`}>Review proposed people</Link>
          </Button>
          {candidates.error ? <p className="text-sm text-destructive">Cited roles could not be loaded.</p> : null}
          {candidates.data?.candidates.length ? (
            <>
              <ul className="divide-y rounded-md border">
                {candidates.data.candidates.map((candidate) => (
                  <li key={`${candidate.document_id}:${candidate.name}:${candidate.title}`} className="space-y-1 p-3 text-sm">
                    <p className="font-medium">{candidate.name} · {candidate.title}{candidate.organization ? ` · ${candidate.organization}` : ""}</p>
                    <p className="text-muted-foreground">{candidate.emails.length ? candidate.emails.join(", ") : "Email identity unresolved"}</p>
                    <blockquote className="text-muted-foreground">{candidate.quote}</blockquote>
                    <Link className="underline underline-offset-2" href={`/review/matters/${matterId}?document=${candidate.document_id}`}>{candidate.document_label}</Link>
                  </li>
                ))}
              </ul>
              {candidates.data.total > PAGE_SIZE ? (
                <div className="flex gap-2">
                  <Button variant="outline" size="sm" disabled={!offset} onClick={() => setOffset(offset - PAGE_SIZE)}>Previous</Button>
                  <Button variant="outline" size="sm" disabled={offset + PAGE_SIZE >= candidates.data.total} onClick={() => setOffset(offset + PAGE_SIZE)}>Next</Button>
                </div>
              ) : null}
            </>
          ) : null}
        </div>
      ) : null}
    </div>
  );
}
