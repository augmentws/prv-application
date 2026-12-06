"use client";

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Play } from "lucide-react";
import Link from "next/link";
import { toast } from "sonner";

import { LegalTeamDiscovery } from "@/components/entities/legal-team-discovery";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import type {
  MatterIdentityAnalysisRead,
  MatterIdentityDomainDecisionCreate,
  MatterIdentityDomainRecommendationPage,
  MatterIdentityRecommendationRunRead,
} from "@/generated/models";
import { coreApi } from "@/lib/api-client";

function IdentityDomainReview({
  clientId,
  matterId,
  analysis,
  canManage,
}: {
  clientId: string;
  matterId: string;
  analysis: MatterIdentityAnalysisRead;
  canManage: boolean;
}) {
  const queryClient = useQueryClient();
  const runs = useQuery({
    queryKey: ["matter-identity-domain-recommendation-runs", matterId, analysis.id],
    queryFn: () => coreApi<MatterIdentityRecommendationRunRead[]>(
      `/v1/matters/${matterId}/identity-analysis-jobs/${analysis.id}/domain-recommendation-runs?limit=5`,
    ),
    refetchInterval: (query) => query.state.data?.some((run) => run.status === "QUEUED" || run.status === "RUNNING") ? 3_000 : false,
  });
  const latestRun = runs.data?.[0];
  const active = latestRun?.status === "QUEUED" || latestRun?.status === "RUNNING";
  const recommendations = useQuery({
    queryKey: ["matter-identity-domain-recommendations", matterId, analysis.id, latestRun?.id],
    queryFn: () => coreApi<MatterIdentityDomainRecommendationPage>(
      `/v1/matters/${matterId}/identity-analysis-jobs/${analysis.id}/domain-recommendation-runs/${latestRun?.id}/recommendations`,
    ),
    enabled: latestRun?.status === "COMPLETED",
  });
  const start = useMutation({
    mutationFn: () => coreApi<MatterIdentityRecommendationRunRead>(
      `/v1/matters/${matterId}/identity-analysis-jobs/${analysis.id}/domain-recommendation-runs`,
      { method: "POST" },
    ),
    onSuccess: () => {
      toast.success("Organization domain review queued");
      void queryClient.invalidateQueries({ queryKey: ["matter-identity-domain-recommendation-runs", matterId, analysis.id] });
    },
    onError: (error) => toast.error(error instanceof Error ? error.message : "Domain review could not be started"),
  });
  const decide = useMutation({
    mutationFn: (payload: MatterIdentityDomainDecisionCreate) => coreApi(
      `/v1/matters/${matterId}/identity-analysis-jobs/${analysis.id}/domain-recommendation-runs/${latestRun?.id}/decisions`,
      { method: "POST", body: JSON.stringify(payload) },
    ),
    onSuccess: (_result, payload) => {
      toast.success(payload.decision === "ACCEPTED" ? "Organization added to the entity directory" : "Candidate rejected");
      void queryClient.invalidateQueries({ queryKey: ["matter-identity-domain-recommendations", matterId, analysis.id, latestRun?.id] });
      void queryClient.invalidateQueries({ queryKey: ["matter-entities", matterId] });
      void queryClient.invalidateQueries({ queryKey: ["matter-entity-organizations", matterId] });
    },
    onError: (error) => toast.error(error instanceof Error ? error.message : "The candidate decision could not be saved"),
  });
  const candidateRows = recommendations.data?.recommendations ?? [];
  const pendingCandidates = candidateRows.filter((candidate) => !candidate.decision && !candidate.proposed_entity_id);
  const acceptedCandidateCount = candidateRows.filter((candidate) => candidate.decision === "ACCEPTED").length;
  const rejectedCandidateCount = candidateRows.filter((candidate) => candidate.decision === "REJECTED").length;
  const proposedCandidateCount = new Set(
    candidateRows
      .filter((candidate) => candidate.proposed_entity_id && (candidate.publication_status === "PROPOSED" || candidate.publication_status === "ALREADY_PROPOSED"))
      .map((candidate) => candidate.proposed_entity_id),
  ).size;
  const confirmedCandidateCount = new Set(
    candidateRows
      .filter((candidate) => candidate.proposed_entity_id && candidate.publication_status === "ALREADY_CONFIRMED")
      .map((candidate) => candidate.proposed_entity_id),
  ).size;

  return (
    <div className="mt-4 border-t pt-4">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h3 className="text-sm font-semibold">Organizations identified from domains</h3>
          <p className="mt-1 max-w-3xl text-sm text-muted-foreground">
            Review aggregate domain metadata for credible organizations. Recommendations are added to Proposed Entities for confirmation. A law-firm category is only a signal: it does not establish representation or make any document privileged.
          </p>
        </div>
        {canManage ? (
          <Button variant="outline" disabled={active || start.isPending} onClick={() => start.mutate()}>
            <Play aria-hidden="true" />
            {latestRun?.status === "QUEUED"
              ? "Domain review queued"
              : latestRun?.status === "RUNNING"
                ? "Domain review running"
                : latestRun
                  ? "Run domain review again"
                  : "Review domains"}
          </Button>
        ) : null}
      </div>
      {runs.isPending ? <p className="mt-3 text-sm text-muted-foreground">Loading domain-review status…</p>
        : runs.error ? <p className="mt-3 text-sm text-destructive">Domain-review status is unavailable.</p>
        : latestRun ? (
          <div className="mt-3 space-y-3">
            <div className="flex flex-wrap gap-x-5 gap-y-1 text-sm">
              <span><span className="text-muted-foreground">Status:</span> {latestRun.status.replaceAll("_", " ").toLowerCase()}</span>
              <span className="tabular-nums"><span className="text-muted-foreground">Domains reviewed:</span> {latestRun.processed_domain_count.toLocaleString()} / {latestRun.domain_count.toLocaleString()}</span>
              {latestRun.status === "COMPLETED" ? <span className="tabular-nums"><span className="text-muted-foreground">Candidates:</span> {latestRun.recommendation_count.toLocaleString()}</span> : null}
            </div>
            {latestRun.failure_summary ? <p className="text-sm text-destructive">{latestRun.failure_summary}</p> : null}
            {recommendations.isPending ? <p className="text-sm text-muted-foreground">Loading candidates…</p>
              : recommendations.error ? <p className="text-sm text-destructive">Candidates could not be loaded.</p>
              : recommendations.data ? (
                <div className="space-y-2">
                  <p className="text-xs text-muted-foreground">
                    {proposedCandidateCount.toLocaleString()} proposed · {confirmedCandidateCount.toLocaleString()} already confirmed · {pendingCandidates.length.toLocaleString()} legacy candidates · {acceptedCandidateCount.toLocaleString()} accepted · {rejectedCandidateCount.toLocaleString()} rejected
                  </p>
                  {proposedCandidateCount ? (
                    <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border bg-muted/30 p-3">
                      <p className="text-sm">{proposedCandidateCount.toLocaleString()} organization {proposedCandidateCount === 1 ? "proposal is" : "proposals are"} awaiting entity review.</p>
                      <Button asChild size="sm" variant="outline">
                        <Link href={`/app/clients/${clientId}/matters/${matterId}/entities/proposed`}>Review proposed entities</Link>
                      </Button>
                    </div>
                  ) : null}
                  {pendingCandidates.length ? (
                    <div className="divide-y rounded-md border">
                      {pendingCandidates.map((candidate) => (
                        <div key={candidate.domain} className="grid gap-3 p-3 lg:grid-cols-[minmax(0,1fr)_auto]">
                          <div className="min-w-0">
                            <div className="flex flex-wrap items-center gap-2">
                              <p className="font-medium">{candidate.organization_name}</p>
                              <Badge variant="outline">{Math.round(candidate.confidence * 100)}% confidence</Badge>
                            </div>
                            <p className="mt-1 text-sm"><span className="font-mono">{candidate.domain}</span>{candidate.canonical_domain !== candidate.domain ? ` → ${candidate.canonical_domain}` : ""}</p>
                            <p className="mt-1 text-sm text-muted-foreground">{candidate.rationale}</p>
                            {candidate.evidence_signals.length ? <p className="mt-1 text-xs text-muted-foreground">Signals: {candidate.evidence_signals.join(" · ")}</p> : null}
                          </div>
                          {canManage ? (
                            <div className="flex items-start gap-2">
                              <Button size="sm" disabled={decide.isPending} onClick={() => decide.mutate({ domain: candidate.domain, decision: "ACCEPTED", organization_name: candidate.organization_name })}>Accept organization</Button>
                              <Button size="sm" variant="ghost" disabled={decide.isPending} onClick={() => decide.mutate({ domain: candidate.domain, decision: "REJECTED" })}>Reject</Button>
                            </div>
                          ) : null}
                        </div>
                      ))}
                    </div>
                  ) : candidateRows.length ? (
                    <p className="text-sm text-muted-foreground">All recommended domains have been reviewed.</p>
                  ) : (
                    <p className="text-sm text-muted-foreground">No credible organizations were recommended from the domain metadata.</p>
                  )}
                </div>
              ) : null}
          </div>
        ) : <p className="mt-3 text-sm text-muted-foreground">Run this after Identity Analysis to create a reviewable candidate list.</p>}
      {runs.data?.some((run) => run.status === "COMPLETED") ? (
        <div key={analysis.id}>
          <LegalTeamDiscovery clientId={clientId} matterId={matterId} analysisId={analysis.id} canManage={canManage} />
          <LegalTeamDiscovery clientId={clientId} matterId={matterId} analysisId={analysis.id} canManage={canManage} outsideCounsel />
        </div>
      ) : null}
    </div>
  );
}

