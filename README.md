# Priv-View Application

Application with a FastAPI Core API, independent Artifact and Embedding services, and a Next.js web interface for administrators and end users.

## Included scope

- hierarchical tenants with one root tenant;
- bootstrapped root super administrator;
- bootstrapped, published Matter Definition Setup system agent;
- email/password login with tenant scope resolved server-side;
- signed JWT access and refresh tokens with refresh-token rotation;
- root-admin subtenant and subtenant-user creation;
- client creation with explicit creator `ADMIN` membership;
- matter creation with explicit creator `ADMIN` membership;
- automatic versioned `edrm-core` metadata definitions for every new matter;
- additional matter-level metadata-definition creation and validation;
- system, matter-wide, and personal metadata groups with per-user table/document visibility;
- tenant-wide and client-specific matter templates plus direct configuration cloning;
- durable DBOS jobs for adding collection documents to matters without copying artifacts;
- durable collection deletion with batched database cleanup and unshared object-store blob removal;
- matter overview document and distinct-custodian counts backed by Core data;
- immutable, typed matter-document metadata events with a transactionally maintained current-value projection;
- `ACTIVE`, `SUSPENDED`, and `ARCHIVED` persistence states;
- audit records for login and creation operations.

Document metadata values remain phase two. Client-level artifact collections and uploads are implemented separately by the Artifact Service; matter documents reference those collection items.

## Run locally with kind

The single-node `priv-view` cluster runs the web UI, Core API, DBOS worker,
PostgreSQL, MinIO, and OpenSearch. Core and the worker use embedded Artifact, Classification
and CPU Embedding implementations. Both processes share the downloaded model
files. Each loads the model into its own memory on first use. Core and Artifact
retain independent databases and migrations.

Install Docker (or a Docker-compatible Colima VM), kind, kubectl and OpenSSL.
Leave local ports 3000 and 8000 available. On macOS with Colima, start the
dedicated profile and select it for the current shell:

```bash
colima start priv-view --activate=false --cpus 4 --memory 16 --disk 80
export DOCKER_CONTEXT=colima-priv-view
```

From the repository root:

```bash
./scripts/kind-up
export KUBECONFIG="$PWD/.cache/kind/kubeconfig"
kubectl -n priv-view get pods,pvc
```

The first run downloads the container images and dependencies, creates
persistent volumes, migrates both databases, and bootstraps the administrator.
Rerun the same script after code or manifest changes. It rebuilds and loads
the images, reapplies migrations and reuses the cluster credentials and data.

