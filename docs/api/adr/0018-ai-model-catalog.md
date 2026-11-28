# ADR 0018: AI Model Catalog

Date: 2026-09-04

## Status

Accepted. Amended on 2026-11-27: model resolution and default models (see
[Amendment: model resolution](#amendment-model-resolution)).

This ADR records how Imbi stores the LLM providers and models an organization
may call, and how it protects the credentials those providers need.

## Context

Before this change, Imbi read its LLM configuration from the environment only.
`IMBI_ANTHROPIC_*` and `ANTHROPIC_API_KEY` supplied one credential for the
whole deployment. Each of `imbi.common`, the assistant, and the Slack bot
carried its own hard-coded default model. Nothing in the graph knew that a
provider or a model existed.

An agentic-harness feature needs more than that. Four requirements drove the
design:

1. **The catalog is per organization.** Two organizations in one Imbi
   deployment must be able to call different providers, with different
   credentials, and different models.
2. **Credentials must be manageable at runtime.** An operator must be able to
   rotate a key without a redeploy, and must be able to tell two keys apart
   after they are stored.
3. **Access must be narrower than the organization.** Some models are
   expensive, or are restricted by contract. An admin must be able to limit a
   model to named teams.
4. **Typing vendor model ids by hand does not scale.** Providers publish their
   own model lists. Imbi must be able to read them.

## Decision

### Drivers are static code, providers are graph nodes

A *driver* is the request shape Imbi uses to talk to a vendor. The five
drivers are `anthropic`, `openai`, `openai_compatible`, `bedrock`, and
`vertex`. They live in `imbi.common.llm.drivers` as a static tuple of
`DriverInfo` records, and `GET /ai-provider-drivers` serves them.

An `AIProvider` node exists only after an admin configures one. Creating an
organization therefore implies no AI configuration, and adding a driver is a
release rather than a data backfill.

The catalog carries what the admin UI needs to render a driver it has no node
for: display name, description, default base URL, `supports_iam`,
`requires_base_url`, `supports_discovery`, and an icon name. The UI shows an
unconfigured driver as a ghost row with a **Set up** action.

### `AIModel` carries an explicit access scope

`AIModel` is a node with a `SERVED_BY` edge to its provider, a `BELONGS_TO`
edge to the organization, and zero or more `ALLOWED_FOR` edges to teams.

`access_scope` is stored, not inferred. It is `organization` or `restricted`.
A `restricted` model must name at least one team, and the endpoint rejects an
empty team list with `422`. Inferring "every team" from zero edges would make
"available to everyone" and "nobody has picked teams yet" the same state.

The organization edge is denormalized onto the model as well as onto the
provider. Every scoping query then needs one hop instead of two.

### Credentials are encrypted, and the response carries a hint

A provider's API key is accepted as plaintext, encrypted immediately with
`imbi.common.auth.encryption.encrypt_config_value`, and stored only as
`credentials_encrypted`. The key is never returned, echoed, or logged.

Responses carry three fields instead: `has_credentials`, `credential_hint`,
and `credential_updated_at`. The hint is the last four characters of the key,
stored in the clear at write time, and is omitted for keys shorter than eight
characters so a short secret is never exposed whole. This goes one step past the boolean-only
masking the MCP server endpoints use. The step is deliberate. An operator who
holds two keys for one vendor cannot otherwise tell which key is installed.

`auth_kind` is derived, never stored. A stored key reports `api_key`. A driver
that authenticates from ambient cloud credentials reports `iam`: `vertex`, and
`bedrock` only with `use_platform_credentials` (see the security amendment).
Everything else reports `none`.

### Credentials have their own permission

Five permissions guard the catalog: `ai_model:create`, `ai_model:read`,
`ai_model:update`, `ai_model:delete`, and `ai_model:credentials`.

`ai_model:credentials` is separate from `ai_model:update` on purpose. Changing
a model's default temperature must not imply the right to replace the
organization's production API key. `PUT` and `DELETE` on
`/ai-providers/{id}/credentials` require it. A change of `base_url`,
`driver`, or `allow_insecure_http` also requires it, because each one decides
where the key goes (see the security amendment).

`ai_model:read` is granted to the same default roles that hold
`environment:read`. The other four are admin-only.

### URLs address nodes by id, and every query re-checks the organization

Every route is mounted under `/organizations/{org_slug}`, and every Cypher
query matches both the node id and the `BELONGS_TO` edge to that organization.
A valid id under the wrong organization returns `404`, which is
indistinguishable from a missing node. Cross-organization probing is therefore
not possible through these routes.

`slug` remains a stable org-scoped alias. Agent configuration can name
`default-chat` instead of a vendor model id. Both uniqueness rules are scoped.
Model `slug` is unique per organization; the `(org_id, slug)` unique index
enforces it (see the amendment below). `model_id` is unique per provider; the
endpoint enforces it, because no graph index covers it.

### Deleting a provider does not cascade

`DELETE /ai-providers/{id}` returns `409` while the provider still serves
models. Delete or move the models first.

A cascade would silently remove catalog entries that agent configuration
refers to by slug. The meaningful distinction is not built-in against custom.
It is referenced against unreferenced.

### `monthly_spend_cap` is advisory

The field is stored and shown, and nothing enforces it. Imbi has no spend
tracking yet. The field help text in the model dialog says so directly. The
alternative was to omit the field until enforcement ships, which would lose
the number an admin already knows. (Superseded: see the amendment "the spend
cap is enforced".)

Costs are stored as `Decimal | None` in USD per one million tokens. `None`
means unknown or contract pricing. `0` means self-hosted.

### Discovery reads the provider's own model list

`POST /ai-providers/{id}/discover` calls the provider with its stored
credential and returns the models it reports. It writes nothing.
`POST /ai-providers/{id}/import-models` then creates nodes from the selection.

`anthropic` uses the `anthropic` SDK, which is already a dependency, and maps
`max_input_tokens` and `max_tokens` into `context_window` and
`max_output_tokens` when the provider supplies them. `openai` and
`openai_compatible` call `GET {base_url}/models` over httpx. `bedrock` calls
`ListFoundationModels` on `bedrock.{region}.amazonaws.com` over httpx, with
the stored key as a bearer token or SigV4 from the runtime IAM role, and keeps
active text models with on-demand inference. It also calls
`ListInferenceProfiles` for system-defined profiles and keeps the active
profiles of text models by profile ID, because current Claude models are
available only through a profile. `vertex` calls the
`v1beta1` `publishers/google/models` list with the express key and keeps the
Gemini models. The express mode API reference does not include that method,
so a 401 or 403 for `vertex` is a 422 that tells the admin to add models by
ID. `supports_discovery` on the driver lets the UI hide the action.

Discovery doubles as the connection test for a stored key. Every failure is
normalized to a message that names the driver and the transport error or HTTP
status. Provider response bodies never reach the caller, because a provider
can echo the key back in an error body.

`base_url` is validated at write time. The scheme must be `http` or `https`,
a host is required, and embedded userinfo is rejected. Outbound calls carry a
ten-second timeout, and auto-pagination stops at 1000 models.

## Alternatives Considered

**Seed built-in providers as nodes for every organization.** Rejected. It
couples organization creation to AI configuration, and it needs a backfill
every time a driver is added. It also gives an organization rows it never
asked for.

**Merge a static catalog into the read path instead of storing providers.**
Rejected. Credentials, base URLs, regions, and enable state are per
organization and must be written somewhere. A hybrid read path hides that
half the row is stored and half is code.

**Allow a per-model API key override.** Rejected. It complicates rotation,
masking, auditing, and resolution, and it makes "which key did this call use"
a per-model question. Two credential sets means two provider instances, such
as "OpenAI Production" and "OpenAI Research". The design mockup gated this
field behind a flag already.

**Move identity and uniqueness into relational tables.** Rejected. Every other
Imbi entity is a graph node, and both uniqueness rules here are scoped rather
than global. Consistency with the rest of the model wins, and scoped
uniqueness is enforced in the endpoint elsewhere in Imbi too.

**Return only a boolean for credential state.** Rejected. It is the safer
default, and it fails the operator who must confirm which of two keys is
installed. Four characters of a key are not enough to use it.

## Consequences

- An organization can hold several providers for one vendor, each with its own
  key. Attribution and rotation stay per provider.
- The catalog is inert until something consumes it. The assistant, the Slack
  bot, and the harness still read their model from the environment. A resolver
  is the next piece of work.
- `IMBI_CONFIG_ENCRYPTION_KEY` becomes a hard prerequisite for storing a
  provider credential. Writing a key without it raises at runtime, and
  changing it makes every stored credential unreadable.
- The last four characters of every provider key are stored in the clear. This
  is an accepted disclosure. A four-character suffix is not a usable secret.
- Discovery performs an outbound HTTP call to an address an admin supplied for
  `openai_compatible` providers. Scheme and host validation bound the obvious
  cases. A runtime SSRF check refuses a host that is not public (see the
  security amendment).
- Deleting a team leaves its `ALLOWED_FOR` edges behind. A restricted model can
  therefore end up pointing at a team that no longer exists.
- Providers can be edited and deleted through the API only. The admin UI
  creates providers, manages their credentials, and manages their models.

## Amendment: the catalog becomes per organization (2026-11-27)

The first implementation did not follow this ADR. `AIProvider` and `AIModel`
were global, with no `BELONGS_TO` edge, slugs unique across the installation,
and routes at `/ai-providers` and `/ai-models`. The code now follows the
decision above:

- Each `AIProvider` and `AIModel` has a `BELONGS_TO` edge to one organization
  and an `org_id` property. The `(org_id, slug)` unique index makes the slug
  unique in the organization. The global slug indexes are dropped.
- The routes are under `/organizations/{org_slug}/ai-providers` and
  `/organizations/{org_slug}/ai-models`. The caller must be a member, and the
  `ai_model:*` permissions of the caller's role in that organization apply.
- Every consumer reads only the catalog of its organization: prompt runs,
  workflow steps, agent saves, task claims, and usage prices. A global prompt
  names a model by slug, and a run uses the model with that slug in the
  organization of the run.
- The assistant and the Slack bot still take their model from the
  environment (`IMBI_ASSISTANT_MODEL`, `IMBI_SLACKBOT_MODEL`). Only the model
  of their CMS system prompt comes from a catalog: the catalog of the
  organization of the conversation for the assistant, and the catalogs of
  the organizations of the user for the Slack bot. Model selection through
  an organization catalog is a follow-up (the resolver below).
- `IMBI_AI_PROVIDER_<SERVICE>` names a provider as
  `<org-slug>/<provider-slug>`, not by id.

Migration: the `ai-catalog-org-copy` maintenance operation copies each
global provider (with its workload identity and timestamps) and each global
model to every organization, as new nodes with new ids. Only the copy in the
owner organization keeps the encrypted key and the hint (see the security
amendment). A copy of a model keeps the
`ALLOWED_FOR` edges only to the teams of its organization. Only the copy in
the organization of a workload identity keeps it; each other organization
sets up its own: the API sets the identity of the organization of the
provider. Then it
deletes the global nodes. Slugs do not change. The copy runs in one
transaction under an advisory lock, and does nothing when no global node is
left. With no organization, the global nodes stay.

The spend cap is per organization per model, because each organization has
its own copy of a model.

## Follow-ups

- The harness, the assistant, and the Slack bot on the resolver (see the
  amendment).
- Vertex discovery with service account credentials. They need
  `google-auth`, which is not a dependency. Bedrock application inference
  profiles are not listed.
- Pricing history.
- A capability set on models, such as `tool_use`, `vision`, and
  `structured_output`, replacing the coarse `kind` field.
- Team deletion must remove or block on `ALLOWED_FOR` edges.

## Amendment: model resolution

Date: 2026-11-27

### Default model edges

`Organization -[:USES_DEFAULT_MODEL]-> AIModel` and
`Team -[:USES_DEFAULT_MODEL]-> AIModel` name the default model of an
organization and of a team. Each source node has at most one edge. The
endpoint replaces the edge in one transaction under an advisory lock on the
source node.

- A default model must be a generative model of the organization.
- A team default must be a model that the team may use: an `organization`
  scope model, or a `restricted` model with an `ALLOWED_FOR` edge to the team.
- `DELETE /organizations/{org_slug}/ai-models/{id}` returns `409` while the
  model is a default.
- `GET`/`PUT /organizations/{org_slug}/default-ai-model` needs
  `ai_model:read`/`ai_model:update`. `GET`/`PUT
  /organizations/{org_slug}/teams/{slug}/default-ai-model` needs
  `team:read`/`team:update`. No new permission is added.

### Resolution order

`imbi.common.llm.resolve.resolve_model` finds the model of a call:

1. The explicit model (the prompt version, the prompt run, or the workflow
   step), by id or slug, in the catalog of the organization of the call.
2. The default of the team of the call. The team must belong to the
   organization of the call.
3. The default of the organization.
4. The environment model of the service.

The first level that names a model wins. When that model is missing, is
disabled, has a disabled provider, or does not allow the caller, the resolver
raises `ModelUnusable` with the reason `not_found`, `disabled`,
`provider_disabled`, or `not_allowed`. It does not try the next level. This
replaces the soft fallback to the environment model in
`imbi.common.prompts.system`. The environment model applies only when no
level names a model.

A `restricted` model must allow the user of the call (through a team), the
team of the call, or both when both are known. With neither, the model is
refused. An admin can use every model.

The consumers today:

- A prompt run: `403` (`model_not_allowed`) or `422`, as before. A
  generative run uses the team and organization defaults; the team is the
  owner team of the workflow for a workflow step prompt.
- A workflow Model decision step: the step fails with `model_unavailable`.
  The model must allow the owner team of the workflow.
- The system prompts of the assistant, the Slack bot, and the API helpers
  (ticket subject, descriptions): a version model that cannot be used, or one
  that a driver other than `anthropic` serves (`unsupported_driver`), is an
  error. When the assistant creates a conversation with the version model,
  it returns `403` or `422`. A turn of an existing conversation checks the
  model of the conversation instead; when the version model cannot be used,
  the turn keeps the rendered CMS prompt without the model settings of the
  version. The Slack bot replies with an
  error, and an API helper returns its fallback marked `degraded`. These
  consumers have no team. The assistant reads the catalog of the
  organization of the conversation, the Slack bot that of the organization
  of its Slack workspace, and an API helper those of all the organizations
  of the user. When the version names no model, the assistant and the
  Slack bot use the organization default. Without a user, there is no
  catalog model and the configured model is used. (Superseded by the
  amendment "the assistant and the Slack bot call models through imbi-api"
  below.) They call a catalog model with the
  credential of its provider: a workload identity token from
  `POST /ai-providers/token` with `{provider, user}` (imbi-api checks that
  the provider is an Anthropic provider in an organization of the user; the
  Slack bot also sends `org`, and the provider must be in that organization,
  which must have a Slack workspace),
  else the `ANTHROPIC_API_KEY` of the service with the driver default URL
  (only for a provider without a custom base URL; the service key is never
  sent to a custom base URL), else `provider_credentials_unavailable`. A stored provider key
  does not leave imbi-api.

## Amendment: the spend cap is enforced

Date: 2026-11-27

### How spend is counted

The spend of an AIModel is the sum of the cost of its calls in the current
calendar month (UTC):

- `ai_runtime.ai_model_calls.cost_usd`, for generative prompt runs, by
  `started_at`.
- `tickets.budget_ledger.cost`, for agent usage reports, by `recorded_at`.
- `ai_runtime.decision_spend.cost`, for TypeSafe decision calls (decision
  prompt runs and Model decision steps), by `recorded_at`.
  `imbi.common.llm.spend.record_decision` writes the row from the prices
  of the AIModel at the time of the call.
- `tickets.deleted_model_spend.cost`, by `recorded_at`. When a ticket is
  deleted, its ledger rows of the month that have a model are copied here,
  so a delete
  does not lower the spend.

The first two tables have a nullable `ai_model_id` column, the AIModel node
id. A row is counted only when it has a model id: rows from before the
column, and usage that Imbi cannot match to a catalog model, are null and
are not counted. A row with an unknown cost adds nothing. Because the AIModel node is
per organization, the spend and the cap are per organization per model.
`imbi.common.llm.resolve.month_spend` does the sum. Both schemas are in the
graph database, so every service that has the graph can read the spend.

Agent usage pricing records the AIModel id of the prices. A claim pins the
AIModel and the AIProvider on the task (ADR 0022 amendment), and the usage of
a pinned task is priced from the models of that provider only, with the
pinned model first. A task with no pin finds the model in the catalog of its
organization by slug, then by provider model id.

### Enforcement

The resolver checks the cap after the access check. When the spend is at or
over `monthly_spend_cap`, it raises `ModelUnusable` with reason `spend_cap`.
Every consumer of the resolver refuses the call with the error it uses for
the other reasons. A usage report that takes the spend of its model to the
cap closes the agent task with `exceeded_ceiling` (reason `spend_cap`), like
the task budget (reason `budget`).

The check does not reserve the cost of a call before the call. Calls in
progress, and usage reports of other tasks that are not committed, are not
counted, so concurrent calls can go over the cap by their cost. A reservation
was not built: the overshoot is small for the call rates of today.

`AgentSettings.monthly_cost_cap` stays advisory.

## Amendment: security fixes (2026-11-28)

A security review reported five gaps in the per-organization catalog. Four
were real and are fixed. One was not a gap.

- **The key target needs `ai_model:credentials`.** A user with only
  `ai_model:update` could change the `base_url` or the `driver` of a provider
  with a stored key, and so send the key to an endpoint of their choice.
  Now a create with a `base_url`, and a patch that changes `base_url`,
  `driver`, or `allow_insecure_http`, needs `ai_model:credentials` (else
  `403`). Each provider write is an optimistic-concurrency write: it
  applies only while the stored `updated_at` is the one that the check
  read, else `409`. A concurrent change between the check and the write
  cannot then be lost or put back.
- **The migration copied each stored key to every organization.**
  `ai-catalog-org-copy` gave the encrypted key and the hint of each global
  provider to the copy in each organization, so each organization admin
  could spend the key of the installation. Now only the copy in the owner
  organization keeps the key. `IMBI_AI_CATALOG_OWNER_ORG` names the owner
  by slug: a maintenance operation takes no parameters. With one
  organization, that organization is the owner. With more than one and no
  owner, the copy fails and copies nothing.
- **A Bedrock provider could use the AWS credentials of the installation.**
  Any organization admin could make a Bedrock provider with no key, and
  imbi-api signed its calls (discovery, prompt runs) with the AWS credentials
  of the process (SigV4). A new field, `use_platform_credentials` (default
  `false`), now gates this. Only a platform administrator (`User.is_admin`,
  which only the installation operator sets) can change it: the organization
  `admin` role holds every `ai_model:*` permission, so a permission check
  cannot tell the two apart. Without the flag, a Bedrock provider needs its
  own key or workload identity, else the call fails with
  `provider_misconfigured` (discovery: `409`). The agent model key never used
  these credentials: the broker gives only a stored key or a workload
  identity token. `ai-catalog-org-copy` sets the flag on the copy of a
  provider that used them (Bedrock, no key, no workload identity) in the
  owner organization only. The `updated_at` guard of the provider write
  also stops a stale read from putting back a flag that a platform
  administrator changed.
- **SSRF through a custom base URL.** An organization admin sets
  `base_url`, and imbi-api (discovery, prompt runs, decision prompts) and
  imbi-workflows (decision steps) call it. Now each provider call uses
  `imbi.common.llm.drivers.http_client`. Each of its connections resolves
  the host one time, checks each address, and connects to a checked
  address (the address is pinned, so DNS rebinding cannot change it
  between the check and the connection). The connection keeps the host
  name: TLS checks the certificate against it, and the `Host` header does
  not change. The check refuses an address that is not global (private,
  loopback, link-local including cloud metadata, unique-local, shared,
  multicast; IPv4 and IPv6, and IPv4-mapped IPv6), an address in an IPv6
  prefix that carries an IPv4 address (NAT64 `64:ff9b::/96` and
  `64:ff9b:1::/48`, 6to4 `2002::/16`, Teredo `2001::/32`), and a host that
  does not resolve. The client follows no redirect (the Anthropic SDK
  client follows them by default). A pinned call uses no proxy from the
  environment (a proxy would resolve the host itself). A call to a vendor
  host (a driver default URL, or the Bedrock or Vertex host of a checked
  region) is not pinned and keeps the environment proxy: an admin does
  not choose that host. The runner's model proxy applies the same rules
  to each connection, from a byte-identical copy of the address rules in
  imbi-harness, which does not depend on imbi-common. `drivers.check_endpoint` runs the
  same check without a call, for a call that imbi-api does not make (the
  agent runner, below); it does not check a driver default URL.
  `IMBI_AI_ALLOW_PRIVATE_ENDPOINTS=true` turns the check off for an
  installation with an in-cluster gateway. No setting of this kind existed
  to reuse. The
  assistant and the Slack bot now call models through imbi-api, which
  applies these rules (see the next amendment). An agent runner sends the model
  key to the base URL of the pinned provider, and its pod can be without a
  network policy, so the claim runs the same check on that base URL. A
  refused one closes the task `failed_external` (`model_endpoint_refused`). Agent runners are outside this check; the egress allowlist of
  the runner pod controls them.
- **Checked, not a gap: the agent model key.** `secret://imbi/model` needs
  no grant (ADR 0022 amendment). Only the runner gets its material: the
  agent token that can ask for a resolution stays in the memory of the
  runner process, the agent API token of the Imbi tool relay is refused on
  the route, the broker gives the reference only for `model_inference` on a
  file descriptor, only the executor credential materializes it, and the
  executor gives `model_inference` material to the runner (`fetch`), never
  to a command of the model (`run`). A regression test pins this.

## Amendment: the assistant and the Slack bot call models through imbi-api (2026-11-28)

Issues: #1046, #1063.

### Context

The assistant and the Slack bot called the provider of a catalog model
themselves. Their credential was a workload identity token from
`POST /ai-providers/token` (with `{provider, user, org}`), else their own
`ANTHROPIC_API_KEY`. A provider whose only credential is a stored key could
not be used: the key is encrypted in imbi-api. With the environment key, the
call was billed to another key than the one of the catalog model. Also, an
assistant conversation stored only the vendor model id. Each turn found the
row by that id again, and two providers of one organization can serve the
same id, so a turn could use another row (another provider, other teams,
another spend cap) than the row that the conversation started with.

### Decision

- imbi-api serves `POST /ai/v1/messages`, the Anthropic Messages API, for
  the `imbi-assistant` and `imbi-slackbot` service accounts only (`404` for
  all other callers; the route is not in the OpenAPI document, and an agent
  API token is refused on it). The service sets the base URL of its
  Anthropic SDK client to `<imbi-api>/ai` and sends its service account API
  key as the bearer token, with the headers `X-Imbi-User` (the email of the
  user), `X-Imbi-Org` (the slug of the organization of the call), and
  `X-Imbi-AI-Model` (the AIModel node id, when the model is a catalog
  model). Its tool loop and its stream code do not change.
- imbi-api checks that the user is a member of the organization (`403`).
  The Slack bot must name an organization with a Slack workspace (`403`),
  as its user tokens do (#1027).
- The model is the named AIModel, else the catalog model with the vendor id
  in `model` of the body, else the environment level. Each catalog model
  gets every check of the resolver (enabled, provider enabled, `anthropic`
  driver, teams, spend cap) on each call, with the errors of
  `prompts/run`: `403` for `not_allowed`, else `422`. A named AIModel that
  cannot be used is an error; the vendor id and the environment level are
  not tried.
- The environment level (no catalog model has the vendor id) is for the
  configured model of the service only: imbi-api reads
  `IMBI_ASSISTANT_MODEL` and `IMBI_SLACKBOT_MODEL` too, and refuses another
  model id with `403` (`model_not_allowed`). So the key of imbi-api never
  pays for a model that a service names freely. It uses the provider
  `IMBI_AI_PROVIDER_<SERVICE>`, else the `ANTHROPIC_API_KEY` of imbi-api.
- The credential is the stored key, else a workload identity token (one
  retry with a new token after a `401`), from
  `imbi.api.llm.generate.with_credentials`, as for a prompt run. The call
  uses `drivers.http_client`: a custom base URL is pinned, a vendor URL
  keeps the environment proxy, and no redirect is followed. Only
  `anthropic-version` and `anthropic-beta` of the request go to the
  provider; a credential or a base URL from the client is never used. The
  `model` of the body is replaced with the vendor id of the catalog model.
- The response of the provider goes back with no change: server-sent events
  for `stream: true`, else JSON. An error of the provider keeps its status
  and body (Anthropic error shapes, which the SDK reads).
- Each call is a row of `ai_runtime.ai_model_calls` with `ai_model_id`,
  origin `imbi-assistant` or `imbi-slackbot`, the user as principal, and the
  usage from `message_start` and `message_delta` (or the JSON `usage`), with
  its cost. So the spend cap counts it. The row does not copy the
  conversation. A stream that stops before `message_stop` is
  `outcome_unknown`, and its cost still counts.
- An assistant conversation stores `ai_model_id`, the AIModel that it
  starts with (#1063). Each turn checks that row, and sends its id. A
  conversation without it (from before the change) finds the row by the
  vendor id on each turn, as before. The `Conversation` graph node takes
  the new property with no migration.
- Removed: `imbi.common.llm.clients.ProviderClients` and the
  `ServiceToken` client of `imbi.common.llm.tokens`.
  `POST /ai-providers/token` (both forms) is deprecated: it stays for one
  release, for the containers of the previous release during a rolling
  deploy, and the next release removes it. The
  assistant and the Slack bot no longer read `ANTHROPIC_API_KEY`; they need
  `IMBI_ASSISTANT_API_TOKEN` or `IMBI_SLACKBOT_API_TOKEN`.

### Consequences

- A catalog provider with only a stored key works from the assistant and the
  Slack bot, and the key of the catalog model pays for the call.
- Credentials, the SSRF rules, spend recording, and the spend cap are in one
  place for the assistant, the Slack bot, prompt runs, and workflow steps.
- Each model call of the assistant and the Slack bot goes through imbi-api:
  imbi-api must be up for them to answer, and imbi-api holds a connection
  for the length of each stream. Deploy imbi-api before the assistant and
  the Slack bot.
- The assistant still checks the model of a conversation before it starts a
  stream, so a refused model is an HTTP error and not an error event in the
  stream. imbi-api checks it again on each call of the tool loop.

## References

- [Administration: AI Models](../../admin/ai-models.md)
- [ADR 0002: Authentication and Authorization](0002-authentication-and-authorization-architecture.md)
- `apps/api/src/imbi/api/endpoints/ai_providers.py`
- `apps/api/src/imbi/api/endpoints/ai_models.py`
- `libraries/common/src/imbi/common/llm/drivers.py`
- `libraries/common/src/imbi/common/llm/discovery.py`
