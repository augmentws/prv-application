# Operator Analysis Framework and Custom Review Programs

Status: Phase 0 inventory and initial Phase 1 tools implemented. MCP clients can discover
matter and coding context, search and read documents, create a review batch from
previewed search hits, run the family coding preview, and launch and inspect existing
Analysis Tasks.

Prepared: 2026-12-13.

## 1. Context recovered from the design conversation

The product opportunity is to let an operator investigate a matter through conversation,
develop custom analysis code, inspect evidence and results, and retain useful work as
repeatable processing. The framework should understand application capabilities such as
collections, matters, batches, coding, analyses, and review programs through documented
interfaces. It should eventually integrate with other applications.

The direction discussed was:

- Start with application capabilities and MCP access, then add saved analyses, custom
  code, standard packages, custom review programs, and a second application integration.
- Treat MCP as an access interface. Persistence, program versioning, isolated execution,
  reproducibility records, and durable coordination are additional responsibilities.
- Separate the reusable code-development/execution service from application authority.
- Consider Cloudflare Artifacts for tenant code repositories and Modal for initial
  sandbox execution. Both are candidates requiring a technical and commercial spike.
  Agent Substrate is a possible later execution backend, not an initial dependency.
- Migrate selected existing analyses incrementally; retain authoritative domain services.
- Use a Foundry-inspired pattern: domain objects, supported functions/actions, versioned
  custom logic, and operator-facing workflows. Do not attempt to reproduce Foundry.
- Make review programs compose people, existing application operations, and custom
  analyses over time. They are more than scripts.

Family coding consistency is the first engineering slice. Confirm its operator value
alongside coding-source disagreement analysis and review coverage before broadening it.

## 2. Existing foundations and constraints

Repository inspection found concrete foundations in:

| Foundation | Source | Treatment |
| --- | --- | --- |
| Domain authorization | `app/authorization.py` | Remains authoritative; all adapters invoke it |
| Versioned Analysis Tasks | `app/analysis_tasks.py`, `app/models.py` | Extend or bind to these rather than inventing a second task catalog |
| Frozen input contracts | `app/analysis_input_manifests.py` | Reuse immutable, Artifact-backed document populations |
| Common execution attempts | `app/job_executions.py`, `WorkflowRun` | Reuse progress, attempts, cancellation, failure, and retry contracts |
| Review programs | `app/review_programs.py`, `app/review_workflow_templates.py` | Existing coordinator and domain records remain authoritative |
| DBOS orchestration | `app/workflows/review_programs.py` and other workflows | Coordinate durable application work through existing patterns |
| Artifact ownership | `artifact_service/` and artifact gateway | Own blobs, results, manifests, and lineage independently of Core |
| Browser tool integration | `web/src/hooks/use-webmcp-tool.ts` | Inspect its scope; do not equate a browser hook with a remotely authenticated MCP server |

Existing planning documents to reconcile:

- `docs/unified-job-execution-platform-plan.md`
- `docs/first-pass-review-program-automation-plan.md`
- `docs/privilege-review-program-plan.md`
- `docs/analysis-task-batch-sets-plan.md`
- `docs/analysis-result-comparison-artifact-implementation-plan.md`
- `docs/role-permission-content-access-implementation-plan.md`
- `docs/job-outcome-manifest-platform-plan.md`

These foundations exist but their completeness must be checked per adopted operation.
A planning document is not proof that every described feature is implemented.

Repository constraints apply throughout:

- Use tenant, client, and matter boundaries explicitly; “customer repository” is product
  shorthand, not a replacement for the tenancy model.
- FastAPI owns authentication, authorization, domain behavior, and audit.
- Core owns domain/control records; Artifact Service owns stored artifacts and its own DB.
- Keep the existing backend and React application in this repository. Initially add the
  separately deployable execution service here too; revisit source extraction in phase 6.
- Generate frontend API clients from OpenAPI. Never manually modify generated clients.
- No background worker may be started, restarted, or stopped by implementation tooling.
  Use bounded test commands. The user controls live worker startup and restart.
- Each implementation must state whether migrations are required and, when applicable,
  give the actual migration names and exact Pipenv deployment commands.

## 3. Target architecture and authority