Open [Priv-View](http://localhost:3000) and sign in as `admin@example.com`.
Read the generated initial password locally. After an administrator changes the sign-in email or resets the password in **Access control → Users**, use the updated credentials. Subsequent deployments preserve those changes.

```bash
kubectl -n priv-view get secret bootstrap -o jsonpath='{.data.BOOTSTRAP_SUPERUSER_PASSWORD}' | openssl base64 -d -A
echo
```

The [Core API documentation](http://localhost:8000/docs) includes the embedded
Artifact routes. Both published ports bind to loopback. Downloading the
embedding model on first use requires network access. Optional hosted agent
runs require provider settings on both Core and the worker.

For startup diagnostics:

```bash
kubectl -n priv-view get events --sort-by=.metadata.creationTimestamp
kubectl -n priv-view logs job/migrate
kubectl -n priv-view logs deployment/workflow-worker
```

`colima stop priv-view` pauses the VM and preserves the cluster volumes.
To resume, start the same Colima profile and rerun `./scripts/kind-up`.
For a clean reset, `kind delete cluster --name priv-view` deletes the cluster
and its PostgreSQL data, MinIO objects, search indexes and model cache.
Run that command with the same Docker context and project kubeconfig.

## Local setup with Compose

Install [uv](https://docs.astral.sh/uv/getting-started/installation/) and run
commands from the repository root. The project uses Python 3.11. CI and Docker
use uv 0.13.13. Linux installs use the CPU build of PyTorch.

If you already have a local setup, keep your existing `.env` and skip the copy
step. Stop services using the old environment before switching. To preserve it,
rename the existing `.venv` before running `uv sync --locked`. By default, sync
removes packages outside the lockfile.

Service settings read `.env` directly. For scripts that read environment variables
from the shell, use `uv run --env-file .env` or export the variables yourself.
Run tests with `uv run --locked pytest` without loading development credentials.

Use `uv add` or `uv add --dev` to change dependencies. Commit `pyproject.toml`
and `uv.lock` together.

```bash
cp .env.example .env
uv sync --locked
docker compose up -d postgres minio
uv run alembic upgrade head
uv run alembic -c artifact_alembic.ini upgrade head
uv run python -m app.bootstrap
uv run uvicorn app.main:app --reload
```

Maintenance, import, preprocessing, and developer commands are cataloged in
[`scripts/README.md`](scripts/README.md). The guide documents every runnable
script and internal importer module, including inputs, side effects, dry-run or
idempotency behavior, prerequisites, and uv examples.

Start the durable workflow worker in another terminal before creating matter document-import jobs:

```bash
uv run python -m app.workflow_worker
```

Keep that terminal open while jobs run. It reports worker startup, model loading,
embedding job and batch progress, per-document failures, and completion. Repeated
`GET .../embedding-jobs` lines in the Core API terminal are only the Jobs page
refreshing its status; they are not worker progress messages.

DBOS stores its workflow state in the `dbos` schema of `pvr-core`. The application stores its user-visible job and batch records in the normal Core schema.

`APP_ENV` defaults to `production`. In that mode every service refuses to start while its `JWT_SECRET`, `ARTIFACT_DELEGATION_SECRET`, `CLASSIFICATION_SERVICE_TOKEN`, or `EMBEDDING_SERVICE_TOKEN` is unset, shorter than the configured minimum, or still a development or placeholder value. There are no built-in secret or credential defaults: every required value must be set, and `.env.example` lists them all. Local development sets `APP_ENV=development` in `.env`, which additionally allows values beginning with `development-`. Docker Compose requires the four secrets to be defined in `.env` (it reads `.env` for the whole file, so define them even when starting only `postgres` and `minio`); generate values with `openssl rand -hex 32`. Compose publishes service ports on `127.0.0.1` only.

The root tenant is the system administration tenant and cannot contain clients, matters, or collections, so bootstrap does not provision artifact storage for it. Subtenants get their storage when they are created through the API.

Set a unique `JWT_SECRET` and change the bootstrap password in `.env` before running the bootstrap command. Bootstrap is idempotent for the configured root tenant, administrator, standard agents, and code-owned managed skills. Existing installations must rerun `uv run python -m app.bootstrap` after updating code-owned skill instructions or limits; restarting only the API or workflow worker does not publish a new persisted skill version. Bootstrap preserves explicitly configured resources while publishing changed standard definitions and updating their workflow bindings.

To run the standard agent through Google AI Studio, set `AGENT_DEFAULT_MODEL` to a `google:<model-id>` value and provide `GOOGLE_API_KEY`. The Core API and workflow worker must be restarted after changing their environment.

Evidence-first roles also accept OpenAI model IDs. To use Luna only for Privilege Review, provide `OPENAI_API_KEY` and set `AGENT_PRIVILEGE_EVIDENCE_EXTRACTION_MODEL=openai:gpt-6-luna`; ordinary Matter Definition evidence extraction continues to use `AGENT_EVIDENCE_EXTRACTION_MODEL`. OpenAI evidence extraction and adjudication use the OpenAI Batch API when batching is enabled; unsupported skill settings such as sampling temperature are omitted from OpenAI reasoning-model requests. The selected model is frozen when a run starts. The Core API and workflow worker must be restarted after changing model environment values.

All model requests share process-wide rate-limit buckets keyed by provider and model. The defaults (`MODEL_RATE_LIMIT_REQUESTS_PER_MINUTE=12` and `MODEL_RATE_LIMIT_INPUT_TOKENS_PER_MINUTE=200000`) stay below the Gemini developer free-tier limits. Set them to conservative values for the quota assigned to the configured provider project. A provider HTTP 429 pauses the shared bucket, honors `Retry-After` or structured provider retry guidance, and retries with bounded exponential backoff. These buckets coordinate concurrent calls within one process; deployments with multiple workflow-worker processes must divide the configured quota across those processes or provide a distributed limiter.

Typed first-pass decisions use the official TypeSafe SDK. Set `TYPESAFE_API_KEY` to enable the `jev` decision-engine adapter. `TYPESAFE_DEFAULT_MODEL` defaults to `jev-latest`; the timeout, concurrency, RPM, estimated TPM, and bounded 429 retry settings are listed in `.env.example`. The API key and optional endpoint are process configuration and are never copied into task versions or run snapshots.

Question-answering Analysis Task versions can instead select the OpenAI Decisions provider. Set `OPENAI_API_KEY` on the API and workflow-worker processes to enable it. The provider choice and public-beta `gpt-6-luna` model are pinned on the immutable task version, while credentials remain process configuration. OpenAI Decisions timeout, concurrency, RPM, estimated TPM, and retry controls are listed in `.env.example`.

Interactive API documentation is available at `http://127.0.0.1:8000/docs`; the OpenAPI document is available at `/openapi.json`.

By default, `ARTIFACT_MODE=embedded` mounts the Artifact Service routes in the Core API process while keeping Artifact tables in the separate `pvr-artifact` database. Every tenant receives a dedicated S3-compatible bucket. The local setup uses MinIO at `http://127.0.0.1:9000`, with its console at `http://127.0.0.1:9001`.

To run the same Artifact Service as a separate process, set `ARTIFACT_MODE=remote` on Core, point `ARTIFACT_BASE_URL` at the service, and start:

```bash
uv run uvicorn artifact_service.main:app --host 127.0.0.1 --port 8001
```

The Core API then proxies Artifact requests and supplies a short-lived, scope-limited delegation token. The standalone service never accepts a Core user access token directly. For the containerized split deployment, run `docker compose --profile split up --build`; Core listens on port 8000, Artifact on port 8001, OpenSearch on port 9200, and the workflow worker runs alongside them.

## Embedding service

Embedding inference uses one contract whether it runs inside a Core/worker process or as a standalone FastAPI service. The configured model loads lazily on the first embedding request.

The default local configuration is:

```text
EMBEDDING_MODE=embedded
EMBEDDING_PROVIDER=sentence_transformers
EMBEDDING_MODEL=voyageai/voyage-4-nano
EMBEDDING_DIMENSIONS=1024
EMBEDDING_DEVICE=auto
```

The locked dependency versions are intentionally compatible with the trusted
remote model implementation. Run `uv sync --locked` after pulling dependency
changes, then restart the workflow worker so it loads the updated libraries.

`EMBEDDING_MODEL`, `EMBEDDING_MODEL_REVISION`, dimensions, device, normalization, and batch limits are environment settings. Production deployments should pin a reviewed model revision when `EMBEDDING_TRUST_REMOTE_CODE=true`.

To run the service as a separate process, configure Core and the workflow worker with `EMBEDDING_MODE=remote`, set the same model and dimensions on both sides, and start:

```bash
uv run uvicorn embedding_service.main:app --host 127.0.0.1 --port 8002
```

The standalone API requires `Authorization: Bearer <EMBEDDING_SERVICE_TOKEN>`. Its `POST /v1/embeddings` endpoint accepts a list of document or query strings; `GET /v1/models/current` reports the configured model and whether it is loaded. The service has no database and never stores source text or vectors.

For a containerized service, run `docker compose --profile embeddings up --build embedding-api`. The container uses CPU by default and retains downloaded model files in the `pvr_embedding_models` volume. On an Apple Silicon development machine, native embedded execution can use the Mac accelerator and will generally be faster than Docker CPU execution.

Hosted Voyage inference uses the same durable matter-embedding job. Configure both the API and workflow-worker processes with:

```bash
EMBEDDING_MODE=remote
EMBEDDING_PROVIDER=voyage_api
EMBEDDING_MODEL=voyage-4-lite
EMBEDDING_DIMENSIONS=1024
EMBEDDING_QUERY_MODE=embedded
EMBEDDING_QUERY_MODEL=voyageai/voyage-4-nano
VOYAGE_API_KEY=pa-...
EMBEDDING_VOYAGE_TOKENS_PER_MINUTE=3000000
EMBEDDING_VOYAGE_REQUESTS_PER_MINUTE=2000
```

The default hosted mode groups chunks into real-time requests, runs up to `EMBEDDING_VOYAGE_REALTIME_CONCURRENCY` durable matter batches concurrently, applies a process-local TPM/RPM limiter, and retries rate-limit and transient server responses. This is the mode to use with standard or free credits.

`EMBEDDING_QUERY_MODEL` optionally separates semantic-search query inference from document embedding. The configuration above embeds documents through hosted `voyage-4-lite` while running `voyage-4-nano` locally with `input_type=query`. Both use the same configured dimensions and normalization. Set `EMBEDDING_QUERY_MODE=remote` and `EMBEDDING_QUERY_BASE_URL` to use the private embedding service instead of loading the query model in Core. Voyage 4 models share an embedding space; do not configure a query model from an incompatible model family.

After provider billing is enabled, `EMBEDDING_VOYAGE_BATCH_ENABLED=true` switches newly created jobs to Voyage's asynchronous Batch API. The workflow uploads JSONL, persists provider file and batch identifiers, sleeps durably while polling, joins unordered results through stable IDs, and stores the same idempotent `CHUNK_VECTOR_SET` artifacts. Provider progress is available at `GET /v1/matters/{matter_id}/embedding-jobs/{job_id}/batches`, and application cancellation requests cancellation of active provider batches. The standalone `scripts/voyage_embedding_harness.py` utility is retained for diagnostics; production jobs do not depend on it.

Matter administrators start generation from the matter **Jobs** tab or with `POST /v1/matters/{matter_id}/embedding-jobs`. The durable workflow freezes the current matter-document IDs into batches, chooses extracted text, OCR text, or a supported native text artifact, and creates two collection-item artifacts:

- `CHUNK_SET`: sentence-aware text chunks and source offsets in Parquet;
- `CHUNK_VECTOR_SET`: one configured-dimension vector per chunk in Parquet.

After embeddings complete, matter administrators can start a durable topic-clustering job from the matter **Jobs** tab. Automatic mode learns a topic count from a bounded chunk sample; fixed mode accepts an explicit topic count. The worker assigns documents in durable `MATTER_TOPIC_BATCH_SIZE` batches, runs up to `MATTER_TOPIC_ASSIGNMENT_CONCURRENCY` assignment batches concurrently, and then performs one checkpointed OpenSearch projection for the full frozen scope. Approved values are published to the selected facetable, multi-value metadata field. Replacement is the default and is recorded as `CLEAR` plus `ADD` metadata events rather than destructive updates.

Deterministic derivation keys make reruns idempotent. Existing artifacts for the same source and configuration are reused, while a changed source, chunking configuration, model revision, dimensions, or normalization setting creates a new derivation. Successful batches update the OpenSearch document with a nested `chunks` array. The first request may download and initialize the configured model.

The Search & Review workspace supports keyword, semantic, and hybrid retrieval.
Semantic search embeds the user's query with the same configured model and returns
the best matching chunk for each document. Hybrid search combines keyword and
vector ranks using reciprocal-rank fusion. Filters apply in every mode.

OpenSearch is a rebuildable matter-search projection. Matter creation, searchable field changes, and document imports write durable projection operations that the workflow worker applies asynchronously. The local Compose service runs a single OpenSearch 3.8 node with its security plugin disabled; production deployments must use TLS, credentials, and an environment-appropriate cluster topology.

## Web application

With the API running, start the web application in another terminal:

```bash
cd web
cp .env.example .env.local
pnpm install
pnpm dev
```

Open `http://127.0.0.1:3000`. The UI supports login, tenant selection and creation, tenant users, clients, client-level evidence collections, collection-item browsing, matters, automatically created default matter metadata, additional matter-level metadata definitions, search and review, the approval-gated Matter Definition agent workspace, and root administration of reusable versioned system agents. Next.js acts as a thin BFF and keeps access and refresh tokens in protected cookies.

## Phase-one API

| Method | Path | Authorization | Purpose |
|---|---|---|---|
| `POST` | `/v1/auth/login` | Public | Mint an access/refresh JWT pair |
| `POST` | `/v1/auth/refresh` | Refresh token | Rotate refresh token and mint a new pair |
| `POST` | `/v1/auth/logout` | Access token | Revoke the current session |
| `GET` | `/v1/auth/me` | Access token | Return the current user |
| `POST` | `/v1/tenants` | Root tenant `ADMIN` | Create a subtenant and its initial admin atomically |
| `GET` | `/v1/tenants` | Root tenant `ADMIN` | List tenants available to the root administrator |
| `GET` | `/v1/tenants/{tenant_id}` | Root or matching tenant `ADMIN` | Read a tenant |
| `POST` | `/v1/tenants/{tenant_id}/users` | Root or matching tenant `ADMIN` | Create a tenant `ADMIN` user |
| `PATCH` | `/v1/tenants/{tenant_id}/users/{user_id}/email` | Tenant user management | Change the sign-in email and revoke sessions |
| `POST` | `/v1/tenants/{tenant_id}/users/{user_id}/reset-password` | Tenant user management | Reset the password, clear lockout and revoke sessions |
| `GET` | `/v1/tenants/{tenant_id}/users` | Root or matching tenant `ADMIN` | List tenant users |
| `POST` | `/v1/tenants/{tenant_id}/clients` | Root or matching tenant `ADMIN` | Create a client |
| `GET` | `/v1/tenants/{tenant_id}/clients` | Root or matching tenant `ADMIN` | List clients |
| `POST` | `/v1/clients/{client_id}/matters` | Authorized `ADMIN` | Create a matter from the default profile, template, or cloned configuration |
| `GET` | `/v1/clients/{client_id}/matters` | Authorized `ADMIN` | List matters |
| `POST` | `/v1/clients/{client_id}/custodians` | Authorized `ADMIN` | Create client-level custodian metadata |
| `GET` | `/v1/clients/{client_id}/custodians` | Authorized `ADMIN` | List client-level custodians |
| `POST` | `/v1/matters/{matter_id}/metadata-definitions` | Authorized `ADMIN` | Create a field definition |
| `GET` | `/v1/matters/{matter_id}/metadata-definitions` | Authorized `ADMIN` | List field definitions |
| `POST` | `/v1/matters/{matter_id}/metadata-groups` | Authorized `ADMIN` | Create a personal or matter-wide metadata group |
| `GET` | `/v1/matters/{matter_id}/metadata-groups` | Authorized `ADMIN` | List available groups with effective user visibility |
| `PUT` | `/v1/matters/{matter_id}/metadata-groups/{group_id}/visibility` | Authorized `ADMIN` | Set the current user's table or document visibility |
| `POST` | `/v1/matters/{matter_id}/templates` | Authorized `ADMIN` | Save shared matter configuration as a template |
| `GET` | `/v1/clients/{client_id}/matter-templates` | Authorized `ADMIN` | List tenant and client templates available to a client |
| `POST` | `/v1/matters/{matter_id}/document-imports` | Authorized `ADMIN` | Queue a collection selection for durable addition to the matter |
| `GET` | `/v1/matters/{matter_id}/document-imports` | Authorized `ADMIN` | List recent matter jobs and progress |
| `POST` | `/v1/matters/{matter_id}/document-imports/{job_id}/cancel` | Authorized `ADMIN` | Cancel an active matter job |
| `GET` | `/v1/matters/{matter_id}/documents` | Authorized `ADMIN` | List matter links to source collection items |
| `GET` | `/v1/matters/{matter_id}/overview-counts` | Authorized `ADMIN` | Count linked documents and their distinct custodians without a search index |
| `POST` | `/v1/matters/{matter_id}/embedding-jobs` | Authorized `ADMIN` | Queue chunk and embedding generation for the matter |
| `GET` | `/v1/matters/{matter_id}/embedding-jobs` | Authorized `ADMIN` | List embedding job progress and history |
| `GET` | `/v1/matters/{matter_id}/embedding-jobs/{job_id}/batches` | Authorized `ADMIN` | Inspect local and hosted provider batch progress |
| `POST` | `/v1/matters/{matter_id}/embedding-jobs/{job_id}/cancel` | Authorized `ADMIN` | Cancel future embedding batches |
| `GET` | `/v1/matters/{matter_id}/documents/{document_id}/metadata-values` | Authorized `ADMIN` | Read current asserted metadata field states and values |
| `GET` | `/v1/matters/{matter_id}/documents/{document_id}/metadata-values/{definition_id}/events` | Authorized `ADMIN` | Read immutable value history and derived event states |
| `POST` | `/v1/matters/{matter_id}/documents/{document_id}/metadata-values/{definition_id}/events` | Authorized `ADMIN` | Append a typed metadata operation and resolve the current projection |

All authenticated requests use `Authorization: Bearer <access_token>`. Login requires `email` and `password`; the Core API derives tenant scope from the authenticated user's server-side assignment and includes it in the signed tokens. Passwords require at least 12 characters in this first implementation.

Only the `ADMIN` role is implemented in phase one. The schema keeps tenant, client, and matter assignments separate so a complete permission model can be added without changing resource ownership.

Metadata events and their affected `document_metadata_current` rows are written in the same Core transaction. The application command service—not a database trigger—enforces matter ownership, field type, cardinality, assertion policy, explicit event relationships, and deterministic resolution. The same transaction records the audit entry and creates a durable search-upsert operation; search indexing may finish asynchronously without becoming the source of truth.

## MCP API

Core serves a stateless Streamable HTTP MCP endpoint at `/mcp` when `MCP_ENABLED=true`.
Set it in the Core API environment before starting or redeploying the API. The default
host allowlist covers loopback names and addresses. If a proxy forwards a different
`Host`, set `MCP_ALLOWED_HOSTS` to a JSON array of the accepted values. Requests with
an `Origin` header must match `MCP_ALLOWED_ORIGINS`, which defaults to an empty list.
See the [MCP transport specification](https://modelcontextprotocol.io/specification/2025-11-25/basic/transports).

Point a Streamable HTTP MCP client at the Core URL, such as `http://127.0.0.1:8000/mcp`.
Configure it to send `Authorization: Bearer <Core access token>` on every request.
Use an access token from the existing Core login flow and refresh it through Core when
it expires. The initial integration supports clients that can supply bearer headers.
OAuth discovery and interactive sign-in from an MCP client are future work.

Use the tools in this order to run a family coding preview.

1. `list_review_matters` lists active matters the caller can view. `name_contains` is optional.
2. `list_review_batches` takes `matter_id` and lists the caller's visible batches.
   `name_contains` is optional here too.
3. `get_review_batch_coding_context` takes `matter_id` and `batch_id`. It returns the
   eligible coding fields and the caller's current reviewer revision. A null revision
   means the caller has yet to start reviewer coding in the application.
4. `preview_family_coding_consistency` takes `matter_id`, `batch_id`, and
   `metadata_definition_id`. Omitting `reviewer_revision` uses the caller's current
   revision. The structured result matches the REST preview.

For the first three tools, pass `next_after_id` back as `after_id` when another page
is available. `limit` defaults to 25 and can be set up to 100. Core checks matter
permissions and batch assignment on each call. The tools read only the caller's reviewer
coding and leave the review batch and coding untouched.

Use `search_documents` to find documents in a matter. Pass `matter_id` and a `query`,
and include `batch_id` to search only that review batch. Keyword search is the default.
Use `search_mode` to select `SEMANTIC` or `HYBRID` where embeddings are available.
Optional `filters` use Core's metadata filter syntax. For example, `{"field":"key_document",
"operator":"EQ","value":true}` limits results to documents marked as key documents.

Search returns document IDs, display fields, scores, and excerpts of up to 600 characters
when available. `limit` defaults to 10 and can be set up to 25. To page through a search,
keep the same scope, query, and filters, and pass `next_offset` back as `offset`. The
search window ends at 10,000 results. The result flags search timeouts and provides no
continuation for a partial result.

To make a review batch from selected search hits, call `preview_review_batch_creation`
with the matter ID, batch name, and 1 to 200 distinct `document_ids` in the desired
order. Pass the search's `batch_id` as `source_batch_id` for batch-scoped results.
Core checks document and source-batch access and returns the exact selection with
document labels and a signed preview token. Show the selection to the operator.

Once the operator approves it, call `confirm_review_batch_creation` with that
`preview_token` and `confirmed: true`. The response contains the `batch_id` and its
build status. Confirmation creates an explicit-document batch through the existing
workflow. Both tools require `batch.create` and `document.view`. A fresh confirmation
must arrive within 15 minutes of previewing. Retry a submitted confirmation with the
same token to recover the original batch ID, even after the preview expires.

Use `read_document_text` with the `matter_id` and `document_id` from a search hit.
Include the same `batch_id` if the search was scoped to a review batch. The tool checks
document access, batch assignment, and batch membership before reading the text.

The tool returns the verified text and its source artifact ID and SHA-256 in one response.
It uses the existing `AGENT_BATCH_CHAT_DOCUMENT_MAX_CHARACTERS` setting, which defaults
to 20,000. When the text is longer, the response contains the beginning and sets
`truncated` to `true`. Source artifacts are subject to `SEARCH_BODY_TEXT_MAX_BYTES`.

Use `list_analysis_tasks` with a `matter_id` to see task types, status, and published
versions. `list_analysis_task_runs` takes `matter_id` and `task_id` and shows scope,
status, progress, and available counts for question answering, classification, and fact
development. Pass `run_id` to check a specific run, or use `next_offset` to continue a
list. Fact-development runs retain their `analysis_task.run` permission requirement.

Use `start_analysis_task_run` with `matter_id`, `task_id`, and an `idempotency_key`
to queue an active Analysis Task. Supply `batch_id` for a ready review batch, or
omit it for whole-matter scope if the task permits it. Core uses the published
version or the batch's pinned version by default. Pass `task_version_id` to select
a version explicitly. Classification also requires a compatible completed
`embedding_job_id`. Fact development uses matter metadata and can add or update
matter facts.

Launching requires `analysis_task.view`. Core checks `batch.run_analysis` for review-batch
question answering and `analysis_task.run` for other launches. Batch launches also
require `batch.view` and access to the selected batch. The tool
returns `run_id`, status, scope, and the pinned task version ID. Use the run ID
with `list_analysis_task_runs` to follow progress. Reuse the same key for a retry
of the same launch to get the original run ID. Use a new key for a new run.

`get_question_answering_result` takes `matter_id`, `task_id`, `run_id`, and `document_id`.
It returns the stored answers, evidence, and recommendations for that document. The
output identifies the source artifact and task version. MCP exposes classification
and fact-development run counts through the status tool.

## Artifact API

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/v1/tenants/{tenant_id}/artifact-storage/ensure` | Provision or return the tenant bucket |
| `POST` | `/v1/tenants/{tenant_id}/clients/{client_id}/collections` | Create a client-level collection |
| `GET` | `/v1/tenants/{tenant_id}/clients/{client_id}/collections` | List client-level collections |
| `GET` | `/v1/collections/{collection_id}` | Read one client-level collection |
| `DELETE` | `/v1/collections/{collection_id}` | Queue durable removal of an unreferenced collection, its rows, and unshared blobs |
| `GET` | `/v1/collections/{collection_id}/deletion` | Read the latest deletion job for a collection |
| `GET` | `/v1/collection-deletions/{job_id}` | Read durable deletion progress and errors |
| `POST` | `/v1/collection-deletions/{job_id}/retry` | Resume a failed deletion from its remaining work |
| `POST` | `/v1/collections/{collection_id}/source-containers:upload` | Preserve an original `SOURCE_CONTAINER` such as CSV, MBOX, DAT, or ZIP |
| `POST` | `/v1/collections/{collection_id}/items:upload` | Upload one preprocessed collection item and its `NATIVE` artifact |
| `GET` | `/v1/collections/{collection_id}/search` | Search filenames and source paths with an exact total and pagination |
| `GET` | `/v1/collections/{collection_id}/search/facets/{facet}` | Load one self-excluding collection facet on demand |
| `GET` | `/v1/collections/{collection_id}/items` | Query items by custodian, type, filename, dates, hash, or size |
| `GET` | `/v1/collections/{collection_id}/custodians` | List custodians represented in a collection with item counts |
| `POST` | `/v1/collections/{collection_id}/selections` | Freeze query results or explicit item IDs for a durable workflow |
| `GET` | `/v1/collection-selections/{selection_id}/items` | Read a deterministic selection batch |
| `DELETE` | `/v1/collection-selections/{selection_id}` | Remove a temporary frozen selection |
| `GET` | `/v1/collection-items/{collection_item_id}` | Read item, email, custodian, and native-artifact metadata |
| `GET` | `/v1/artifacts/{artifact_id}` | Read artifact metadata |
| `GET` | `/v1/artifacts/{artifact_id}/lineage` | Read the artifact's source relationships |
| `GET` | `/v1/artifacts/{artifact_id}/content` | Stream the immutable artifact bytes |

The upload endpoints use `multipart/form-data`. Item uploads contain a binary `file` part plus a JSON `metadata` part. `source_item_id` is the idempotency key within a collection: retrying with the same bytes returns the existing item; changing the bytes produces a conflict. Files extracted by a dataset-specific client can reference the preserved source container using `source_container_artifact_id`, recording `EXTRACTED_FROM_CONTAINER` lineage.

Every collection item also exposes a canonical `file_date`. The Artifact Service derives it from the email sent date, the parent email date for attachments, or `source_modified_at` for a standalone collected file. The original source timestamps remain unchanged.

## Local dataset import client

The OpenAPI-driven Python importer lives in [`scripts/import_client`](scripts/import_client/README.md). Its base importer owns API orchestration and common preprocessing while dataset adapters own source-specific mapping. Initial adapters support the full Enron `file,message` CSV schema and EMC-2 MBOX/ZIP inputs; `top.csv` is the head-100 Enron CSV sample.

Inspect a dataset without changing server state:

```bash
uv run --env-file .env python -m scripts.import_client enron-csv --source ../enron/top.csv --dry-run
uv run --env-file .env python -m scripts.import_client emc2 --source ../EMC-2 --dry-run
```

## Checks

Q&A workflow and provider throttling, including multi-worker behavior, is documented in
[`docs/question-answering-throttling.md`](docs/question-answering-throttling.md).

```bash
uv run ruff check .
uv run pytest
uv run alembic check
uv run alembic -c artifact_alembic.ini check
```