export function IdentityAnalysisPanel({ clientId, matterId, canManage }: {
  clientId: string;
  matterId: string;
  canManage: boolean;
}) {
  const queryClient = useQueryClient();
  const identityAnalyses = useQuery({
    queryKey: ["matter-identity-analyses", matterId],
    queryFn: () => coreApi<MatterIdentityAnalysisRead[]>(`/v1/matters/${matterId}/identity-analysis-jobs?limit=5`),
    refetchInterval: (query) => query.state.data?.some((job) => job.status === "QUEUED" || job.status === "RUNNING") ? 3_000 : false,
  });

  const startIdentityAnalysis = useMutation({
    mutationFn: () => coreApi<MatterIdentityAnalysisRead>(`/v1/matters/${matterId}/identity-analysis-jobs`, { method: "POST" }),
    onSuccess: () => {
      toast.success("Identity Analysis queued");
      void queryClient.invalidateQueries({ queryKey: ["matter-identity-analyses", matterId] });
    },
    onError: (error) => toast.error(error instanceof Error ? error.message : "Identity Analysis could not be started"),
  });

  const latestIdentityAnalysis = identityAnalyses.data?.[0];
  const identityAnalysisActive = latestIdentityAnalysis?.status === "QUEUED" || latestIdentityAnalysis?.status === "RUNNING";

  return (
    <section className="rounded-lg border bg-card p-4" aria-labelledby="identity-analysis-title">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h2 id="identity-analysis-title" className="font-semibold">Identity Analysis</h2>
          <p className="mt-1 max-w-3xl text-sm text-muted-foreground">
            Inventory email addresses and domains from structured matter metadata.
          </p>
        </div>
        {canManage ? (
          <Button variant="outline" disabled={identityAnalysisActive || startIdentityAnalysis.isPending} onClick={() => startIdentityAnalysis.mutate()}>
            <Play aria-hidden="true" />{identityAnalysisActive ? "Analysis running" : "Run Identity Analysis"}
          </Button>
        ) : null}
      </div>
      {identityAnalyses.isPending ? <p className="mt-3 text-sm text-muted-foreground">Loading recent analyses…</p>
        : identityAnalyses.error ? <p className="mt-3 text-sm text-destructive">Identity Analysis status is unavailable.</p>
        : latestIdentityAnalysis ? (
          <div className="mt-3 grid gap-2 text-sm sm:grid-cols-2 lg:grid-cols-5">
            <div><p className="text-xs font-medium uppercase tracking-wide text-muted-foreground">Status</p><p className="font-medium">{latestIdentityAnalysis.status.replaceAll("_", " ").toLowerCase()}</p></div>
            <div><p className="text-xs font-medium uppercase tracking-wide text-muted-foreground">Documents</p><p className="font-medium tabular-nums">{latestIdentityAnalysis.processed_document_count.toLocaleString()} / {latestIdentityAnalysis.total_document_count.toLocaleString()}</p></div>
            <div><p className="text-xs font-medium uppercase tracking-wide text-muted-foreground">With participants</p><p className="font-medium tabular-nums">{latestIdentityAnalysis.documents_with_participants_count.toLocaleString()}</p></div>
            <div><p className="text-xs font-medium uppercase tracking-wide text-muted-foreground">Email addresses</p><p className="font-medium tabular-nums">{latestIdentityAnalysis.identity_count.toLocaleString()}</p></div>
            <div><p className="text-xs font-medium uppercase tracking-wide text-muted-foreground">Domains</p><p className="font-medium tabular-nums">{latestIdentityAnalysis.domain_count.toLocaleString()}</p></div>
            {latestIdentityAnalysis.failure_summary ? <p className="sm:col-span-2 lg:col-span-5 text-destructive">{latestIdentityAnalysis.failure_summary}</p> : null}
          </div>
        ) : <p className="mt-3 text-sm text-muted-foreground">No Identity Analysis has been run for this matter.</p>}
      {latestIdentityAnalysis?.status === "COMPLETED" ? (
        <IdentityDomainReview clientId={clientId} matterId={matterId} analysis={latestIdentityAnalysis} canManage={canManage} />
      ) : null}
    </section>
  );
}