```text
Embedded operator workspace / external MCP client
                 |
       Core application capability API
       authorization, audit, scope, actions
          |                     |
 Existing Analysis Tasks    Framework integration
 Review Programs / DBOS     versions, workspace/run bindings
          |                     |
          +----- child jobs -----+
                                |
                   Separate execution service
                   repository + sandbox adapters
                      |                 |
                Code repository    Isolated runtime
                                        |
                            Scoped application SDK/API
                                        |
                        Existing domain services

Results and manifests -> independent Artifact Service
```

The execution service owns development sessions, repository operations, environment
builds, sandbox lifecycle, and technical execution telemetry. It does not own matter
permissions, coding semantics, classifier lifecycle, or review-program transitions.

Core retains authoritative analysis definitions/runs and review-program records.
Framework records in the initial Core integration bind those records to immutable code
revisions and external execution handles. The execution service retains only the
technical state needed to execute and reconcile requests. Avoid two business-status
authorities. A later host application provides equivalent bindings through an adapter.

Existing `WorkflowRun` is the application-visible execution attempt, not a new generic
framework job table. Provider handles are attached to that attempt. A retry creates a
new attempt; changed inputs or configuration create a new logical run.

MCP tools and direct APIs call the same capability handlers. Do not proxy large
document populations through chat messages or force bulk processing through MCP calls.

### Trust and data contracts

1. A run freezes code commit, dependency lock and resolved image digest, adapter/API
   version, parameters, input manifest, relevant coding revisions, and model configuration.
2. Repeatable provenance is promised; byte-identical LLM output is not. Record provider
   response identities and nondeterministic components where available.
3. Sandbox access is short-lived and bound to tenant, initiating principal, application,
   scope, run, operations, and audience. Reauthorize delayed work and action execution.
4. Scope freezing never overrides later access revocation. Return explicit inaccessible
   input statuses or stop according to the run policy; never silently substitute data.
5. Generated code cannot access Core/Artifact databases, infrastructure credentials,
   internal control-plane endpoints, or unrestricted object-storage credentials.
6. Data reads are paginated or streamed. Bulk population and row-level results remain
   Artifact-owned. Logs and previews have size limits and redaction policies.
7. Repository tokens and data-access capabilities are distinct. Read-only execution
   receives only a pinned checkout; development writes go to an authorized branch.
8. Results are untrusted until schema, scope, identity, size, and lineage checks pass.
9. Application changes use existing authorized commands with idempotency and stale-state
   checks. Analysis completion does not itself publish coding.

## 4. Phase 0 — Inventory, contracts, and provider validation

### Outcome

A bounded first slice, an ownership map, and tested provider assumptions before committing
to a runtime or repository vendor.

### Work

- Inventory existing analyses, task types, review templates, tool handlers, permissions,
  job adapters, artifact schemas, and execution gaps. Classify each as expose, wrap,
  package, retain internally, or defer.
- Select three operator scenarios: read-only investigation, saved repeatable analysis,
  and analysis followed by batch creation. Choose one for end-to-end delivery.
- Specify versioned capability descriptors: schemas, permissions, scope kinds, read/write
  classification, asynchronous behavior, idempotency, limits, result types, and errors.
- Specify application adapter v1: capability discovery, context, delegated identity,
  read/action invocation, artifact references, execution status, and event delivery.
- Validate Artifacts using synthetic code: create/import, scoped tokens, clone, branches,
  push races, pinned checkout, export, deletion, quotas, pricing, service availability,
  residency, retention/backups, and support. No matter data in this spike.
- Validate candidate sandbox with synthetic inputs: startup, Python dependencies,
  CPU/memory/time limits, network policy, cancellation, provider outage, output export,
  teardown, and execution receipt reconciliation.
- Record architecture decisions and fallback paths. Keep a Git-compatible repository
  interface and a minimal execution-provider interface; avoid speculative abstraction.

### Deliverables and gate

Capability inventory, adapter schemas, first-slice acceptance cases, provider spike report,
and approved ownership decisions. Proceed when a synthetic pinned analysis runs and
returns a validated result through the intended boundary.

No production schema changes expected. Provider-account setup is separate from approval
to send production data to that provider.

### Initial capability inventory

