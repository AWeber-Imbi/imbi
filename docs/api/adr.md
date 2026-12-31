# Architecture Decision Records

This page documents the key architectural decisions made for Imbi. We use Architecture Decision
Records (ADRs)
as [described by Michael Nygard](http://thinkrelevance.com/blog/2011/11/15/documenting-architecture-decisions) to
capture important architectural choices and their rationale.

## What is an ADR?

An Architecture Decision Record (ADR) is a document that captures an important architectural decision made along with
its context and consequences. Each ADR describes:

- **Context**: The issue or requirement that prompted the decision
- **Decision**: The change or approach being proposed or adopted
- **Status**: Whether the decision is proposed, accepted, rejected, deprecated, or superseded
- **Consequences**: The positive and negative outcomes of the decision

## ADR Index

### Core Architecture

#### [ADR 0001: Record Architecture Decisions](adr/0001-record-architecture-decisions.md)

*Date: 2025-12-30 | Status: Accepted*

Establishes the practice of using Architecture Decision Records to document architectural decisions on this project,
following Michael Nygard's format.

**Key Points:**

- Lightweight ADR process adopted
- ADRs stored in version control alongside code
- Provides historical context for architectural choices

---

#### [ADR 0002: Authentication and Authorization Architecture](adr/0002-authentication-and-authorization-architecture.md)

*Date: 2025-12-30 | Status: Accepted*

Comprehensive design for Imbi's authentication and authorization system, including OAuth2/OIDC integration, JWT tokens,
API keys, and permission management.

**Key Decisions:**

- Graph database (originally Neo4j, since migrated to Apache AGE on PostgreSQL) for user and permission data (natural fit for permission inheritance)
- ClickHouse for audit logs (time-series optimized with automatic TTL)
- JWT tokens with revocation list (stateless with security)
- Argon2id for password hashing (modern, memory-hard algorithm)
- Hybrid RBAC + resource-level permissions (flexible and powerful)
- FastAPI dependency injection for authorization (not middleware)
- Dual authentication for services (JWTs and API keys)

**Authentication Methods:**

- Local username/password
- OAuth2 (GitHub, Google, Generic OIDC)
- JWT tokens for API access
- API keys for service-to-service communication

---

#### [ADR 0003: Email Sending Architecture](adr/0003-email-sending-architecture.md)

*Date: 2026-01-01 | Status: Accepted*

Design for transactional email system supporting password reset, welcome emails, email verification, and security
alerts.

**Key Decisions:**

- Direct SMTP using Python's `smtplib` (no vendor lock-in)
- Templates stored in source code (version control, code review)
- FastAPI BackgroundTasks for async delivery (simple, no infrastructure)
- Exponential backoff retry with dead letter queue
- Mailpit for development testing (web UI, SMTP server in Docker)
- ClickHouse for email audit logs (1-year retention)
- Jinja2 with dual HTML/text templates (accessibility)
- Table-based layout with inline CSS (email client compatibility)

**Email Types:**

- Password reset
- Welcome messages
- Email verification
- Security notifications

#### [ADR 0004: Phase 5 Authentication Enhancements](adr/0004-phase-5-authentication-enhancements.md)

*Date: 2026-01-01 | Status: Accepted*

Seven security and usability enhancements to the authentication system, addressing gaps identified after Phase 4
completion.

**Key Enhancements:**

1. **Token Revocation**: Implement actual logout (complete Phase 2 TODO)
2. **OAuth Token Encryption**: Encrypt provider tokens using Fernet
3. **Rate Limiting**: Using slowapi library to prevent brute force
4. **API Keys**: Full-featured API keys with scopes and usage tracking
5. **Session Management**: Enforce max concurrent sessions setting (not implemented; the limit helpers were removed)
6. **MFA/2FA**: TOTP-based multi-factor authentication with backup codes
7. **Token Rotation**: Rotate refresh tokens on every use (security best practice)

**Security Improvements:**

- OAuth tokens encrypted at rest (Fernet symmetric encryption)
- Token revocation on logout (immediate invalidation)
- Rate limiting on auth endpoints (5/min login, 10/min refresh, etc.)
- MFA support with TOTP and backup codes
- Refresh token rotation (detects token theft)
- Session limits (prevent session hijacking); not implemented

**API Keys:**

- Format: `ik_<32 hex characters>_<secret>` for easy identification
- Scoped permissions (least privilege)
- Usage tracking in ClickHouse
- Rotation support
- Expiration enforcement

---

#### [ADR 0005: File Upload Storage Architecture](adr/0005-file-upload-storage-architecture.md)

*Date: 2026-02-06 | Status: Accepted*

Design for general-purpose file upload system backed by S3-compatible storage, supporting icons, avatars, and documents
for all Node-based entities.

**Key Decisions:**

- S3-compatible object storage with aioboto3 for async operations
- LocalStack for development (full AWS API emulation)
- Apache AGE (PostgreSQL) for upload metadata (consistent with all other entities)
- Presigned URL redirects (307) for efficient file serving
- Pillow for thumbnail generation, filetype for magic-byte validation
- WEBP thumbnails at 256x256 max, maintaining aspect ratio

**Upload Features:**

- Content type validation with magic-byte verification
- Configurable size limits (default 50 MB)
- Automatic thumbnail generation for raster images
- Permission-based access control (upload:create, upload:read, upload:delete)

---

#### [ADR 0006: Project Identity and Multi-Type Support](adr/0006-project-identity-and-multi-type.md)

*Date: 2026-02-13 | Status: Accepted*

Replaces single-type, slug-keyed project identity with a Nano-ID primary key and many-to-many project type relationships, enabling stable URLs and natural blueprint composition.

**Key Decisions:**

- Nano-ID (21-char URL-safe) as the canonical project identifier
- Many `Project -[:TYPE]-> ProjectType` relationships (was: single)
- Blueprint aggregation across all of a project's types, merged by priority
- API paths shift from `/projects/{type_slug}/{slug}` to `/projects/{id}`

---

#### [ADR 0007: Relationship Blueprints](adr/0007-relationship-blueprints.md)

*Date: 2026-02-20 | Status: Accepted*

Extends the blueprint system to relationships (edges), so admins can add custom properties to `[:DEPLOYED_IN]` and other edges without code changes.

**Key Decisions:**

- `kind: 'node' | 'relationship'` discriminator on `Blueprint`
- Relationship blueprints declare `(source, edge, target)` triple
- Edge properties become data-driven, mirroring the node-blueprint model

---

### Plugin Platform

#### [ADR 0008: Plugin System Architecture](adr/0008-plugin-system-architecture.md)

*Date: 2026-04-27 | Status: Accepted*

Establishes Imbi as a SaaS IDP with a stable, versioned plugin model. Plugins are standalone Python packages discovered via entry points; capabilities are stored as `Plugin` graph nodes linked to a shared `ThirdPartyService` (now `Integration`).

**Key Decisions:**

- `imbi.plugins` entry-point group; manifests are `ClassVar`s on handler classes
- `ThirdPartyService` + `ServiceApplication` + `Plugin` triplet in the graph
- One service record can back multiple capabilities (`aws-ssm`, `aws-cloudwatch-logs`, `aws-iam-ic`)
- Project-type and per-project `USES_PLUGIN` edges with explicit overrides
- Plugin types grow incrementally (`configuration`, `logs`, then `identity`, `deployment`)

---

#### [ADR 0009: Database-Driven OAuth Provider Configuration](adr/0009-database-driven-oauth-providers.md)

*Date: 2026-04-30 | Status: Accepted*

Moves OAuth provider configuration (Google, GitHub, OIDC) from `IMBI_AUTH_OAUTH_*` environment variables into the graph database, manageable via the admin UI.

**Key Decisions:**

- New `OAuthProvider` node with Fernet-encrypted `client_secret_encrypted`
- 30-second TTL cache keyed by slug, invalidated on writes
- New admin endpoints gated by `oauth-providers:read|write` permissions
- Per-provider env vars deleted; `oauth_auto_link_by_email` / `oauth_auto_create_users` remain

---

#### [ADR 0010: Identity Plugin Architecture](adr/0010-identity-plugin-architecture.md)

*Date: 2026-05-05 | Status: Accepted*

Adds a third plugin type — `identity` — for backends where caller identity matters (AWS IAM IC, GitHub, generic OIDC). Other plugin types declare `identity_plugin_id`; the API materializes per-user credentials at call time.

**Key Decisions:**

- `identity` plugin type alongside `configuration` and `logs`
- Per-user `IdentityConnection` node with Fernet-encrypted tokens, scoped to `(User, Plugin)`
- Identity plugins can double as login providers (`used_as_login: bool`)
- First-party identity entry points in `imbi-plugin-aws`, `imbi-plugin-github`, `imbi-plugin-oidc`

---

#### [ADR 0011: Graph-Based Project Scoring](adr/0011-graph-based-project-scoring.md)

*Date: 2026-04-15 | Status: Accepted*

Replaces v1's fact-based scoring with a blueprint-aware, graph-driven scoring policy model. Attribute policies ship first; event policies are deferred until the integration ingestion path is settled.

**Key Decisions:**

- `ScoringPolicy` node with `value_score_map` or `range_score_map`
- Effective-attribute-set + optional `TARGETS → ProjectType` for policy selection
- Materialized `Project.score`, history in ClickHouse (`score_history` + `score_latest` MV)
- Valkey Streams queue with per-project debounce for async recomputation
- CH-before-AGE write ordering for durable history

---

#### [ADR 0012: Plugin Manifest Third-Party Service Template](adr/0012-plugin-manifest-service-template.md)

*Date: 2026-05-05 | Status: Accepted*

Plugin manifests declare a `third_party_service` template and an embedded icon asset; install-time auto-provisions the `ThirdPartyService`, dedupes capabilities from the same package, and stops re-entering vendor boilerplate.

**Key Decisions:**

- `PluginManifest.third_party_service` and `PluginIcon` (via `importlib.resources`)
- One service record per template ID; multi-entry-point packages dedup
- Manifests carry no secrets; `ServiceApplication` is still operator-supplied
- Re-install preserves operator edits; opt-in "managed by manifest" mode

---

#### [ADR 0013: Deployment Plugin Type](adr/0013-deployment-plugin-type.md)

*Date: 2026-05-08 | Status: Accepted*

Adds a fourth plugin type — `deployment` — so the release-train UI can trigger workflows, draft AI release notes, and record deployments end-to-end against any plugin-supported backend.

**Key Decisions:**

- `deployment` plugin type with a small protocol (list refs/commits, trigger, tag/release)
- Separate `github-deployment` entry point alongside the `github` identity plugin
- `workflow_dispatch` with `{environment, ref}` inputs as the v1 trigger
- Deploys run as the human via `identity_plugin_id`
- Anthropic client in `imbi-common` for server-side release-note drafting

---

#### [ADR 0014: Generic Plugin-Entity CRUD Abstraction](adr/0014-generic-plugin-entity-abstraction.md)

*Date: 2026-05-06 | Status: Accepted*

Replaces hand-coded per-plugin entity routers (e.g., `aws_accounts.py`) with a generic CRUD surface driven by `vertex_labels` / `edge_labels` declared in plugin manifests.

**Key Decisions:**

- Generic `/admin/plugins/{slug}/entities/{label}` routes mounted once
- Edge endpoints for plugin-declared `(source, edge, target)` triples
- Manifest-driven admin UI consuming JSON Schemas
- The AWS-specific code was migrated in place; no URL compatibility was kept (pre-release)

---

### Operations & Integrations

#### [ADR 0015: CycloneDX 1.7 as the SBoM Standard](adr/0015-cyclonedx-1.7-sbom-standard.md)

*Date: 2026-05-27 | Status: Accepted*

Standardizes the SBoM spec version accepted on `PUT .../releases/{id}/sbom` and the recommended producer for build CI.

**Key Decisions:**

- Accept CycloneDX 1.7 on the wire (1.5/1.6 silently drop fields Imbi reads)
- Single recommended producer that covers the polyglot service population and emits the per-component metadata needed for `ReleaseComponentEdge` `scope`/`groups`

---

#### [ADR 0016: Delegated Execution for Scheduled Jobs](adr/0016-delegated-execution-for-scheduled-jobs.md)

*Date: 2026-06-29 | Status: Accepted*

Adds an OAuth2 token-exchange (RFC 8693) delegation primitive plus a `Consent` model so the `imbi-scheduler` service (`apps/scheduler`) can run scheduled jobs as a user, and externalizes the score-recompute daily tick off the API process.

**Not implemented.** imbi-api has no token-exchange grant, no `Consent` node, and no `auth:delegate` permission. The scheduler refuses run-as-user tasks. See scheduler [ADR 0002](../scheduler/adr/0002-no-credential-store-in-v1.md) and [ADR 0003](../scheduler/adr/0003-no-local-token-minting-bridge.md).

**Key Decisions:**

- New `urn:ietf:params:oauth:grant-type:token-exchange` grant minting short-lived JWTs with `sub=<user>` and an `act`/`azp` claim naming the scheduler SA
- `Consent` graph node recorded under the user's own session; scheduler stores no user secrets
- `AuthContext.actor` field + `actor_name`; permission resolution uses the user's permissions (including user-only `CAN_ACCESS` ACLs)
- New `auth:delegate` permission and `imbi-scheduler` service account; system jobs use the SA directly
- Score-recompute daily tick (`run_daily_tick`) moves to a scheduler-owned cron; the Valkey-stream consumer stays in `imbi-api`

---

#### [ADR 0017: Autonomous Deployment Principals](adr/0017-autonomous-deployment-principals.md)

*Date: 2026-09-02 | Status: Accepted*

Lets an Imbi service account drive GitHub-backed deployment capabilities with the Integration's own GitHub App installation token — no per-user `IdentityConnection` — under Imbi-side controls that bound what an autonomous actor may do. The service-account half of the problem ADR 0016 frames.

**Key Decisions:**

- The identity/service-credential fork keys on the principal (`auth.user is None`), not on a per-call-site `best_effort_identity` flag
- New cross-cutting `integration:act-as-service` permission, additive to the capability's own and granted to no non-admin default role
- Organization membership enforced in `_resolve_and_context`, so every deployment endpoint inherits it
- New default-false `Environment.allow_autonomous`; human authority in an environment is unchanged
- `AuthContext.internal` exempts Imbi's own in-process workers, which hold no permissions and no memberships
- An autonomous principal cannot set `acknowledge_ci_failure` — it asserts a human review that did not happen
- Installation tokens are minted per declared operation scope, with the scope in the cache key
- Terminal failures are `403` with a discriminated `detail.error`, so a daemon branches on cause rather than spinning on a retried `5xx`

---

#### [ADR 0018: AI Model Catalog](adr/0018-ai-model-catalog.md)

*Date: 2026-09-04 | Status: Accepted*

Adds a per-organization catalog of configured providers and the models they serve alongside the existing environment-based LLM configuration. Credentials are encrypted at rest and guarded by their own permission.

**Key Decisions:**

- Drivers (`anthropic`, `openai`, `openai_compatible`, `bedrock`, `vertex`) are static code in `imbi.common.llm.drivers`; an `AIProvider` node exists only once an admin configures one
- `AIModel` carries an explicit `access_scope` plus `ALLOWED_FOR` team edges, so "every team" and "no team picked yet" stay distinguishable
- Provider API keys are stored as `ConfigEncryption` ciphertext; responses carry `has_credentials`, a last-four `credential_hint`, and `credential_updated_at`, never the key
- `ai_model:credentials` is separate from `ai_model:update` — editing a temperature must not imply the right to replace the production key
- URLs address nodes by id, and every Cypher query re-matches the organization edge, so a valid id under the wrong org is `404`
- No cascade delete: a provider that still serves models is `409`
- `monthly_spend_cap` is advisory; Imbi has no spend tracking yet
- Discovery calls the provider's own list-models API with the stored key, sanitizing every failure to a driver and status line

---

### Messaging, Agents, and Workflows

#### [ADR 0019: Adopt Apache Iggy as the Message Streaming Service](adr/0019-apache-iggy-message-streaming.md)

*Date: 2026-09-04 | Status: Accepted*

Adopts Apache Iggy as the durable message stream. The first use moves every ClickHouse write onto Iggy. The official ClickHouse sink connector writes the rows to ClickHouse.

**Key Decisions:**

- One stream per subject; topics split a stream along a dimension chosen per stream
- `imbi.common.iggy` publishes rows as JSON on the official `apache-iggy` SDK, with one partition per topic
- The `TOPICS` mapping in code is the single source for the sink configuration
- Read-after-write paths and duplicate rows on plain MergeTree tables get explicit handling

---

#### [ADR 0020: Agent Task Contract](adr/0020-agent-task-contract.md)

*Date: 2026-10-07 | Status: Accepted*

Defines the contract between Imbi, any agent harness, and the people who watch and steer agent work. It does not decide how the harness runs.

**Key Decisions:**

- Task state is in the Postgres `agent_runtime` schema; ClickHouse, fed through Iggy, is the permanent event log
- A task state change and its event commit in one transaction
- A sweep moves the event log of a finished task out of Postgres after ClickHouse has every event
- A task pins its agent and prompt versions at creation and has an immutable origin (`human`, `schedule`, `webhook`, or `task`)
- A hard per-task budget, checked against a Postgres ledger

---

#### [ADR 0021: Workflow Contract](adr/0021-workflow-contract.md)

*Date: 2026-10-12 | Status: Accepted*

Defines workflows: a trigger followed by steps, built on a canvas and run without a person. Definitions and runs are relational. The imbi-workflows service runs them.

**Key Decisions:**

- Definitions are in the Postgres `workflows` schema as immutable versions; only the active version runs, and a run pins its version
- The graph is a directed acyclic graph; activation requires a graph with no errors and no warnings
- Step types are a registry shared by imbi-api and the engine; the UI builds its palette from it
- Run state is in the Postgres `workflow_runtime` schema; ClickHouse is the durable run log
- Runs execute as the `imbi-workflows` service account; the person who activates a workflow must hold the permissions of every step in it

---

#### [ADR 0022: Agent Harness and Secrets Broker](adr/0022-agent-harness-and-secrets-broker.md)

*Date: 2026-10-13 | Status: Accepted*

Defines the agent harness that runs agent tasks, and a secrets broker in imbi-api that gives agents short-lived access to secrets that external systems hold.

**Key Decisions:**

- Runner pods are in pools; each pool is a fixed-size Kubernetes Deployment
- Dispatch is pull: a runner long-polls imbi-api and claims a whole task chain
- One chain per pod; the pod deletes itself when the chain ends
- Lease expiry fences the runner, revokes its credentials, and only then requeues the chain
- The broker stores no secret values; a grant must allow each request, and the executor delivers the secret only to the command that needs it

---

#### [ADR 0023: Realtime Channel Between the UI and the Services](adr/0023-realtime-channel.md)

*Date: 2026-10-23 | Status: Proposed*

Adds one WebSocket per browser tab so open pages learn about changes made by other people, agents, webhooks, and jobs, and so the UI can show presence.

**Key Decisions:**

- Browsers subscribe to topics scoped by organization; each topic type names the permission its REST read needs
- Events carry identifiers only; the browser refetches through REST, so every existing query can become live
- Writers in any service publish through `imbi.common.realtime` to Valkey pub/sub; each imbi-api process holds one subscriber
- No sticky sessions; reconnects resubscribe and refetch, and sockets close at token expiry and with `1012` on shutdown
- Presence moves from the HTTP heartbeat onto the socket; one 30-second refresh replaces per-feature polling while the socket is down
- External state such as GitHub deploy runs is watched once on the server, not by each browser

---

#### [ADR 0024: Work Items](adr/0024-work-items.md)

*Date: 2026-11-06 | Status: Rejected*

Rejected in favor of ADR 0028. Defined work items: the subject that people and agents move to done, native to Imbi or backed by an external system such as Jira. Replaces HandoffBee's board, turns, and asks, and amends ADR 0021.

**Key Decisions:**

- Work items are a new entity in the Postgres `work_items` schema; agent tasks are not repurposed, because a task is one agent on one discrete ask and a work item is the subject many tasks share
- Every work item has a workflow, named by its type; creating or reopening the work item starts it, and that one driving run opens turns and sets stage and roles. Only a personal to-do may have none
- A turn is one open row per holder per waiting step, so several reviewers can each hold one; Waiting on me is a person's open turns plus requests on standalone agent tasks
- Workflows declare any number of roles, each with ordered resolvers: set on the item, an external field, a plugin, the item's own data, its pull requests, or named people
- ADR 0021 gains send-backs with capped rounds, for each steps, parked steps, "No limit" run time, Turn, Gate, Branch, and Update work item steps, and work item workflows with no trigger
- A new `issues` plugin capability backs work items with Jira; Imbi syncs to Jira as one blanket Imbi user. A `notify` capability delivers to Slack, and the slackbot creates work items from reactions and mentions

---

#### [ADR 0025: Tickets](adr/0025-tickets.md)

*Date: 2026-11-12 | Status: Rejected*

Rejected in favor of ADR 0028. Was an alternative to ADR 0024. Defined tickets: the record of one piece of work that agents carry from report to verified change, moved forward by a manager agent. ADR 0021 is not changed.

**Key Decisions:**

- Tickets are a new entity in the Postgres `tickets` schema, with a coarse status that can reopen and a fixed list of stages: Analysis, Implementation, Review, Release, Verification
- A manager agent runs briefly on each ticket event, reads the ticket and its log, and does the next thing. It keeps no state of its own
- Agent tasks stay final. Rework and reopened tickets start a new task on the same ticket, as the root of its own chain
- An ask puts one question to one person and ends the manager's task. Waiting on me is a person's open asks plus open requests on tasks they own
- imbi-api enforces the guardrails: one manager task per ticket, no `done` with an open pull request or work task, and a work budget and a manager budget per ticket that every task-creation path checks
- Jira is not synced, and work that only people do is out of scope

---

#### [ADR 0026: Workflow Condition Step](adr/0026-workflow-condition-step.md)

*Date: 2026-11-13 | Status: Accepted*

Adds the `condition` workflow step: it compares values from earlier steps and takes its `True` or `False` port, with no model call.

**Key Decisions:**

- Rows of `a`, an operator, and `b`, joined by `all` or `any`; text compares exactly unless `ignore_case`
- Values coerce: numbers and numeric text compare as decimals, booleans as `true`/`false`, the rest as text
- `matches` uses RE2, so a pattern runs in linear time
- A row that cannot be evaluated fails the step and the run; there is no `Failed` port
- A whole reference whose known type does not suit the operator is a `condition_type_mismatch` warning, and the editor outlines the row in red

---

#### [ADR 0027: Workflow Script Step](adr/0027-workflow-script-step.md)

*Date: 2026-11-13 | Status: Accepted*

Adds the `script` workflow step: a Python snippet that runs in the pydantic-monty sandbox, takes declared inputs, and returns a structured result that can pick a branch.

**Key Decisions:**

- The script gets no host functions, modules, or mounts, so it needs no permission and has no side effect
- One runner in `imbi-common`, behind the `script` extra, holds the pool, limits, conversion, and error codes for the engine and the preview
- `code` is a raw parameter that is never rendered as a template
- The editor preview runs in imbi-api with its own small pool; the escape risk this adds is recorded

---

#### [ADR 0028: Tasks Become Tickets](adr/0028-tasks-become-tickets.md)

*Date: 2026-11-16 | Status: Accepted*

Accepted instead of ADR 0024 and ADR 0025. Extends agent tasks so a task is assigned to an agent or a person and can hand off between them, and renames tasks to tickets, as in Jira. No new entity.

**Key Decisions:**

- Tasks are renamed tickets everywhere: UI, API, MCP tools, permissions, workflow triggers, Postgres, harness columns, ClickHouse, Iggy, and stored values; short ids stay `T-<n>`
- The rename ships without downtime: old and new names work side by side until no pod uses the old ones
- `assignee_kind` is `agent` or `person`; the agent columns become nullable and a check ties them to the kind
- Statuses differ by kind: agents keep `queued`, `running`, `paused`; people get `open` and `in_progress`; both share `held`, `blocked`, and `closed`
- `parent_id`, separate from `chain_id`, groups a piece of work as a tree under a root ticket; a ticket can be reparented, and cycles are refused
- A gating dependency holds a task until its prerequisites close with a `done` outcome
- A closed ticket can be reopened; an agent ticket then starts a new chain, and its log reads from ClickHouse and Postgres
- A task hands off between an agent and a person in either direction; open requests close as `withdrawn`
- ADR 0021 does not change; the harness gives a new session the task history. What creates the next task is not decided here

---

#### [ADR 0029: Swarms](adr/0029-automations.md)

*Date: 2026-11-16 | Status: Accepted*

Runs `imbi-automations` definitions on the server. A swarm is a new entity whose definition is a `workflow.toml` directory; a run selects projects as the CLI does and makes one agent task for each.

**Key Decisions:**

- The engine code of `imbi-automations` moves into this repository, and the harness runs it as a second engine (`SwarmRun`, derived from `TaskRun`); the CLI becomes a client in `imbi-cli`
- The scope of behavior is that of the CLI: all action types, all stages, and a push with no pull request
- Definitions are stored in Postgres as validated JSON, with their files; a sourced version keeps its files in git at a pinned SHA
- A planner task selects the projects; each selected project gets a project run, which is an agent task of the origin kind `swarm_run`
- The engine holds no token: a broker in the runner does each GitHub, Imbi, Jira, and model operation inside the scope of the task
- A new token purpose, `swarm_write`, adds `workflows: write`
- imbi-api selects the model at claim, as for agent tasks; the agent gives the task budget but no model or MCP servers, and definition plugins come only from allowed marketplaces
- A sourced swarm is read-only, and a person activates each new version after a review of the diff

---

#### [ADR 0030: Workflow LLM Call Step](adr/0030-workflow-llm-call-step.md)

*Date: 2026-11-17 | Status: Accepted*

Adds the `llm_call` workflow step: it sends a saved prompt to a generative model from the AI model catalog and returns the answer as text, or as a structured result.

**Key Decisions:**

- The prompt is stored in the Prompt CMS as `workflows/<org>.<workflow>.<node>`; the step pins a version, and a removed node archives its prompt
- imbi-api makes the model call, not the engine: workload identity tokens, Bedrock SigV4, and the CMS render are there, and the preview uses the same path
- Every call is recorded in `ai_runtime.ai_model_calls` with an idempotency key, so a repeat of an attempt makes no second call; rows are pruned after 90 days, but the rows of an open run (rendered prompts, answers, and mapped secrets) stay until the run closes
- Each catalog model records `supports_structured_output`; a step with output fields cannot use a model without it
- Drivers: Anthropic, OpenAI, OpenAI-compatible, Bedrock, and Vertex (Gemini only, with a key)

---

#### [ADR 0031: Plugin MCP Server Credentials](adr/0031-plugin-mcp-server-credentials.md)

*Date: 2026-11-17 | Status: Accepted*

Lets a plugin's MCP server authenticate with a header credential from the secrets broker. The runner holds the credential and relays the server's tools to the CLI, so the credential never reaches the CLI's environment. The model can use it only if a person also grants the binding for `run_with_secret`.

**Key Decisions:**

- The marketplace sync reads each plugin's servers with the harness's rule (`plugin.json`, `.mcp.json`, or the marketplace entry), and stores header names but no header values
- `AgentPlugin.mcp_servers` turns a server off or maps its header variables to secret references; the Tools and plugins section gives each server a checkbox and secret pickers, default plugins included
- A new runner-only purpose, `mcp_header`, delivers the secret by `file_descriptor` only
- The runner serves each relayed server to the CLI as an in-process server named `plugin:<plugin>:<server>`, so its tools keep the names the plugin's own server would give them
- A credential goes only to the `https` origin a person saw when they picked the secret
- Server failures, missing secrets, and refused sessions show as task warnings

---

#### [ADR 0033: Drift Classifier](adr/0033-drift-classifier.md)

*Date: 2026-11-28 | Status: Accepted*

Asks a TypeSafe decision model whether a commit with no CI drift note can change how the deployed application behaves, and writes the answer to `commit_drift` so that documentation, CI, and test changes stop showing as drift.

**Key Decisions:**

- A new verdict writer with `source = 'classifier'`; only an `ecosystem` answer at or above `IMBI_DRIFT_CLASSIFIER_MIN_PROBABILITY` (default `0.9`) writes `false`, and the readers do not change
- A CI note always wins: classifier rows carry the commit's `pushed_at` as `recorded_at`, and `known_verdicts` reads only note rows, so a classifier verdict never stamps a release or files a blocker
- One `sha^...sha` comparison per mainline change; for a merge commit it answers every commit of the pull request
- The model can clear only a change whose every path is on a fixed non-runtime allowlist and whose whole diff it can see; its input is treated as untrusted
- `drift-classify` runs hourly over the last 24 hours; `drift-classify-all` backfills; both are off until `IMBI_DRIFT_CLASSIFIER_MODEL` names a catalog decision model

#### [ADR 0034: Service Pause and Drain](adr/0034-service-pause-and-drain.md)

*Date: 2026-11-29 | Status: Accepted*

Gives operators one control for each of the workflow engine, the scheduler, and the agent harness that stops new work and lets work in progress finish, so a deployment or maintenance window can wait until each service is drained.

**Key Decisions:**

- One pause row for each service in the shared PostgreSQL database; no row means not paused; each claim query reads it, and a resume sends a NOTIFY that wakes the loops
- A pause is a drain: workflow workers claim only `running` runs, the scheduler stops `claim_due` and returns `409` for run-now, and imbi-api returns `204` from harness `claim` and `queued: 0` to KEDA while `chain/claim` continues
- The Services section of the admin Maintenance page shows the state, reason, and in-flight count for each service, and shows **drained** at zero; the existing `admin:maintenance:*` permissions control it, and each change is logged by imbi-api
- Runners and SIGTERM behavior do not change

#### [ADR 0035: Org-Scoped Prompts](adr/0035-org-scoped-prompts.md)

*Date: 2026-11-30 | Status: Proposed*

Lets a prompt belong to an organization, so that an organization can override an installation default prompt for its own users, and agent and workflow prompts stop using a slug prefix to name their organization.

**Key Decisions:**

- A `Prompt` with a `BELONGS_TO` edge is an organization prompt; a prompt with no edge is a default prompt
- An organization prompt with the namespace and slug of a default prompt overrides it in that organization; resolve uses the override first, then the default
- Agent and workflow prompts get the edge; Imbi no longer reads the organization from the `<org>.` slug prefix
- Only an installation administrator changes a default prompt; organization prompts use the caller's permissions in that organization only

---

#### [ADR 0036: Agent Memory](adr/0036-agent-memory.md)

*Date: 2026-12-01 | Status: Accepted*

Lets agents, workflows, and people keep knowledge about a person, project, team, or organization between sessions, as a folder of markdown files for each subject that people can see, edit, and revert.

**Key Decisions:**

- A memory is a folder for one subject (`people/<email>/`, `projects/<slug>/`, `teams/<slug>/`, `org/`, or an agent's own `agents/<agent>/`) with one markdown file for each topic and an `index.md` that Imbi builds
- Files use the Open Knowledge Format (OKF) 0.3; Imbi, and not the file, is the source of truth for author and trust
- The path decides who can edit: only the person (or an agent relaying their words) edits `preferences.md`; every edit is a revision with its author, source, and trust; no confirmation step and no size limit on a file
- A session gets the indexes of its ticket's people, projects, team, and organization and each person's preferences; agents read and edit other files with a `memory` tool whose commands follow Anthropic's memory tool
- Workflow steps, a Slack bot assistant tool, a Memory tab on every subject's page, and `memory:*` permissions; agents opt in per definition
- PostgreSQL files and revisions tables, with chunks in `public.embeddings`; search matches by meaning and by exact words
- The memory block of a session has a size limit, and a save names files with similar text

---

#### [ADR 0038: Initiatives and the Order of Work](adr/0038-initiatives-and-the-order-of-work.md)

*Date: 2026-12-16 | Status: Proposed*

Adds initiatives above tickets, and gives each one a share of the starts of people and agents by its level.

**Key Decisions:**

- An initiative has a level (Low, Medium, or High) with a weight; a ticket belongs to one initiative or to none
- A share counts starts, not work in progress, so an initiative with ready work always gets some, unless Critical tickets take all of them
- All agents of an organization are one pool, and each team's people are a pool
- Runners, team backlogs, and personal lists use one order; Critical tickets go first

---

#### [ADR 0039: Initiative Processes and Gates](adr/0039-initiative-processes-and-gates.md)

*Date: 2026-12-16 | Status: Proposed*

Gives each initiative a process that Imbi enforces, from a flow with people to one that reaches production with no person in the loop.

**Key Decisions:**

- A process is guidance for agents and a table of stages; a stage ends by a decision, a fact, or finished work
- Approval is an option for each stage; where a role must approve, only a person in that role can; an administrator can override with a reason, and an agent or workflow never can
- A required approval also stops the deploy, and the merge where the repository requires the check
- An environment can require approval for each deploy, with or without a ticket
- Imbi can promote to production, check the health, and roll back

---

#### [ADR 0040: The PM Agent](adr/0040-pm-agent.md)

*Date: 2026-12-16 | Status: Proposed*

Adds one agent for each organization that plans and coordinates the work of people and agents across initiatives.

**Key Decisions:**

- The PM agent has no write tools; it returns proposals, and Imbi checks and applies them
- It can send a ticket back, or move it past finished work, but not past a gate or a fact
- A proposal has the same approval setting as a stage; only people change the limits on agents
- Changes wake it after a short delay, and its tickets are hidden
- Notes about an initiative stay on the initiative; other knowledge goes to agent memory (ADR 0036)

---

#### [ADR 0041: Ticket Prefixes](adr/0041-ticket-prefixes.md)

*Date: 2026-12-17 | Status: Proposed*

Gives a ticket an id that tells which initiative or team it is from, such as `CSLEAD-12`.

**Key Decisions:**

- A ticket gets its prefix when it is made and keeps its id for life
- The prefix is the key of the initiative, else of the team, else `IMBI` for the tickets of people and `T` for the others
- A team has a key only when someone sets one, because a key from its slug can be the same as a key in Jira
- A key cannot change after a ticket uses it

---

#### [ADR 0042: Deployment Verification](adr/0042-deployment-verification.md)

*Date: 2026-12-23 | Status: Proposed*

Shows whether the CI that a deployment starts, such as acceptance tests, is still running, passed, or failed, and gates promotes on it for people and for Imbi.

**Key Decisions:**

- A deployment's verification is the CI that starts on GitHub's `deployment_status` event when it succeeds; Imbi finds it from the code host and needs no configuration
- States are `none`, `pending`, `pass`, `warn`, `fail`, and `unknown`; a run belongs to the deployment of its commit whose `success` status is the latest one before the run started
- Verification runs leave the commit's CI status, so each result gates once and only for its environment; the CI status gets `pending`
- After an environment has verified once, a new deployment there is `pending` until its run starts
- Verification is reported as a check on the ticket, so ADR 0039's hold, send-back, and opt-in rollback apply, and a `deployed` stage waits for it
- People acknowledge `pending` and `fail`; Imbi and agents hold on `pending`, `warn`, and `unknown` and never ship on `fail`

---

## ADR Format

Our ADRs follow this structure:

```markdown
# [Number]. [Title]

Date: YYYY-MM-DD

## Status

[Proposed | Accepted | Rejected | Deprecated | Superseded]

## Context

[Description of the issue or requirement]

## Decision

[The change or approach being adopted]

## Consequences

[Positive and negative outcomes]

## References

[Links to relevant documentation]
```

## Creating New ADRs

When making significant architectural decisions:

1. **Create a new ADR file** in `docs/api/adr/`
2. **Use sequential numbering**: Check existing ADRs and use the next number
3. **Follow the format**: Use the template structure above
4. **Be thorough**: Include context, alternatives considered, and trade-offs
5. **Update this index**: Add a summary entry linking to your new ADR
6. **Update the navigation**: Add the new ADR to the `nav` section of `mkdocs.yml`
7. **Submit for review**: ADRs should go through the same PR process as code

## ADR Guidelines

- **Be specific**: Vague ADRs aren't helpful. Include concrete examples.
- **Explain trade-offs**: Every decision has pros and cons. Document both.
- **Consider alternatives**: Show what other options were considered and why they were rejected.
- **Update status**: If a decision is superseded, update the status and link to the new ADR.
- **Link to code**: Reference the files or modules that implement the decision.
- **Keep context**: Future developers need to understand why decisions were made.

## Related Documentation

- **[Configuration Guide](configuration.md)**: Environment variables and settings
- **[GitHub Repository](https://github.com/AWeber-Imbi/imbi)**: Source code and issues

## References

- [Documenting Architecture Decisions](http://thinkrelevance.com/blog/2011/11/15/documenting-architecture-decisions) -
  Michael Nygard
- [ADR Tools](https://github.com/npryce/adr-tools) - Lightweight ADR toolset by Nat Pryce
- [ADR GitHub Organization](https://adr.github.io/) - Community resources and examples
