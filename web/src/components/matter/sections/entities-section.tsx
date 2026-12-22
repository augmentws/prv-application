"use client";

import { useRouter } from "next/navigation";

import { EntitiesPanel, type EntitiesTab } from "@/components/entities/entities-panel";
import { IdentityAnalysisPanel } from "@/components/entities/identity-analysis-panel";
import { useMatter } from "@/components/matter/matter-context";
import { subtabClass } from "@/components/matter/sections/subtabs";
import { QueryError, TableLoading } from "@/components/query-state";
import { matterHref } from "@/lib/matter-routes";

const ENTITY_TABS = [
  { key: "directory", label: "Directory", section: "entities" },
  { key: "proposed", label: "Proposed", section: "entities-proposed" },
  { key: "identity-analysis", label: "Identity Analysis", section: "entities-identity-analysis" },
] as const;

export function EntitiesSection({ tab }: { tab: EntitiesTab | "identity-analysis" }) {
  const { clientId, matterId, permissionKeys, permissions } = useMatter();
  const router = useRouter();

  if (permissions.isPending) return <TableLoading />;
  if (permissions.error) return <QueryError message={permissions.error.message} />;
  // UI visibility only; the API enforces entity permissions on every request.
  if (!permissionKeys.has("entity.view")) return <QueryError message="You do not have permission to view entities in this matter." />;

  const canManage = permissionKeys.has("entity.manage");

  return <>
    <div className="mb-5 flex border-b" role="tablist" aria-label="Entity sections">
      {ENTITY_TABS.map(({ key, label, section }) => (
        <button key={key} type="button" role="tab" aria-selected={tab === key}
          onClick={() => router.push(matterHref(clientId, matterId, section))} className={subtabClass(tab === key)}>
          {label}
        </button>
      ))}
    </div>
    {tab === "identity-analysis"
      ? <IdentityAnalysisPanel key={matterId} clientId={clientId} matterId={matterId} canManage={canManage} />
      : <EntitiesPanel key={tab} clientId={clientId} matterId={matterId} tab={tab} canManage={canManage} canViewDocuments={permissionKeys.has("document.view")} />}
  </>;
}