| Capability | Existing entry point | First integration decision |
| --- | --- | --- |
| Matter and batch context | Matter routes and `get_review_batch` in `app/routers/review_batches.py` | Reuse Core context and its scope and assignment checks |
| Search | `execute_matter_search` in `app/routers/search.py` and the batch search route | Wrap the authorized search operation with bounded results and server-enforced batch filters |
| Document text | Core document access and `read_text_source` in `app/artifact_gateway.py` | Resolve the preferred authorized artifact, verify its hash, and return text in one bounded response |
| Family membership | `get_collection_item_grouping_snapshots` in `app/artifact_gateway.py` | Use tenant and client scoped Artifact reads for IDs from the selected batch, and group by collection and family ID |
| Human coding | `resolve_reviewer_coding_as_of` in `app/reviewer_coding.py` | Pin the current reviewer's canonical source and revision. Keep distinct visibility rules for future multi-source tools |
| Coding comparisons | `app/routers/coding_comparisons.py` and `app/review_batch_comparisons.py` | Wrap existing same-document comparisons for the disagreement scenario. Family consistency compares values across documents |
| Existing analysis execution | `app/routers/analysis_tasks.py` and the review batch run routes | Expose existing asynchronous commands and job receipts when the first scenario needs them |
| Explicit follow-up batch | `create_review_batch` and `EXPLICIT_DOCUMENTS` in `app/review_batches.py` | Reuse batch materialization with a selection preview and idempotency contract before exposing writes through MCP |
| Agent tooling | `app/agent_tools.py`, the agent runtime, and the browser tool hook | Reuse established capabilities where applicable. Core now serves the first authenticated external MCP tool |

### First executable contract

`GET /v1/matters/{matter_id}/review-batches/{batch_id}/reviewer-coding/family-consistency`
takes `metadata_definition_id` and an optional `reviewer_revision`. Core checks
`batch.review` and batch assignment and resolves the caller's own reviewer coding.
The initial implementation accepts a ready batch of at most 500 documents and one
single-value Boolean or enum field from its coding layout.

The response identifies the batch, field, coding source, and revision. It reports
batch coverage and flags families with at least two completed documents carrying
different values. It includes the document IDs and values behind each conflict.
Records with no known family and missing relationship data have separate counts.
The preview uses current Artifact grouping, so pinning a coding revision alone does
not guarantee historical family membership. A saved run will need frozen family
membership as well as a pinned coding revision.

### Provider documentation review

