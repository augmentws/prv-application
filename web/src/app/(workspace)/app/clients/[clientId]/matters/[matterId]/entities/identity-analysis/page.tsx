import type { Metadata } from "next";

import { EntitiesSection } from "@/components/matter/sections/entities-section";

export const metadata: Metadata = { title: "Identity Analysis" };

export default function MatterIdentityAnalysisPage() {
  return <EntitiesSection tab="identity-analysis" />;
}
