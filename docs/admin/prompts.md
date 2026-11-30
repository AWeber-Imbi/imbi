# Prompts

The **Prompts** section is Imbi's prompt CMS. A prompt is a versioned
template. Each version holds the text, the model, and the model
parameters as one unit, and cannot change after it is saved. A **label**
(for example `stable`) points at one version. Consumers ask for
`namespace/slug@label`.

A **default prompt** is a prompt that is not the data of one
organization, for example `imbi-assistant/system` or a skill. Every
organization uses it, so only an installation administrator can create,
change, promote, or delete it. A role in an organization is not enough.
Other users can read it.

An organization's prompt (an agent or workflow prompt) uses the
caller's role in that organization only.

### Organization overrides

An organization can change a default prompt for its own users with an
**override** (ADR 0035). The override is a copy of one version of the
default prompt, and it belongs to the organization. When a consumer
runs in that organization, such as the assistant or the slack bot for a
user of the organization, it uses the override. Other organizations
keep the default.

- `POST /organizations/{org_slug}/prompts/{namespace}/{slug}/override`
  copies the version of the default label (or the version in
  `version`) into version 1 of the override. It needs `prompt:create`
  in the organization.
- The prompt routes under `/organizations/{org_slug}/prompts` read the
  prompt that the organization uses, and change only the
  organization's own prompt. They use the caller's role in that
  organization. The agent and workflow prompts of the organization
  are on these routes too.
- The `/prompts` routes serve only the default prompts. They answer
  404 for a prompt of an organization.
- `DELETE /organizations/{org_slug}/prompts/{namespace}/{slug}` deletes
  the override, and the organization uses the default again.
- The organization list gives each prompt a `scope` (`default`,
  `override`, or `org`). For an override, `based_on_version` is the
  default version it copied and `default_version` is the newest default
  version, so you can see when the default changed.

A new release that changes a default prompt does not change an
override.

Moving a label changes what consumers run, so it needs the
`prompt:promote` permission. An agent's own prompt
(`agents/<organization slug>.<agent slug>`) is the exception:
`agent:write` in that organization is also enough. A prompt created by
someone without the permission has no labels: its version 1 exists, but no reference
resolves until a promote holder points a label at a version. Until
then, a consumer such as the assistant keeps using its packaged prompt.

Open the prompts of an organization at **Admin > &lt;Org&gt; Admin >
Prompts**: its own prompts, its customized copies (marked `custom`),
and the default prompts that it uses. On a default prompt,
**Customize** makes the organization's copy. On a copy, **Revert to
default** deletes it, and a notice shows when the default changed
after the copy was made. The assistant's prompt is also on **Admin >
&lt;Org&gt; Admin > Assistant**, and the Slack bot's prompt on **Admin >
&lt;Org&gt; Admin > Slackbot**. An installation administrator changes
the default prompts at **Admin > Global Admin > Default Prompts**.

## Prompts Imbi uses

| Consumer | Prompt | Setting that names it |
|---|---|---|
| imbi-assistant | `imbi-assistant/system@stable` | `IMBI_ASSISTANT_PROMPT_REF` |
| imbi-slackbot | `imbi-slackbot/system@stable` | `IMBI_SLACKBOT_PROMPT_REF` |

Each consumer reads its prompt on every turn, so a promotion takes
effect on the next message. An assistant conversation keeps the model
it started with.

### Create the default prompts

Run this once after an upgrade:

```shell
imbi-api setup-prompts
```

It creates each prompt above from the template packaged with Imbi, with
version 1 and a `stable` label. A prompt that already exists is not
changed. `imbi-api setup` runs the same step on a new install.

Until a prompt exists, its consumer uses the packaged template. If the
CMS version cannot be read or rendered, the consumer logs a warning and
uses the packaged template too, so a broken edit cannot stop the
assistant.

### Template variables

Templates use Jinja syntax: `{{ display_name }}`. The consumers pass:

| Variable | Assistant | Slack bot |
|---|---|---|
| `display_name`, `email` | Yes | Yes |
| `admin_flag` (`  [Admin]` or empty) | Yes | Yes |
| `perms_section` | Yes | No |
| `tools_section` | Yes | Yes |
| `links_section` | Yes | Yes |

A version receives only the variables its schema declares, so you can
remove one from a version without breaking it.

### Model and parameters