- Cloudflare documents a Workers Free tier for small Artifacts pilots and different
  limits for paid accounts. Use a synthetic code repository to test account access,
  short-lived tokens, checkout by exact revision, export, and deletion before adopting
  the provider. [Pricing](https://developers.cloudflare.com/artifacts/platform/pricing/),
  [limits](https://developers.cloudflare.com/artifacts/platform/limits/).
- Modal documents public outbound access as the default. Test a policy that allows
  only the intended application gateway and blocks other outbound destinations, using
  synthetic inputs. Also verify timeout, cancellation, and reconciliation in the target
  account. [Sandbox networking](https://modal.com/docs/guide/sandbox-networking),
  [outbound policies](https://modal.com/docs/guide/outbound-policies).

This documentation review establishes candidate capabilities. It leaves the live vendor
spikes and operator pilot open. Core's first read-only capability can be developed and
tested with local fixtures independently of those external accounts.

## 5. Phase 1 — Application capability API and MCP

The first workflow is available at Core's opt-in `/mcp` endpoint. The endpoint serves
stateless Streamable HTTP and verifies the application's access token on every request.
Clients can discover active matters, visible review batches, eligible coding fields, and
their own reviewer revision. Document search returns document references and excerpts.
Document reading returns text tied to a verified Artifact source. Both accept a
matter or review-batch scope. The analysis tools expose the task catalog, run progress,
classification and fact-development counts, and stored question-answering document
results. `start_analysis_task_run` uses the Core launch handlers and returns the durable
run ID for progress and results. The review-batch preview binds the selection to the
operator and confirmation reuses the existing batch workflow. Retrying confirmation
returns the same batch ID. The README covers setup and client instructions.
Interactive OAuth enrollment remains open.

### Outcome

An operator can ask an agent to complete useful work using existing application features.

### Implementation

- Add a small explicit capability registry backed by existing domain services. Describe
  requirements instead of exposing arbitrary Python functions or every REST endpoint.
- Initial reads: matter/context discovery, collection/batch inspection, document search,
  bounded text retrieval, coding schema/value inspection, task catalog, run status/results.
- Initial commands: run an existing authorized analysis and create a collection or batch
  from an explicit selection. Add commands only when needed by the first scenarios.
- Expose handlers via private API and authenticated MCP. Bind sessions and tool calls to
  the application's principal and tenant. Verify identity propagation and confused-deputy
  protections with the selected MCP authentication deployment.
- Use opaque resource references, bounded pagination, stable error codes, operation
  receipts, and asynchronous job handles. Never infer authorization from resource names.
- Add preview/commit semantics for consequential actions using existing preview patterns;
  preview binds intended scope and relevant resource revisions.
- Audit invocation identity, capability/version, effective scope, result/job identity,
  idempotency key, and application decisions without logging raw sensitive documents.

### Verification and gate

Run three real scenarios against a controlled fixture. Test tenant/client/matter access,
content restrictions, revoked membership, malicious identifiers, duplicate commands,
expired previews, pagination, and job-status visibility.

Gate: an agent completes the first investigation without direct DB access or unsupported
service calls. MCP and direct API produce equivalent authorization and command behavior.

### Rollout and schema

Internal operators first; explicit capability allowlist per integration. Reuse audit/job
records where sufficient. Add delegation/grant persistence only if required by the chosen
identity model; document migrations during implementation.

## 6. Phase 2 — Saved analyses using existing operations

### Outcome

Useful investigative procedures survive the conversation and can be rerun by an operator.

### Implementation

- Extend the existing Analysis Task/version/run model where compatible. Add a typed recipe
  definition or binding only after reviewing current task-version semantics.
- A recipe records parameter schema, allowed scope, capability versions, step bindings,
  output contract, cost limits, and author. Published versions are immutable.
- Limit recipes to a bounded supported step vocabulary. Defer arbitrary code and general
  loops. Reuse existing domain jobs for asynchronous steps.
- Resolve user-selected scope into an immutable input manifest and freeze applicable
  coding revisions. Dynamic searches resolve afresh only for a new run.
- Present draft, preview, publish, run, cancel, and rerun actions in the existing matter UI.
  Show parameters, input counts, exclusions, evidence links, progress, and outputs.
- Link every run to its existing `WorkflowRun` attempts and Artifact-owned results.
  Maintain user-access checks on saved definitions and historical results.

### Verification and gate

Save an analysis, end the conversation, rerun it from the UI, and demonstrate the recorded
version and scope. Test concurrent edits/publication, stale parameters, changed coding,
deleted inputs, missing evidence, cancellation, and failure/retry behavior.

Gate: an operator repeats a valuable investigation without reconstructing its procedure.

### Rollout and schema

Allow selected matter administrators to publish; reviewers consume permitted analyses.
Expect additive recipe/version bindings if current Analysis Tasks cannot represent them.
Do not create a second catalog or competing run lifecycle.

## 7. Phase 3 — Tenant code repositories and sandboxed custom analysis

### Outcome

An operator develops a new analysis through conversation, tests it on a sample, and saves
a runnable code version. Initial custom code has read-only domain access.

### Implementation

- Add a separately deployable execution service and provider adapters. Keep domain models
  and review orchestration out of this service; deploy independently from Core workers.
- Provision one tenant analysis repository initially, with stricter per-client/matter
  repositories when access boundaries require them. Git paths and branches do not provide
  matter isolation. Decide code-sharing rules explicitly before enabling tenant-wide use.
- Map application identity to repository access server-side. Never let the agent choose
  an arbitrary repository URL and have the service attach credentials to it.
- Develop in session branches. Use compare-and-swap branch updates; preserve rejected
  drafts. Publishing pins the accepted commit; execution never follows a mutable branch.
- Add a small Python SDK for context, paginated reads, input-manifest iteration, bounded
  authorized artifact reads, evidence references, and structured result emission.
- Define package manifest fields: entrypoint, parameter/input/output schemas, SDK range,
  dependency lock, declared capabilities, resource limits, and provenance metadata.
- Separate dependency build from execution. Lock versions, record image digest, restrict
  build secrets/network access, and execute without package-install privileges by default.
- Give the agent bounded edit/run/inspect tools. Show operator-readable approach, code
  diff, sample scope, errors, cost, and output preview before publishing.
- Add sandbox receipts, leases, heartbeats, timeout/cancel, orphan cleanup, and output
  reconciliation. A provider timeout after completion must not create duplicate outputs.
- Persist bulk results through Artifact Service using scoped output publication and
  independent validation; validate document IDs against the frozen input population.
- Route LLM calls through the approved application/provider gateway when required.
  Enforce token budgets and keep provider credentials outside untrusted code.

### Verification and gate

Test cross-tenant access, capability escalation, outbound restrictions, output forgery,
dependency failures, oversized logs, resource exhaustion, secret leakage, ambiguous
completion, cancellation, and repository push conflicts.

Gate: a non-engineer creates a useful new read-only analysis, saves it, and reruns its
exact code version against another authorized scope with complete provenance.

### Rollout and schema

Opt-in pilot with tenant budgets and a kill switch for new runs. Expected additions:
repository bindings, development sessions, immutable package-revision bindings, technical
execution handles, and grants as needed. Core stores control records; Artifact owns
output blobs. Provider removal must preserve exportable code and historical run receipts.

## 8. Phase 4 — Standard packages and controlled application actions

### Outcome

Existing and custom analyses share contracts; useful results can become explicit application
changes through supported commands.

### Implementation

- Wrap existing analyses first. Package portable logic only where the split is useful;
  retain classifier governance, coding publication, and infrastructure in domain services.
- First candidates: coding/family consistency, run comparisons, coverage summaries, and
  report generation. Evaluate each for stable input/output and evidence contracts.
- Publish maintained standard packages with version compatibility, fixtures, examples,
  release notes, and deprecation policy. Customer forks pin upstream versions; upgrades
  are explicit. Do not auto-merge code into approved customer analyses.
- Distinguish custom-code execution privileges from permission to change domain state.
  Enable allowlisted commands through a broker with application authorization.
- Define typed proposals: target resource, expected revision, proposed operation, reasons,
  evidence, expiry, and idempotency identity. Store large proposal populations as artifacts.
- Preview impacts, approve a bounded proposal, then execute through existing commands.
  Revalidate permissions and stale state at commit. Record partial outcomes and recovery.
- Support explicit administrator policy for limited automatic actions, such as creating
  review batches. Preserve existing human gates for coding promotion and model activation.

### Verification and gate

Run old and packaged paths against the same frozen fixtures. Investigate differences
before cutover. Test stale proposals, partial publication, duplicate delivery, revoked
approval, package upgrades, and cross-scope target injection.

Gate: one standard analysis is adopted without behavioral regression, and one custom
analysis creates an approved review batch with traceable, idempotent application effects.

### Rollout and schema

Shadow comparisons precede switching existing entry points. Keep old implementations
available during cutover. Extend current governance/action records where suitable; add
package-release/dependency/proposal records only where necessary.

## 9. Phase 5 — Custom review programs and durable coordination

### Outcome

An operator can assemble and publish a matter-bound program that combines analysis,
human review, and application actions, surviving waits and retries.

### Implementation

- Extend the existing Review Program/template model, child links, actions, events,
  completion reports, and stage attempts. Do not introduce a second program coordinator.
- Add declarative program definitions with typed nodes: existing analysis, custom package,
  selection/batch creation, review assignment, human decision, condition, bounded loop,
  report, and completion. Map nodes to existing authorized handlers.
- Compile drafts into an immutable validated plan. Check schema compatibility, capability
  requirements, approval gates, reachable completion, loop bounds, cost, and scope rules.
- Start with supported templates plus configurable steps; add free-form graph construction
  only after real programs establish the necessary semantics.
- Freeze a population per stage where required; explicitly distinguish fixed populations
  from new event-driven selections. Record family expansion and exclusions.
- Reuse durable short transitions and correlated child events. Deduplicate deliveries,
  handle out-of-order events, reconcile missed completions, and reject stale decisions.
- Wait for people in persisted program state, releasing execution resources. Reauthorize
  resumed work. Apply policy for a departed initiating operator or changed memberships.
- Pin program, analysis packages, model/task versions, and policies. Running instances do
  not change when a template is edited. Migration creates an explicit compatibility record.
- Add timers/escalations, safe cancellation, retry boundaries, and intentional partial
  completion. Notifications reflect durable state and never drive it.
- Extend UI to show stages, evidence, outstanding decisions, child runs, costs, and the
  exact consequences of each approval.

### First custom program

Select family population -> run consistency package -> preview candidate review batches
-> authorize batch creation -> assign human review -> await completion -> rerun comparison
against explicit reviewer revisions -> resolve or report remaining exceptions -> accept
completion report. No automatic authoritative coding publication.

### Verification and gate

Exercise worker/process interruption in an isolated test environment, duplicate/missing
events, long human waits, cancellation, changed access, superseded coding, and bounded
loop exhaustion. Assert child commands are not duplicated after ambiguous failures.

Gate: an operator completes a real multi-stage review program with a human wait, a failed
child retry, and an auditable completion report, without engineer-directed transitions.

### Rollout and schema

Pilot one constrained program type. Add program-definition/compiler bindings and extend
existing program records as needed. Preserve all existing first-pass and privilege program
invariants; run their regression suites before enabling new definition types.

## 10. Phase 6 — Reusable integration platform

### Outcome

A second application adopts the service through a supported adapter without adding domain
concepts to the execution core.

### Implementation

- Choose a genuinely different host workflow. An adjacent screen in Priv-View is not a
  sufficient test of portability.
- Version the adapter protocol and publish a conformance harness with synthetic examples.
  Include principal delegation, data paging, artifact access, commands, job receipts,
  events, error mapping, limits, and revocation.
- Map host domain runs and artifacts to framework technical receipts. Each host retains
  business-state authority and supplies its own durable coordination integration.
- Extract shared libraries or a separate repository only after the second integration
  identifies the stable boundary. Priv-View remains the first adapter.
- Add tenant administration, quotas, metering, concurrency fairness, retention, deletion,
  backup/restore, repo export, provider outages, and supported compatibility windows.
- Certify provider/adapter combinations. Add another sandbox provider only for a concrete
  isolation, cost, residency, or performance need.

### Verification and gate

Execute the same generic development/run lifecycle against both adapters. Verify each
host's permissions independently. Test provider loss, code export, retained result access,
tenant deletion subject to hold/retention policy, and restore reconciliation.

Gate: the second integration ships without host-specific conditionals in the execution
core and passes the adapter conformance suite.

## 11. Cross-phase delivery, measurement, and recovery

### Delivery order

Phase 0 -> phase 1 -> phase 2 -> phase 3 -> phase 4 -> phase 5 -> phase 6.
Provider spikes can overlap capability inventory. Existing review programs continue to
evolve independently; they need not wait for arbitrary custom code. Prioritize phase 4
wrappers earlier when needed to make phase 2 useful.

Do not commit calendar estimates until phase 0 establishes API gaps, provider constraints,
team capacity, and the first scenario. Track each phase as contract, backend, UI, tests,
pilot, and rollout work rather than a single broad ticket.

### Measures

- Operator task completion and time to a useful verified result.
- Saved-analysis reuse and engineering intervention per successful run.
- Evidence coverage, missing/excluded input counts, and operator corrections.
- Queue/start latency, run success, cancellation acknowledgement, and orphan count.
- Cost per useful analysis/program; tokens, compute, data egress, and retained artifacts.
- Action proposal acceptance, stale-state rejection, and duplicate-side-effect incidents.
- Package upgrade failures and regression differences against existing analyses.

Set numeric acceptance thresholds with the first pilot baseline rather than inventing
accuracy or latency targets before workloads are known.

### Failure and rollback policy

- Separate flags for discovery/MCP, saved recipes, custom execution, action execution,
  and program authoring; scope rollout per tenant and capability.
- Disable new work independently from draining or cancelling active work.
- Preserve approved versions and historical results through provider or UI rollback.
- Treat provider checkout/snapshot state as disposable; code commits, manifests, domain
  records, and validated artifacts are the recovery anchors.
- Preserve existing operation entry points until adoption and parity are demonstrated.
- Test failure cases at service boundaries; no claim of exactly-once external effects
  without idempotency and reconciliation at the authoritative application command.

## 12. Initial implementation backlog

1. Produce the capability inventory and reconcile existing plans with actual handlers.
2. Confirm first operator scenario and define expected evidence/result fixtures.
3. Write adapter/capability v1 contracts and authority/identity decisions.
4. Run synthetic repository and sandbox provider spikes.
5. Implement the first read-only capability handlers and authorization contract tests.
6. Expose those handlers through authenticated MCP and existing API contracts.
7. Add one asynchronous analysis invocation plus status/result inspection.
8. Add idempotent, previewed review-batch creation. Implemented for explicitly selected search hits.
9. Validate the complete investigation with an internal operator.
10. Publish the phase 2 schema/UI design using the verified Analysis Task extension point.

## 13. Plan verification and deployment note

The first Core preview uses existing batch, coding, and Artifact contracts and requires
no database migration or data update. Later implementation phases must declare their own
migration and deployment steps.
