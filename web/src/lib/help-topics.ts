export const helpTopics = {
  userAccounts: {
    title: "User account help",
    summary: "Learn how to change a sign-in email address or reset a local password.",
    href: "/docs/tenants-and-users#change-an-email-address-or-reset-a-password",
  },
  agents: {
    title: "Agent administration help",
    summary: "Learn how root administrators create, version, publish, suspend, and archive system agents.",
    href: "/docs/agents",
  },
  collections: {
    title: "Collections help",
    summary: "Learn how to browse, filter, and open imported evidence.",
    href: "/docs/collections",
  },
  documentCleaner: {
    title: "Document Cleaner help",
    summary: "Learn how Remove line, Remove block, and Replace rules work, with regex examples and safety guidance.",
    href: "/docs/document-cleaner",
  },
  metadata: {
    title: "Metadata definitions help",
    summary: "Learn how matter fields, groups, visibility, and reusable configuration work.",
    href: "/docs/metadata-definitions",
  },
  matterJobs: {
    title: "Matter jobs help",
    summary: "Learn how document selections are added to matters and how to follow background job progress.",
    href: "/docs/matter-jobs",
  },
  classification: {
    title: "Statistical classification help",
    summary: "Learn how admins configure classifiers, freeze training sets, build governed versions, and inspect scoring previews.",
    href: "/docs/statistical-classification",
  },
  facts: {
    title: "Facts help",
    summary: "Learn how facts are proposed, reviewed and confirmed, read as a timeline, and exported as CSV.",
    href: "/docs/facts",
  },
  entities: {
    title: "Entities help",
    summary: "Learn how people and organizations are proposed, confirmed, merged, and split, and how they connect to facts.",
    href: "/docs/entities",
  },
  matterSearch: {
    title: "Matter search help",
    summary: "Learn how matter indexes, searches, filters, facets, and rebuilds work.",
    href: "/docs/matter-search",
  },
  tokenUsage: {
    title: "Token usage help",
    summary: "Learn how matter token totals, cache metrics, model breakdowns, and usage-ledger entries are calculated.",
    href: "/docs/token-usage",
  },
  matterDefinition: {
    title: "Matter Definition help",
    summary: "Learn how to draft reviewer guidance, work with the setup agent, approve changes, and publish a revision.",
    href: "/docs/matter-definition",
  },
  matterReview: {
    title: "Search and review help",
    summary: "Learn how to search a matter, filter results, read documents, and update review coding.",
    href: "/docs/matter-search#search-and-review-workspace",
  },
  reviewBatches: {
    title: "Review batch help",
    summary: "Learn how frozen batches, assessment analyses, and batch-only diagnostic topics work.",
    href: "/docs/review-batches",
  },
  skills: {
    title: "Skills and workflow bindings help",
    summary: "Learn how managed skills are versioned and bound to code-owned workflow roles.",
    href: "/docs/skills-and-workflows",
  },
} as const;

export type HelpTopic = keyof typeof helpTopics;