When a version sets `max_tokens` or `temperature`, the consumer uses
them. When a version names a catalog model, the consumer uses it. The model
must be enabled, an enabled **Anthropic** provider must serve it, and the
user must be allowed to use it; otherwise the request fails and the
consumer does not use another model. When the version names no model,
the consumer uses the default model of the organization (see
[AI Models](ai-models.md#default-models)), else its configured model
(`IMBI_ASSISTANT_MODEL`, `IMBI_SLACKBOT_MODEL`). A request that names a
model explicitly still wins.

### Environment override

`IMBI_ASSISTANT_SYSTEM_PROMPT` and `IMBI_SLACKBOT_SYSTEM_PROMPT` replace
both the CMS and the packaged template.

!!! warning
    These overrides now use Jinja syntax. An override written for an
    earlier release with `{display_name}` must change to
    `{{ display_name }}`. An override that does not render is ignored,
    and the packaged template is used.

## Skills

A skill is a generative prompt in the `imbi-skills` namespace. The Slack
bot lists the slug and description of each skill in its system prompt.
It lists only skills that are not archived and have a `stable` (or
default) label, and it puts each description on one line of at most 300
characters. When a request matches a skill, the model calls the
`skill_invoke` tool, and the bot gives it the rendered `stable` version
(or the default label) as instructions.

1. Open **Admin > Prompts** and create a prompt in the namespace
   `imbi-skills`.
2. Write a description that tells the model when to use the skill.
3. To get input from the model, declare the variable `arguments` and use
   `{{ arguments }}` in the template.
4. Point the `stable` label at the version.

The bot reads the skills on each turn, so a change applies to the next
message. Decision prompts in the namespace are ignored.

An installation administrator can also ask the bot to create or
change a skill. It uses the prompt API with their token. A skill is a
default prompt, so the bot cannot change it for other users.

## MCP skills

The Imbi MCP server gives the prompts in the `mcp-skills` namespace to
MCP clients as skills (the MCP Skills extension). In Claude Code, a
skill shows as `/<server>:<slug>`.

1. Open **Admin > Prompts** and create a prompt in the namespace
   `mcp-skills`. The slug is the skill name: lowercase letters, digits,
   and single hyphens, 64 characters at most.
2. Write a description that tells the model when to use the skill.
3. Write the instructions in the system template.
4. Point the `stable` label (or the default label) at the version.

The system template becomes `SKILL.md` as written. The server does not
render it, so do not use variables. The server reads the prompts with
the caller's token on each request, so a caller without `prompt:read`
gets no skills. Archived prompts, decision prompts, and prompts with no
label on a version are not served.

A skill is a default prompt, so only an installation administrator
can change it.

## Decision prompts

A prompt has a kind, chosen when it is created and fixed after that:

- **generative**: a system prompt and messages for a text model.
- **decision**: a state and typed questions for a decision model, such
  as a TypeSafe System One model (`jev-latest`).

Every version of a prompt has the prompt's kind, so moving a label never
changes the shape of the answer a consumer receives. A decision version
must use a decision model, and a generative version a generative model.

### State

The state is one template. When it renders to a JSON object or array,
it is sent as JSON; otherwise it is sent as text. Use `tojson` to place
values safely:

```text
{"service": {{ service | tojson }}, "ticket": {{ ticket | tojson }}}
```

### Questions

Each question has an id (a code identifier), instructions, and criteria
for its type. Instructions and criteria are templates too.

| Type | Answer | Criteria |
|---|---|---|
| `noul` | Probability of yes | Optional: what yes and no mean |
| `choice` | One of the options, with probabilities | 1 to 255 named options; a description is optional |
| `score` | A position on ordered levels | 2 to 10 levels, lowest first |

The same template limits apply as for generative prompts.

### Run

The editor's Run panel renders the version on screen, saved or not, and
calls its decision model with the provider's stored API key. It shows
each typed answer, the token usage, and the request that was sent.
Running needs `prompt:update`, because each run uses provider credit.
The API is `POST /api/organizations/{org}/prompts/run`, with either a
`ref` or an unsaved `draft`, plus `variables`.

A run of a generative prompt sends no tools to the model, so the API
refuses (422) a generative version that has tools. When the version has
no `temperature`, the run uses the model's catalog `default_temperature`.

## Rendering isolation

Templates render in separate worker processes, not in the service
process. Each service (imbi-api, imbi-assistant, imbi-slackbot) starts a
small pool of workers. A worker has no database access and no
credentials. When a template calls `project()`, the worker asks the
service, which runs the lookup with the caller's permissions.

The service stops a worker that runs past the render timeout (2
seconds), crashes, or sends too much output, and starts a new one. The
render then fails, and imbi-assistant and imbi-slackbot use their
built-in prompt for that turn. On Linux, a worker also has a memory
limit, so a template that uses too much memory ends the worker, not the
service.

| Setting | Default | Meaning |
| --- | --- | --- |
| `IMBI_PROMPT_WORKERS` | `2` | Workers per service process |
| `IMBI_PROMPT_WORKER_MAX_RENDERS` | `500` | Renders before a worker is replaced |
| `IMBI_PROMPT_WORKER_MEMORY_MB` | `256` | Memory a worker may use after it starts (Linux only) |
| `IMBI_PROMPT_RENDER_INPROCESS` | `false` | Render in the service process; for debugging only, it removes the isolation |

An idle worker uses about 50 MiB of memory, so the default adds about
100 MiB to each service process. Size container memory limits to
include it.
