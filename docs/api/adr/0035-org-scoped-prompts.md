# ADR 0035: Org-Scoped Prompts

Date: 2026-11-30

## Status

Accepted

Related: [Prompts](../../admin/prompts.md).

## Context

The prompt CMS stores each `Prompt` once for the installation. The
graph has a unique index on `(namespace, slug)`, and a prompt has no
edge to an organization.

Some prompts already belong to one organization, but only by name. An
agent prompt or a workflow prompt has the slug `<org>.<rest>`. The API
reads the organization from that prefix (`_prompt_org`). When an
organization changes its slug, the API rewrites the slugs of its
prompts and every reference to them (`move_org_prompts`). Older agent
prompts have no prefix, so they belong to no organization.

The other prompts apply to every organization: the assistant and
slackbot system prompts, the `imbi-api` helper prompts, and the skill
prompts. Every consumer of these prompts now runs inside one
organization (ADR for the org-scoped assistant, #1037). But an
organization cannot change a prompt for itself only.

The global `/prompts` routes check the union of the caller's roles in
all of their organizations. A user with the `admin` role in any
organization can promote a new version of `imbi-assistant/system`, and
that version then applies to every organization.

## Decision

### A prompt can belong to an organization

A `Prompt` gets an optional `BELONGS_TO` edge to an `Organization`,
the same edge that `AIModel` uses. A prompt with no edge is a
**default prompt** of the installation. A prompt with the edge is an
**organization prompt**.

`(namespace, slug)` is unique in each organization, and unique among
the default prompts.

### An organization prompt can override a default prompt

An organization prompt with the same `namespace` and `slug` as a
default prompt is an **override**. To resolve a reference in an
organization, Imbi uses the override of that organization if it
exists. If not, Imbi uses the default prompt. Labels and version
numbers resolve inside the prompt that Imbi selects.

To create an override, an organization copies one version of the
default prompt into version 1 of a new organization prompt. To remove
the override, the organization deletes it, and the default prompt
applies again.

Every consumer gives its organization when it resolves a prompt. A
resolve with no organization reads the default prompts only.

The `/prompts` routes serve only the default prompts. The routes under
`/organizations/{org_slug}/prompts` serve the prompts of that
organization, which include its agent and workflow prompts.

### Agent and workflow prompts keep the slug prefix

Prompts in the `agents` and `workflows` namespaces are always
organization prompts. Lookups use the edge. The slug of these prompts
still starts with `<org>.`: the org routes refuse a slug that names
another organization, and the agent and workflow editors make their
slugs that way. When an organization slug changes, Imbi changes the
prefix of its prompts, and of the references to them, in the same
transaction, so the prefix always names the organization of the edge.

### Who can change which prompt

- Only an installation administrator can create, change, promote, or
  delete a default prompt.
- An organization prompt uses the permissions of the caller in that
  organization only, not the union of all of their organizations.

### Default prompts are seeded as before

`setup-prompts` creates the missing default prompts and does not
change existing ones. It never creates or changes an override.

## Consequences

- An organization can change the assistant, slackbot, helper, and
  skill prompts for its own users only.
- A user with the `admin` role in one organization can no longer
  change a prompt that every organization uses.
- When a new release changes a default prompt, an organization with an
  override does not get that change. The UI shows that the override is
  based on an older default version.
- A maintenance operation sets the `BELONGS_TO` edge on existing agent
  and workflow prompts. An agent prompt with no slug prefix gets the
  organization of the agents that use it. When agents of more than one
  organization use it, each of those organizations gets its own copy,
  with all versions and the `<org>.` prefix, and its agents use the
  copy. The original stays, unused, for an installation administrator
  to delete. A prompt with no organization is a default prompt for
  permissions too.
- Every caller of the resolve functions must pass an organization. The
  slackbot skills, the MCP skills, and the `imbi-api` helper prompts
  do not pass one now.
