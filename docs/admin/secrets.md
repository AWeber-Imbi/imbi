# Secrets

The **Secrets** section controls which secrets agents and workflows can use.
Imbi does not store secret values. The values stay in AWS Secrets Manager.
Imbi reads a value only when an agent, its runner, or a workflow step needs
it, and only when a grant allows the request.

Open the section at **Agents > Settings > Secrets**. Each organization has
its own providers, bindings, and grants. You must be a member of the
organization. The permissions come from your role in that organization only.

Setup has four steps:

1. [Prepare AWS](#prepare-aws): a role that Imbi can assume, and the secrets.
2. [Add a provider](#add-a-provider): the AWS account and role.
3. [Add a binding](#add-a-binding): a name in Imbi for one AWS secret.
4. [Add a grant](#add-a-grant): which agents or workflows can use which
   bindings, and for what.

## How the parts connect

| Part | What it is | Example |
|---|---|---|
| Secret | The value, in AWS Secrets Manager | `imbi/grafana` = `{"token": "glsa_..."}` |
| Provider | The AWS account and role that Imbi uses to read secrets | `aws-prod`, role `arn:aws:iam::123456789012:role/imbi-secrets` |
| Binding | A **reference** that you choose, mapped to one AWS secret | `secret://grafana/api` → `{"secret_id": "imbi/grafana"}` |
| Grant | Which agents or workflows can use which bindings, for which purposes | Agent `ops-helper` may use `secret://grafana/api` for `grafana` |

The reference is a name that you make up. It is not an AWS name. Agents
and the model settings use the reference, so you can move a secret to a
different AWS secret without changing them.

## Prepare AWS

Imbi never uses AWS access keys for secrets. imbi-api assumes a role in your
account for each request.

### imbi-api identity

The imbi-api pods need an AWS identity that can call `sts:AssumeRole` on your
role, for example IRSA or EKS Pod Identity. The Imbi Helm chart does not set
this up. Your platform team must add it.

### The role

Create an IAM role with this trust policy. Replace the principal with the
imbi-api identity and the organization id with your own:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Principal": {"AWS": "arn:aws:iam::111111111111:role/imbi-api"},
      "Action": "sts:AssumeRole",
      "Condition": {
        "StringEquals": {"sts:ExternalId": "imbi:<organization id>"}
      }
    }
  ]
}
```

The `sts:ExternalId` condition is required. Without it, Imbi refuses the
provider, because another organization could use the role. The
**Identity** tab shows the exact ExternalId under **Vendor setup**.

Give the role this permission policy. Limit the resources to the secrets
that Imbi may read:

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": [
        "secretsmanager:GetSecretValue",
        "secretsmanager:DescribeSecret"
      ],
      "Resource": "arn:aws:secretsmanager:us-east-1:123456789012:secret:imbi/*"
    }
  ]
}
```

If a secret uses a customer-managed KMS key, the role also needs `kms:Decrypt`
on that key.

### The secrets

Create each secret in AWS Secrets Manager. The name is your choice. A common
pattern is a prefix, such as `imbi/`, so one policy covers all of them.

A secret can hold one plain text value, or a JSON object. With a JSON
object, a reference can select one member with `#field`, for example
`secret://grafana/api#token`. A field works only on a text secret, not on a
binary secret.

Use member names that are also environment variable names, for example
`{"SENTRY_AUTH_TOKEN": "..."}`. Then an agent gets each member as its own
variable (see [How an agent uses a secret](#how-an-agent-uses-a-secret)).

## Add a provider

1. Open the **Providers** tab and click **New provider**.
2. Enter a name: lower case letters, digits, `-`, and `_`.
3. Select **AWS Secrets Manager**.
4. In the **Configuration** box, enter the **Region** (for example
   `us-east-1`) and the **Role ARN**. The **Account ID** is optional.
   The dialog shows the ExternalId that the role trust policy must
   require.

    Click **Edit as JSON** to enter the configuration as JSON, for
    example
    `{"region": "us-east-1", "role_arn": "arn:aws:iam::123456789012:role/imbi-secrets"}`.
    Access keys and an endpoint URL are refused.

5. Click **Create provider**.

A workload identity type, such as Anthropic, takes no configuration. Its
credentials come from the identity source on the **Identity** tab.

When you save, Imbi does two checks. It assumes the role with a random
ExternalId, which must fail. Then it assumes the role with your
organization's ExternalId, which must work. If either check fails, the
error shows the ExternalId that the trust policy must require.

Click **Test** on the provider row to check it again later.

## Add a binding

A binding gives one AWS secret a reference in Imbi.

1. Open the **Bindings** tab and click **New binding**.
2. Enter the **Reference** after `secret://`, for example `grafana/api`.
    - The reference is `secret://<scope>/<path>`.
    - Use only lower case letters, digits, and `_` in each part.
    - Do not add `#field` here. The request adds the field.
3. Select the provider.
4. Keep the **Credential class** at `static` for a secret that you change by
   hand. Use `rotated` for a secret that AWS rotates.
5. In the **Locator** box, enter the **Secret ID**: the AWS secret name
   or ARN, for example `imbi/grafana`. To pin a version, enter a
   **Version stage** (for example `AWSCURRENT`) or a **Version ID**, not
   both. With neither, Imbi reads `AWSCURRENT`.

    The provider type sets the locator fields. Click **Edit as JSON** to
    enter the locator as JSON, for example `{"secret_id": "imbi/grafana"}`.
    Imbi checks the locator while you type, and **Create binding** stays
    disabled until it is valid.

6. In **Allowed fields**, list the JSON members that requests may select,
   for example `token`. Leave it empty to allow only the whole value. With
   a list, a request without `#field` gets a JSON object with only the
   listed members. The agent sees the field names, not the values.
7. Select the **Allowed delivery modes**. Select `environment` for a secret
   that agents use in commands, and `file_descriptor` for a secret that the
   runner uses (see [Purposes](#purposes)). Select `http_header` for a
   secret that a workflow's HTTP request step sends.
8. Optional: in **Allowed delivery targets**, list the environment variable
   names that may receive the value, for example `GRAFANA_TOKEN`. The list
   also limits the JSON members that go into their own variables. It does
   not apply to `file_descriptor` delivery, so one binding can serve both
   a command and the runner.
9. For `http_header`: in **Allowed hosts**, list the hosts that may
   receive the secret, in lower case, for example `api.github.com`. With
   no host listed, the secret goes to no host.
10. Optional: select **Grantable by agent owners**. A user without
   `secret_binding:write` can then grant this binding to an agent of a
   team that the user is in. Leave it clear for production credentials.
11. Click **Create binding**.

Click **Validate** on the binding row to check that the role can see the
AWS secret.

### A binding for MCP servers

An [MCP server](assistant-and-mcp-servers.md) can take its header value
or its client secret from a binding. The binding must list the server:

1. Create the MCP server first.
2. Open the binding and select the server in **MCP servers**. Only a user
   with `secret_binding:write` can change this list, so an admin of MCP
   servers alone cannot send a secret to a server of their choice.
3. On the MCP server, select the binding as the source of the secret.

The binding keeps the URL, the token URL, the auth type, and the
**Verify SSL** setting that each listed server had when it was added to
the binding. Imbi sends the secret only to that place, in that way. A
save of the binding does not change these values for a server that stays
in the list. After someone changes one of them on a server, the server
cannot get the secret until a user with `secret_binding:write` approves
the change:

1. Open the binding, clear the server in **MCP servers**, and save.
2. Open the binding again, select the server, and save.

A grant cannot give a binding for MCP servers to an agent task, and the
**MCP servers** list of a binding that a grant uses does not change.

A dynamic binding cannot serve an MCP server. imbi-api gives the value
only to the imbi-assistant and imbi-slackbot service accounts
(`mcp_server:credential`), and records a `secret_materialized` event with
the purpose `assistant_mcp` for each read.

## Add a grant

A grant lets agents or workflows use bindings. Exactly one enabled grant
must allow a request, or Imbi denies it.

There are two ways to add one:

- **For one agent:** open the agent, then the **Access** tab, then click
  **Add access**. Select the secret and enter a purpose. When the agent
  has its own `environment` grant for that secret, Imbi adds the purpose
  to it. If not, Imbi makes a new `environment` grant for that agent. The
  same tab has buttons for the GitHub purposes.
- **For many agents, for runner purposes, or for workflows:** open the
  **Grants** tab and click **New grant**.

The grant form has these fields:

| Field | What to enter |
|---|---|
| Agents | The agents that may use the bindings |
| Workflows | The workflows whose HTTP request steps may use the bindings, from the organization. A grant names at least one agent or workflow |
| Bindings | The bindings this grant covers |
| Purposes | The purposes this grant allows. See [Purposes](#purposes) |
| Delivery modes | How the value may be delivered. See [Delivery modes](#delivery-modes) |
| Maximum TTL (seconds) | How long one read stays valid. Default 900, maximum 3600 |
| Projects | On the **Projects** tab: all projects, or only the selected projects |

### Grants by owners

A user with `secret_grant:write` and no `secret_binding:write`, for
example the `developer` role, can:

- Create a grant only when they are a member of the owner team of each
  agent and each workflow in it, and each binding in it is **Grantable**.
  Otherwise the API returns `403` with `grant_agent_forbidden`,
  `grant_workflow_forbidden`, or `grant_binding_forbidden`.
- Change or delete a grant only when they are a member of the owner team
  of each agent and each workflow in it, before and after the change.
- Remove one of their agents from any grant, with
  `DELETE /organizations/{org}/secret-grants/{grant_id}/agents/{agent_id}`,
  or one of their workflows, with
  `DELETE /organizations/{org}/secret-grants/{grant_id}/workflows/{workflow_id}`.
  A grant left with no agent or workflow is deleted.

A user with `secret_binding:write` can set **Grantable**, so these limits
do not apply to that user.

A grant with a runner purpose (`model_inference`, `workspace_checkout`,
`marketplace_fetch`, `mcp_header`) must have the delivery mode
`file_descriptor` and no other. Imbi refuses any other grant with a
runner purpose, because the broker never gives such a secret in another
mode.

### Grants for workflows

A grant that names a workflow lets the workflow's
[HTTP request steps](workflows.md#http-request) send a secret in a
header. Such a grant needs the delivery mode `http_header`, and each of
its bindings must allow `http_header` and list the host of the request
in **Allowed hosts**. Only a workflow can use `http_header`: an agent's
request in that mode is refused.

- **Projects:** when the grant lists projects, the step's `project_id`
  must be one of them. A step with no project matches only a grant for
  all projects.
- **Purposes:** the grant must list the purpose that the step declares.
  A runner purpose and a swarm purpose are refused.
- **Bindings:** a binding of a provider key (for example a GitHub App
  key) is refused.
- **Fields:** a header gets one string. For a secret that is a JSON
  object, the step's reference must name one field, for example
  `secret://github/app#token`, or the broker refuses it with
  `secret_field_not_allowed`.
- **TTL:** the secret lives for the least of the request's time limit,
  the binding's maximum TTL, and the grant's. The request ends when the
  secret does.

When a workflow is deleted, Imbi removes it from each grant, and deletes
each grant that names no agent or workflow after that.

### Delivery modes

A binding and a grant both have delivery modes. The broker delivers a
value only in a mode that the binding **and** the grant allow. Neither
one takes precedence.

The two lists control different things:

- **The binding** sets how the secret can ever leave the broker. The
  person who connects the secret sets it, for all grants. For example, a
  GitHub App key that only the runner uses allows only
  `file_descriptor`. Then no grant can give the key to an agent as an
  environment variable.
- **The grant** sets how these agents receive the secret, for these
  purposes. It can only remove modes from those of its bindings. For
  example, one binding can allow `environment` and `file_descriptor`, one
  grant can give agent A `environment`, and a second grant can give
  agent B only `file_descriptor`.

When you change the bindings in the grant form, Imbi keeps each selected
mode that all of them allow. When no selected mode is left, Imbi selects
each mode that all of them allow. A mode that a selected binding does not
allow is disabled. Clear the modes that the agents do not use.

## Purposes

A purpose says what a secret is for. The broker checks it against the
grant.

The runner uses these purposes itself. The agent never sees the value.
Grant them with the `file_descriptor` delivery mode only.

| Purpose | Used for |
|---|---|
| `model_inference` | The model API key. The runner gets the key of the AI provider of the task's model through the reserved reference `secret://imbi/model`, with no binding and no grant ([Agent runners](../deployment/agent-runners.md#5-configure-the-model)). No binding can use the `imbi` scope |
| `workspace_checkout` | Cloning the project repositories |
| `marketplace_fetch` | Fetching plugins from private marketplaces |
| `mcp_header` | A header of a plugin's MCP server, from the secrets that the agent's **Tools and plugins** section maps to the server's header variables |

When a person picks a secret for an MCP header variable, Imbi adds
`mcp_header` to the agent's `file_descriptor` grant for that binding, or
creates the grant. The runner then connects to the server itself and
sends the header only to the origin that the person saw. A `github_app`
binding cannot serve `mcp_header`: its provider refuses the purpose with
`purpose_not_supported`. For the agent to also use the token with
`run_with_secret`, add a separate grant for the binding with the
`environment` delivery mode.

The `mcp_server` purpose is retired. The broker refuses each request
for it with `retired_purpose`. Delete the grants that still name it.

The GitHub purposes for the agent's own commands use the `environment`
delivery mode:

| Purpose | Used for |
|---|---|
| `github_read` | Reading pull requests, review comments, issues, and CI run logs |
| `github_write` | Pushing, opening pull requests and issues, and reading check results |
| `github_status` | Creating check runs and commit statuses, and reading pull requests. It cannot push |

`github_read` and `github_write` add `checks`, `statuses` and (for `github_write`)
`actions` read access when the App's installation grants them, so a
writer can wait for CI with `gh pr checks`. `github_write` also adds
`workflows` write access when the installation grants it, so a writer
can push a change to a GitHub Actions workflow file.

A grant allows each of its purposes with each of its delivery modes. Put
purposes that need different delivery modes in separate grants.

Any other purpose is for the agent's own commands. Choose a short name such
as `grafana` or `npm`: lower case letters, digits, and `_`.

## How an agent uses a secret

When a task starts, Imbi tells the agent which references it may use. The
list comes from the enabled grants for the agent and the task's project that
allow `environment` delivery. For each reference, the agent also sees the
purposes of those grants, and the binding description and its allowed
fields. When the agent attaches or detaches a project, the tool result
gives it the new list for the task's projects. Write a description that
tells the agent what the secret is for. A refusal with
`secret_field_not_allowed` tells the agent the fields that it can use.
Each refusal also gives the
agent the broker reason after the error code, for example
`secret_materialization_failed (permission_or_repository_not_granted)`.

The agent calls the `run_with_secret` tool with a command, and for each
secret a reference, a purpose, and an environment variable name:

```json
{
  "command": "curl -fsS -H \"Authorization: Bearer $GRAFANA_TOKEN\" https://grafana.example.com/api/health",
  "secrets": [
    {"reference": "secret://grafana/api#token", "purpose": "grafana", "env": "GRAFANA_TOKEN"}
  ]
}
```

The value is in the environment of that one command only. Imbi removes the
value from the command output before the agent sees it.

When the value is a JSON object and the request has no `#field`, Imbi also
puts each member into its own variable. For
`{"SENTRY_AUTH_TOKEN": "..."}`, the command gets `SENTRY_AUTH_TOKEN` and
the requested variable gets the whole JSON object. These rules apply:

- Only members with a string value get a variable.
- The member name must be a safe variable name: upper case letters,
  digits, and `_`. Imbi skips names such as `PATH`, `HOME`, `LD_*`, and
  `*_PROXY`, the same names that a request cannot use.
- When the binding has **Allowed fields**, only those members go to the
  command.
- When the binding has **Allowed delivery targets**, only members with
  those names get a variable.
- A member does not replace a variable that is set already.
- When a string member has the name of the requested variable, that
  variable holds the member instead of the whole JSON object. For
  `{"SENTRY_AUTH_TOKEN": "...", "SENTRY_ORG": "..."}` requested into
  `SENTRY_AUTH_TOKEN`, the command gets the token in
  `SENTRY_AUTH_TOKEN` and the organization in `SENTRY_ORG`, and no
  variable holds the JSON object.
- A member whose value contains a NUL character does not get a variable.
  When that member has the name of the requested variable, the command
  does not run and the tool result gives the error `nul_in_environment`.

The tool result gives the names of the variables that it set, never the
values. Imbi removes each string member value from the command output
too. Numbers and booleans in the object are not removed.

## Workload identity

With workload identity federation, an agent gets a short-lived vendor
access token instead of a static API key. imbi-api gets an identity JWT
from the organization's identity source and exchanges it with the vendor.
The [Workload Identity Runbook](workload-identity.md) gives the AWS,
Anthropic Console, and OpenAI setup that these steps need.

1. On the **Identity** tab, select **Set identity source**. Select
   **AWS STS** and enter the configuration, for example
   `{"region": "us-east-1", "role_arn": "arn:aws:iam::123456789012:role/imbi-identity"}`.
   Use a separate role, not the Secrets Manager role. Its trust policy must
   require `sts:ExternalId` `imbi:<organization id>`. When you save, Imbi
   assumes the role two times: the role must refuse a wrong ExternalId and
   accept the organization's own. This check does not get an identity JWT.
   The **Vendor setup** section below shows the values for the vendor
   setup (see the [runbook](workload-identity.md#before-you-start)).
2. On the **Providers** tab, add a provider of the type **Anthropic
   workload identity** with the configuration `{}`.
3. For each agent, add a `dynamic` binding to that provider. The locator
   holds the Anthropic Console ids of the agent's service account and
   federation rule: `organization_id`, `federation_rule_id`,
   `service_account_id`, and `workspace_id` (only when the rule has more
   than one workspace).
4. Grant the agent a purpose on the binding for the commands that need the
   token.

The agent runner does not use these bindings for its model key. It uses
the key or the workload identity of the AI provider of the task's model
(see [AI Models](ai-models.md#use-workload-identity-instead-of-a-key)).

An agent cannot use the binding of another agent. Removing the identity
source stops all token exchanges for the organization.

The **OpenAI workload identity** provider (`openai_wif`) works the same
way, with the locator `{"identity_provider_id": "...",
"service_account_id": "..."}`. The harness does not use it yet, because
agents call only the Anthropic API.

An AI Provider can also use the identity source of an organization; see
[AI Models](ai-models.md#use-workload-identity-instead-of-a-key).

## Check what happened

- **Resolutions** shows the secret reads that are active now. Select a
  state to see released, expired, or failed reads. **Release** and
  **Revoke lease** act on one read. **History** opens its audit events.
- **Audit** shows the history: every request, allowed or denied, with
  the reason, and every change to providers, bindings, grants, and the
  identity source. Filter by category and result. Click a resolution id
  to open that read on the Resolutions tab.

Audit also shows a denied request, which has no resolution.

A denied request names the reason, for example `no_grant`. Check
that the grant includes the agent or workflow, the binding, the purpose,
and the delivery mode, and that the project is in the grant's project list
or the list is empty. A grant with an empty project list does not apply
to an analysis ticket of the PM agent, so that ticket gets `no_grant`
from it, and the harness does not offer its references. The event of a workflow's request has the
workflow, the run, and the node key of the step.

See [ADR 0022](../api/adr/0022-agent-harness-and-secrets-broker.md) for the
design.
